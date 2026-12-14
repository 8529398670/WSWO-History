"""The owner's Instances screen (spec 14-instances.md). Every route here but
one is the control owner's: RequireControl answers 404 to anyone else, the seat
of an instance included, so nothing inside an instance can learn that another
exists. A control key (ProjectPortal's, INST-33) may also list, create and
rename instances and appoint their instance admins. The one exception, POST
/api/owner/control, is the seat's way back to control. Go twin: server/routes/owner_instances.go.

Everything here is synchronous and runs in a worker thread: the registry and
the instance databases are SQLite.
"""
from __future__ import annotations

import logging
import os
import queue
import shutil
import threading
from collections.abc import Callable , Iterator
from datetime import datetime , timezone
from typing import Annotated , ClassVar

import msgspec
from msgspec import UNSET , Meta , UnsetType
from starlette.requests import Request
from starlette.responses import Response , StreamingResponse

from app.apidocs import ADMIN , OWNER , PATH , Reply , route
from app.apidocs import Request as RequestType
from app.core import instance_export , instances
from app.core.db import Store
from app.core.error_codes import CODE_CONFLICT , CODE_INSTANCE_OFFLINE , CODE_INSTANCE_PURGED , CODE_NOT_FOUND
from app.core.error_codes import CODE_TWO_FACTOR_NEEDED
from app.core.logs import KIND_ADMIN , KIND_AUTH
from app.core.security import RequireControl , RequireOwnerOrControlKey , actor_from , in_control , is_control_key , manager_from
from app.models import login_tokens , users
from app.models import two_factor
from app.models.credentials import OwnerProtectedError , SelfRoleError , ServiceAccountError , set_user_role
from app.models import portal
from app.routes.api_keys import NewAPIKey , api_key_row
from app.routes.admin import LoginLinkReply , OkReply , UserRow , link_reply , user_rows
from app.routes.helpers import DateTime , Refused , get_config , refuse_key_born , service_account_refusal
from app.routes.helpers import two_factor_off_hint
from app.routes.logs import audit

log = logging.getLogger( __name__ )

# How long a hand-off link lives: the page follows it at once.
HAND_OFF_TTL_SECONDS = 60

# The first instance admin's name when none is given.
DEFAULT_ADMIN_NAME = "Instance admin"

IID_PATTERN = "^[A-Za-z0-9_-]{12}$"

MaxAccounts = Annotated[ int , Meta( ge=0 , description="Accounts allowed. 0 uses the server's default." ) ]
StorageBytes = Annotated[ int , Meta( ge=0 , description="File bytes allowed. 0 uses the server's default." ) ]
RequestsPerMinute = Annotated[ int , Meta( ge=0 , description="Requests per minute. 0 uses the server's default." ) ]


class InstanceLimits( Reply ):
    max_accounts: MaxAccounts
    storage_bytes: StorageBytes
    requests_per_minute: RequestsPerMinute


class InstanceOverrides( Reply ):
    """Only the ones switched on are there."""

    passwords_off: bool | UnsetType = UNSET
    invite_links_off: bool | UnsetType = UNSET
    api_keys_off: bool | UnsetType = UNSET


class InstanceRow( Reply ):
    api_name: ClassVar[ str ] = "Instance"
    iid: str
    name: str
    status: str
    created_at: DateTime
    archived_at: DateTime | None
    limits: InstanceLimits
    auth_overrides: InstanceOverrides
    accounts: Annotated[ int | None , Meta( description="Accounts in the instance, its owner seat left out. null when it is not active." ) ]


class InstancesReply( Reply ):
    instances: list[ InstanceRow ]
    legacy_credentials: Annotated[ bool , Meta( description="Links, keys and browsers from before instances still work in the instance they were moved into." ) ]
    legacy_instance: Annotated[ str , Meta( description="The instance they work in." ) ] | UnsetType = UNSET
    legacy_used_30d: Annotated[ int | None , Meta( description="How many of them were used in the last 30 days: sessions, keys and links, each counted once. Only while they still work." ) ] | UnsetType = UNSET


def instance_row( instance: instances.Instance , accounts: int | None ) -> InstanceRow:
    record = instance.to_record()
    return InstanceRow(
        iid=instance.iid ,
        name=instance.name ,
        status=instance.status ,
        created_at=record[ "created_at" ] ,
        archived_at=record[ "archived_at" ] ,
        limits=InstanceLimits( **record[ "limits" ] ) ,
        auth_overrides=InstanceOverrides( **record[ "auth_overrides" ] ) ,
        accounts=accounts ,
    )


def _account_count( manager: instances.Manager , iid: str ) -> int | None:
    """How many accounts an active instance has, its seat left out; None when
    it cannot be read."""
    try:
        with manager.borrow( iid ) as store:
            return sum( 1 for user in users.list_users( store ) if not user.is_seat )
    except Exception:  # noqa: BLE001 -- a screen of many instances shows what it can
        return None


@route(
    "GET /api/owner/instances" , summary="Every instance" ,
    tag="Instances" , role=ADMIN , use=[ RequireControl , RequireOwnerOrControlKey ] ,
    description="Every instance, for the owner's session in control, or a service account's admin key in control (ProjectPortal's)." ,
    mcp_http="For ProjectPortal's control key, which calls the HTTP API; an MCP connection works inside one instance." ,
)
def list_instances( request: Request ) -> InstancesReply:
    """Every instance. Besides the owner's session, a control key may call it
    (spec INST-33)."""
    manager = manager_from( request )
    manager.reload()
    rows = [ instance_row( instance , _account_count( manager , instance.iid ) if instance.active else None ) for instance in manager.list() ]
    legacy_iid , legacy_on = manager.legacy()
    reply = InstancesReply( instances=rows , legacy_credentials=legacy_on )
    if legacy_on:
        reply.legacy_instance = legacy_iid
        reply.legacy_used_30d = manager.legacy_used()
    return reply


class CreateInstance( RequestType ):
    name: Annotated[ str , Meta( min_length=1 , max_length=80 , description="The instance's name. Only the owner sees it." ) ]
    admin_name: Annotated[ str , Meta( max_length=80 , description="Name of its first instance admin. Defaults to Instance admin." ) ] = ""


class CreatedInstanceReply( LoginLinkReply ):
    iid: str
    # The first instance admin's login link, to hand to them.
    admin_user_id: int
    portal_key: Annotated[ NewAPIKey | None , Meta( description="Only when a control key made the instance: an admin key, shown only now, for a service account of the same name inside it." ) ] | UnsetType = UNSET


def instance_refusal( cause: Exception ) -> Refused:
    """The answer for a registry error."""
    if isinstance( cause , instances.Unknown ):
        return Refused( 404 , "no such instance" , code=CODE_NOT_FOUND )
    if isinstance( cause , instances.Purged ):
        return Refused( 410 , "this instance was deleted for good" , code=CODE_INSTANCE_PURGED )
    if isinstance( cause , instances.NotArchived ):
        return Refused( 409 , "this instance is not archived" , code=CODE_CONFLICT )
    if isinstance( cause , instances.BadName ):
        return Refused( 400 , "a name is 1-80 characters" )
    raise cause


@route(
    "POST /api/owner/instances" , summary="Create an instance" ,
    tag="Instances" , role=ADMIN , use=[ RequireControl , RequireOwnerOrControlKey ] , status=201 , errors=( 403 , ) ,
    description="Makes an instance and its first instance admin, and answers that admin's one-use login link. "
    "For the owner's session in control, or a service account's admin key in control (ProjectPortal's); "
    "a key also gets portal_key, an admin key for a service account of the same name inside the new instance, "
    "lasting as long as the calling key." ,
    mcp_http="For ProjectPortal's control key, which calls the HTTP API; an MCP connection works inside one instance." ,
)
def create_instance( request: Request , body: CreateInstance ) -> CreatedInstanceReply:
    """Make an instance: its database, its seat, and its first instance admin
    with a login link to hand over (INST-35). A second instance needs
    two-factor on for the owner first (INST-23). A control key may call it
    too, and then also gets a key for a service account of its own inside
    the new instance (INST-33)."""
    refuse_key_born( request )
    admin_name = body.admin_name or DEFAULT_ADMIN_NAME
    if not users.valid_display_name( admin_name ):
        raise Refused( 400 , "admin_name must be 1-80 characters" )
    manager = manager_from( request )
    if get_config( request ).instances.owner_two_factor_required and len( manager.list() ) > 0 and not control_owner_two_factor_on( request ):
        raise Refused( 403 , "turn two-factor sign-in on for your account before making a second instance" + two_factor_off_hint( request ) , code=CODE_TWO_FACTOR_NEEDED )
    try:
        instance = manager.create( body.name )
    except instances.BadName as refusal:
        raise instance_refusal( refusal ) from None
    store , release = acquire_instance( request , instance.iid )
    try:
        admin = users.create_user( store , admin_name , users.ROLE_ADMIN )
        set_user_role( store , admin.id , None , users.ROLE_INSTANCE_ADMIN )
        credential , info = login_tokens.issue_login_link( store , admin.id , login_tokens.once( get_config( request ).login_token_ttl_seconds ) )
        reply = CreatedInstanceReply( iid=instance.iid , admin_user_id=admin.id , **link_reply( credential , info ) )
        detail: dict[ str , object ] = { "instance": instance.iid , "name": instance.name }
        if is_control_key( request ):
            reply.portal_key = portal_key_in( request , store )
            detail[ "portal_key_id" ] = reply.portal_key.id
    finally:
        release()
    audit( request , KIND_ADMIN , "instance created" , detail )
    return reply


def portal_key_in( request: Request , store: Store ) -> NewAPIKey:
    """The calling control key's service account gets a twin inside a new
    instance: a service account of the same name, with one admin key that may
    make keys and expires with the calling key (a year when that one never
    does). The portal works in the instance through it, as before instances
    (spec INST-33). It is marked as made by control: it starts with
    owner_sign_in on, and may reissue the instance admins' login links
    (instance_admin_sign_in, INST-26)."""
    caller = actor_from( request )
    ttl_seconds = 365 * 24 * 60 * 60
    if caller.api_key.expires_at is not None:
        ttl_seconds = max( 1 , int( ( caller.api_key.expires_at - datetime.now( timezone.utc ) ).total_seconds() ) )
    credential , key , user = portal.connect_portal_from_control( store , caller.user.display_name , ttl_seconds )
    return NewAPIKey( **msgspec.structs.asdict( api_key_row( key , user.display_name ) ) , credential=credential )


def control_owner_two_factor_on( request: Request ) -> bool:
    """Whether the control owner has two-factor sign-in on (INST-23): the
    caller is either that owner or a control key."""
    control = manager_from( request ).control
    owner_id = users.get_owner_id( control )
    owner = users.get_user( control , owner_id ) if owner_id is not None else None
    return owner is not None and two_factor.is_on( owner )




class InstancePath( RequestType ):
    iid: Annotated[ str , PATH , Meta( pattern=IID_PATTERN , description="The instance's id." ) ]


class RenameInstance( InstancePath ):
    name: Annotated[ str , Meta( min_length=1 , max_length=80 ) ]


@route(
    "POST /api/owner/instances/{iid}/rename" , summary="Rename an instance" ,
    tag="Instances" , role=ADMIN , use=[ RequireControl , RequireOwnerOrControlKey ] , errors=( 404 , 410 ) ,
    description="Renames an instance. For the owner's session in control, or a service account's admin key in control (ProjectPortal's)." ,
    mcp_http="For ProjectPortal's control key, which calls the HTTP API; an MCP connection works inside one instance." ,
)
def rename_instance( request: Request , body: RenameInstance ) -> OkReply:
    """Rename an instance. Besides the owner's session, a control key may call
    it: ProjectPortal renames an app instance it moved to another group after
    that group (INST-33)."""
    try:
        manager_from( request ).rename( body.iid , body.name )
    except instances.InstanceError as refusal:
        raise instance_refusal( refusal ) from None
    audit( request , KIND_ADMIN , "instance renamed" , { "instance": body.iid , "name": body.name } )
    return OkReply( ok=True )


@route(
    "POST /api/owner/instances/{iid}/archive" , summary="Archive an instance" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , errors=( 404 , 410 ) ,
)
def archive_instance( request: Request , body: InstancePath ) -> OkReply:
    """Shut an instance at once: every credential in it stops working, and its
    jobs stop. It can be restored for instances.purge_after_days, after which
    its files are deleted (INST-34)."""
    try:
        manager_from( request ).archive( body.iid )
    except instances.InstanceError as refusal:
        raise instance_refusal( refusal ) from None
    request.app.state.logs.drop( body.iid )
    audit( request , KIND_ADMIN , "instance archived" , { "instance": body.iid } )
    return OkReply( ok=True )


@route(
    "POST /api/owner/instances/{iid}/restore" , summary="Bring an archived instance back" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , errors=( 404 , 409 , 410 ) ,
)
def restore_instance( request: Request , body: InstancePath ) -> OkReply:
    try:
        manager_from( request ).restore( body.iid )
    except instances.InstanceError as refusal:
        raise instance_refusal( refusal ) from None
    audit( request , KIND_ADMIN , "instance restored" , { "instance": body.iid } )
    return OkReply( ok=True )


class InstanceLimitsRequest( InstancePath ):
    max_accounts: MaxAccounts
    storage_bytes: StorageBytes
    requests_per_minute: RequestsPerMinute


@route(
    "POST /api/owner/instances/{iid}/limits" , summary="Set an instance's limits" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , errors=( 404 , 410 ) ,
)
def set_instance_limits( request: Request , body: InstanceLimitsRequest ) -> OkReply:
    limits = instances.Limits( max_accounts=body.max_accounts , storage_bytes=body.storage_bytes , requests_per_minute=body.requests_per_minute )
    try:
        manager_from( request ).set_limits( body.iid , limits )
    except instances.InstanceError as refusal:
        raise instance_refusal( refusal ) from None
    audit( request , KIND_ADMIN , "instance limits set" , { "instance": body.iid , "limits": { "max_accounts": limits.max_accounts , "storage_bytes": limits.storage_bytes , "requests_per_minute": limits.requests_per_minute } } )
    return OkReply( ok=True )


class InstanceOverridesRequest( InstancePath ):
    passwords_off: bool = False
    invite_links_off: bool = False
    api_keys_off: bool = False


@route(
    "POST /api/owner/instances/{iid}/auth-overrides" , summary="Tighten sign-in for one instance" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , errors=( 404 , 410 ) ,
)
def set_instance_overrides( request: Request , body: InstanceOverridesRequest ) -> OkReply:
    """Each override only switches something off or asks for more, so none can
    loosen config.yaml (INST-32)."""
    overrides = instances.AuthOverrides( passwords_off=body.passwords_off , invite_links_off=body.invite_links_off , api_keys_off=body.api_keys_off )
    try:
        manager_from( request ).set_auth_overrides( body.iid , overrides )
    except instances.InstanceError as refusal:
        raise instance_refusal( refusal ) from None
    audit( request , KIND_ADMIN , "instance sign-in overrides set" , { "instance": body.iid , "overrides": overrides.to_record() } )
    return OkReply( ok=True )


def acquire_instance( request: Request , iid: str ) -> tuple[ Store , Callable[ [] , None ] ]:
    """Open an active instance's database for a control route, answering a
    registry refusal, or 503 while it is restored."""
    try:
        return manager_from( request ).acquire( iid )
    except instances.Offline:
        raise Refused( 503 , "this instance is being restored" , code=CODE_INSTANCE_OFFLINE ) from None
    except instances.InstanceError as refusal:
        raise instance_refusal( refusal ) from None


class InstanceAccountsReply( Reply ):
    users: list[ UserRow ]


@route(
    "GET /api/owner/instances/{iid}/accounts" , summary="An instance's accounts" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , errors=( 404 , 503 ) ,
)
def list_instance_accounts( request: Request , body: InstancePath ) -> InstanceAccountsReply:
    """One instance's accounts, for choosing its instance admins. The seat is
    left out: it is the owner."""
    store , release = acquire_instance( request , body.iid )
    try:
        rows = user_rows( store , "" )
    finally:
        release()
    return InstanceAccountsReply( users=[ row for row in rows if row.kind != users.KIND_OWNER ] )


class InstanceAdminRequest( InstancePath ):
    user_id: Annotated[ int , Meta( ge=1 ) ]
    on: Annotated[ bool , Meta( description="true makes the account an instance admin; false makes it an admin." ) ]


@route(
    "POST /api/owner/instances/{iid}/admins" , summary="Appoint or remove an instance admin" ,
    tag="Instances" , role=ADMIN , use=[ RequireControl , RequireOwnerOrControlKey ] , errors=( 403 , 404 , 409 , 503 ) ,
    description="Makes an account of an instance its instance admin (on: true), or an admin again (on: false). "
    "For the owner's session in control, or a service account's admin key in control (ProjectPortal's)." ,
    mcp_http="For ProjectPortal's control key, which calls the HTTP API; an MCP connection works inside one instance." ,
)
def set_instance_admin( request: Request , body: InstanceAdminRequest ) -> OkReply:
    """Make an account of an instance its instance admin, or back to an admin,
    acting as that instance's seat (INST-27). Besides the owner's session, a
    control key may call it: ProjectPortal appoints the admin of the group an
    app instance moved to (INST-33). A service account is never appointed, so
    the key cannot raise its own portal account."""
    store , release = acquire_instance( request , body.iid )
    try:
        seat_id = users.get_owner_id( store )
        if seat_id is None:
            raise Refused.internal( f"instance {body.iid} has no owner seat" )
        role = users.ROLE_INSTANCE_ADMIN if body.on else users.ROLE_ADMIN
        try:
            changed = set_user_role( store , body.user_id , seat_id , role )
        except ( SelfRoleError , OwnerProtectedError ):
            raise Refused( 409 , "that is the owner's own account" , code=CODE_CONFLICT ) from None
        except ServiceAccountError:
            raise service_account_refusal() from None
    finally:
        release()
    if changed is None:
        raise Refused( 404 , "no such user" )
    if changed:
        audit( request , KIND_ADMIN , "instance admin changed" , { "instance": body.iid , "user_id": body.user_id , "on": body.on } )
    return OkReply( ok=True )


class InstanceStorageRow( Reply ):
    iid: str
    bytes: Annotated[ int , Meta( description="Everything in the instance's folder: database, files and log." ) ]


DiskBytes = Annotated[ int , Meta( description="Left out where the system will not say." ) ]


class OwnerStorageReply( Reply ):
    instances: list[ InstanceStorageRow ]
    disk_free_bytes: DiskBytes | UnsetType = UNSET
    disk_total_bytes: DiskBytes | UnsetType = UNSET


def folder_bytes( folder: os.PathLike[ str ] | str ) -> int:
    """The size of every file under folder; what cannot be read counts
    nothing."""
    total = 0
    for base , _folders , names in os.walk( folder ):
        for name in names:
            try:
                info = os.lstat( os.path.join( base , name ) )
            except OSError:
                continue
            if os.path.isfile( os.path.join( base , name ) ) and not os.path.islink( os.path.join( base , name ) ):
                total += info.st_size
    return total


@route(
    "GET /api/owner/storage" , summary="The disk, and each instance's share" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] ,
)
def owner_storage( request: Request ) -> OwnerStorageReply:
    """The disk the container shares, and what each instance takes of it (spec
    INST-30). An archived instance still takes room until it is deleted for
    good."""
    manager = manager_from( request )
    reply = OwnerStorageReply( instances=[] )
    try:
        disk = shutil.disk_usage( manager.app_dir )
        reply.disk_free_bytes , reply.disk_total_bytes = disk.free , disk.total
    except OSError:
        pass
    for instance in manager.list():
        if instance.status == instances.STATUS_PURGED:
            continue
        reply.instances.append( InstanceStorageRow( iid=instance.iid , bytes=folder_bytes( instances.instance_dir( manager.app_dir , instance.iid ) ) ) )
    return reply


class ExportInstanceRequest( InstancePath ):
    include_key: Annotated[ bool , Meta( description="Put the instance's own key in the file, so it opens without this container. Never secret.key." ) ] = False


class _Pipe:
    """A file the exporting thread writes to and a response reads from, piece
    by piece, so an export is never held whole in memory. close() from the
    reading side stops the writer."""

    def __init__( self ) -> None:
        self.chunks: queue.Queue[ bytes | None ] = queue.Queue( maxsize=8 )
        self.gone = threading.Event()

    def write( self , data: bytes ) -> int:
        piece = bytes( data )
        while piece and not self.gone.is_set():
            try:
                self.chunks.put( piece , timeout=0.5 )
                return len( data )
            except queue.Full:
                continue
        if self.gone.is_set():
            raise BrokenPipeError( "the download was cancelled" )
        return len( data )

    def flush( self ) -> None:
        pass

    def finish( self ) -> None:
        while not self.gone.is_set():
            try:
                self.chunks.put( None , timeout=0.5 )
                return
            except queue.Full:
                continue

    def read_all( self ) -> Iterator[ bytes ]:
        try:
            while True:
                piece = self.chunks.get()
                if piece is None:
                    return
                yield piece
        finally:
            self.gone.set()


@route(
    "POST /api/owner/instances/{iid}/export" , summary="Download one instance" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , reply_type="application/gzip" , errors=( 403 , 404 , 410 ) ,
)
def export_instance( request: Request , body: ExportInstanceRequest ) -> Response:
    """Stream one instance as a .tar.gz (spec INST-37): its database, files
    and registry row, readable only by this container unless the instance's
    own key is asked for."""
    refuse_key_born( request )
    manager , cfg = manager_from( request ) , get_config( request )
    instance = manager.get( body.iid )
    if instance is None:
        raise instance_refusal( instances.Unknown() )
    if instance.status == instances.STATUS_PURGED:
        raise instance_refusal( instances.Purged() )
    iid , include_key = instance.iid , body.include_key
    audit( request , KIND_ADMIN , "instance exported" , { "instance": iid , "include_key": include_key } )
    pipe = _Pipe()

    def work() -> None:
        try:
            # The copy of the database sits beside the data it came from.
            instance_export.write( manager , cfg , iid , pipe , include_key , scratch=manager.app_dir )  # type: ignore[arg-type]
        except BrokenPipeError:
            pass
        except Exception as error:  # noqa: BLE001 -- the answer has started: log it, end the file
            log.error( "[instances] export of %s failed: %s" , iid , error )
        finally:
            pipe.finish()

    threading.Thread( target=work , name=f"export-{iid}" , daemon=True ).start()
    stamp = datetime.now( timezone.utc ).strftime( "%Y%m%d-%H%M%S" )
    return StreamingResponse(
        pipe.read_all() ,
        media_type="application/gzip" ,
        headers={ "Content-Disposition": f'attachment; filename="instance-{iid}-{stamp}.tar.gz"' } ,
    )


@route(
    "POST /api/owner/instances/legacy-credentials/end" , summary="Stop credentials from before instances working" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] ,
)
def end_legacy_credentials( request: Request ) -> OkReply:
    """Stop links, keys and browsers from before instances working, for good
    (INST-16)."""
    manager_from( request ).end_legacy()
    audit( request , KIND_ADMIN , "credentials from before instances turned off" )
    return OkReply( ok=True )


@route(
    "POST /api/owner/instances/{iid}/enter" , summary="Go into an instance as its owner" ,
    tag="Instances" , role=OWNER , use=[ RequireControl ] , errors=( 404 , 503 ) ,
)
def enter_instance( request: Request , body: InstancePath ) -> LoginLinkReply:
    """The owner's way into an instance: a one-use, 60-second login link for
    its seat, which the page follows at once. Following it ends the control
    session (INST-22)."""
    refuse_key_born( request )
    store , release = acquire_instance( request , body.iid )
    try:
        seat_id = users.get_owner_id( store )
        if seat_id is None:
            raise Refused.internal( f"instance {body.iid} has no owner seat" )
        credential , info = login_tokens.issue_login_link( store , seat_id , login_tokens.once( HAND_OFF_TTL_SECONDS ) )
    finally:
        release()
    audit( request , KIND_AUTH , "owner entered an instance" , { "instance": body.iid } )
    return LoginLinkReply( **link_reply( credential , info ) )


@route(
    "POST /api/owner/control" , summary="Go back to the Instances screen" ,
    tag="Instances" , role=OWNER , errors=( 404 , ) ,
)
def return_to_control( request: Request ) -> LoginLinkReply:
    """The seat's way back: a one-use, 60-second login link for the control
    owner (INST-22). Only the seat's own session may ask; it 404s anywhere
    else, so it says nothing to anyone but the owner."""
    user = actor_from( request ).user
    if in_control( request ) or not user.is_seat:
        raise Refused( 404 , "not found" , code=CODE_NOT_FOUND )
    refuse_key_born( request )
    control = manager_from( request ).control
    owner_id = users.get_owner_id( control )
    if owner_id is None:
        # No control owner yet: bootstrap makes one.
        raise Refused( 404 , "not found" , code=CODE_NOT_FOUND )
    credential , info = login_tokens.issue_login_link( control , owner_id , login_tokens.once( HAND_OFF_TTL_SECONDS ) )
    audit( request , KIND_AUTH , "owner went back to control" )
    return LoginLinkReply( **link_reply( credential , info ) )
