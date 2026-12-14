"""User accounts, and the owner.

Links are the way in. A password is optional and off by default (see
app/models/passwords.py): an account gets one only by signing in with a link
first, so there is no signup, and the owner decides whether passwords work at
all. See references/architecture.md.

The owner is the one admin who outranks the others. It exists for a single
decision the admin role cannot settle by itself: who may permanently delete
an admin. Without it, any admin can delete any other, and the last one to act
wins.

It is recorded as one id in the meta bucket rather than as a role beside
admin and user. Roles are also what API keys carry and what narrow_role
compares, so a third one would spread into key scoping, role validation, and
every role check in the app -- all to express something that only matters to
a few account-management routes. As a marker, the owner is an ordinary admin
everywhere else.

The invariant: the owner is always an existing, enabled admin, or there is no
owner because there are no admins. Every path keeps it -- the first admin
created becomes the owner (create_user), nothing may delete or disable the
owner (app/models/credentials.py), and ownership only moves to another
enabled admin (transfer_owner). That is also why the first-run bootstrap
never fires again once an owner exists.
"""
from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from typing import Any

from app.core import encryption
from app.core.db import BUCKET_META , BUCKET_USERS , Record , Store , Transaction
from app.core.error_codes import CODE_OWNER_SEAT , Coded
from app.models import from_iso , to_iso , utc_now

# Runs one instance under the owner: everything an admin does, plus acting on
# admins, which inside an instance otherwise only the owner seat may (spec
# INST-26). Only the owner grants it, and no API key carries it: a key of such
# an account is an admin key.
ROLE_INSTANCE_ADMIN = "instance_admin"
ROLE_ADMIN = "admin"
ROLE_USER = "user"
# Sees what a user sees and changes nothing: the global guard in
# app/core/security.py (ViewOnly) answers 403 view_only to anything but a
# read. Ranked below user, so a key or a link can always narrow to it.
ROLE_VIEWER = "viewer"

# Lowest first, viewer < user < admin < instance_admin. narrow_role and every
# "may not outrank" check compare these. An unknown role ranks 0, below a
# viewer, so a bad row never grants anything.
ROLE_RANK = { ROLE_VIEWER: 1 , ROLE_USER: 2 , ROLE_ADMIN: 3 , ROLE_INSTANCE_ADMIN: 4 }

# The roles an API key, an invite link or a new account may carry.
# instance_admin is granted only through set_user_role, by the owner
# (valid_account_role).
ROLES = ( ROLE_ADMIN , ROLE_USER , ROLE_VIEWER )

META_OWNER_KEY = "owner_user_id"

# An account's kind. A person signs in; a service account (ProjectPortal's
# own, see app/models/portal.py) only ever has API keys. Records written
# before kinds existed have none, and read as a person.
KIND_PERSON = "person"
KIND_SERVICE = "service"
# The owner seat: the owner's account inside one instance (spec INST-21). It
# is that instance's meta owner, holds sessions and keys but never a password,
# PIN, two-factor or a login link it asked for itself, and nothing in the
# instance acts on it.
KIND_OWNER = "owner"

# control.db's scope: the owner's own database, above every instance (spec
# INST-3). The same "c" as app.core.instances.CONTROL_SCOPE.
CONTROL_SCOPE = "c"


class ServiceAccountError( Exception ):
    """Refusal for a way in, or the owner's seat, for a service account
    (KIND_SERVICE): it has API keys only, and is never signed into."""

    def __init__( self ) -> None:
        super().__init__( "a service account has API keys only, and is never signed into" )


class OwnerSeatError( Coded ):
    """Refusal for a password, PIN, two-factor or a login link of its own for
    the owner seat. The owner signs in on the control side and is handed into
    an instance from there (spec INST-21)."""

    def __init__( self ) -> None:
        super().__init__(
            409 ,
            CODE_OWNER_SEAT ,
            "the owner's account in an instance has no password, PIN, two-factor or login link of its own; the owner signs in on the Instances screen" ,
        )


class NoInstanceAdminHereError( Exception ):
    """Refusal for instance_admin outside an instance."""

    def __init__( self ) -> None:
        super().__init__( "instance_admin exists only inside an instance" )


class NotASeatError( Exception ):
    """A database whose owner is an ordinary account, where an instance's
    owner seat was expected: a database from before instances, which
    move_owner_to_control converts."""

    def __init__( self ) -> None:
        super().__init__( "this database's owner is not an owner seat" )


class NotAdminError( Exception ):
    """Refusal for making a non-admin, or a disabled admin, the owner."""

    def __init__( self ) -> None:
        super().__init__( "the owner must be an enabled admin" )


@dataclass
class User:
    id: int
    display_name: str
    role: str
    created_at: datetime
    disabled_at: datetime | None = None
    # When the account stops working, or None for never. Past it the account
    # counts as disabled everywhere (see disabled), and housekeeping disables
    # it for good and revokes its access (credentials.expire_due_accounts).
    expires_at: datetime | None = None
    # KIND_PERSON or KIND_SERVICE.
    kind: str = KIND_PERSON
    # A service account the owner lets make one-time login links for the
    # owner (portal contract owner_sign_in, see app/models/portal.py). Only
    # the owner turns it on or off. Older records have none: off.
    signs_in_owner: bool = False
    # The service account a control key made inside a new instance (portal
    # contract instance_admin_sign_in, spec INST-26, INST-33). It alone,
    # besides the seat, may reissue an instance admin's login link. Set only
    # by portal.connect_portal_from_control, never by a route.
    made_by_control: bool = False
    # The optional PIN asked for when someone signs back in through an
    # invite link. It is not a password: nothing else checks it. See
    # app/models/pins.py.
    pin_hash: str = ""
    # What password sign-in needs: a unique name to look the account up by,
    # since display names are not unique, and a bcrypt hash of what the
    # browser derived from the password. See app/models/passwords.py.
    username: str = ""
    password_hash: str = ""
    # The owner's per-account block. It stops the password working and keeps
    # the hash, so unblocking restores it.
    password_blocked: bool = False
    # TOTP secrets are encrypted here as well as with the record, because
    # server.encrypt_at_rest can be off and a secret cannot be hashed. See
    # app/models/two_factor.py.
    totp_secret: str = ""
    totp_pending: str = ""
    totp_last_step: int = 0
    recovery_hashes: list[ str ] = field( default_factory=list )
    # The keyboard shortcuts this person changed, by action name. See
    # app/models/shortcuts.py.
    shortcuts: dict[ str , str ] = field( default_factory=dict )
    # This person's own list on the Appearance screen; None follows the app's
    # defaults; themes_builtins is which built-in themes it has seen. theme_id
    # is the one they use. See app/models/themes.py.
    themes: list[ dict[ str , Any ] ] | None = None
    themes_builtins: int = 0
    theme_id: str = ""

    @property
    def expired( self ) -> bool:
        return self.expires_at is not None and utc_now() >= self.expires_at

    @property
    def disabled( self ) -> bool:
        """Switched off, or past its expiry. Every check that refuses a
        disabled account -- sessions, keys, login links, passwords -- reads
        this, so an expired account is refused the moment it expires, not
        when housekeeping next runs."""
        return self.disabled_at is not None or self.expired

    @property
    def is_service( self ) -> bool:
        """A service account: keys only, never signed into."""
        return self.kind == KIND_SERVICE

    @property
    def is_admin( self ) -> bool:
        """An admin or an instance admin: anyone with admin powers."""
        return is_admin_role( self.role )

    @property
    def is_instance_admin( self ) -> bool:
        return self.role == ROLE_INSTANCE_ADMIN

    @property
    def is_seat( self ) -> bool:
        """The owner seat of an instance (KIND_OWNER)."""
        return self.kind == KIND_OWNER

    def to_record( self ) -> Record:
        return {
            "id": self.id ,
            "display_name": self.display_name ,
            "role": self.role ,
            "created_at": to_iso( self.created_at ) ,
            "disabled_at": to_iso( self.disabled_at ) ,
            "expires_at": to_iso( self.expires_at ) ,
            "kind": self.kind ,
            "signs_in_owner": self.signs_in_owner ,
            "made_by_control": self.made_by_control ,
            "pin_hash": self.pin_hash ,
            "username": self.username ,
            "password_hash": self.password_hash ,
            "password_blocked": self.password_blocked ,
            "totp_secret": self.totp_secret ,
            "totp_pending": self.totp_pending ,
            "totp_last_step": self.totp_last_step ,
            "recovery_hashes": self.recovery_hashes ,
            "shortcuts": self.shortcuts ,
            "themes": self.themes ,
            "themes_builtins": self.themes_builtins ,
            "theme_id": self.theme_id ,
        }

    @classmethod
    def from_record( cls , record: Record ) -> "User":
        return cls(
            id=record[ "id" ] ,
            display_name=record[ "display_name" ] ,
            role=record[ "role" ] ,
            created_at=from_iso( record[ "created_at" ] ) ,
            disabled_at=from_iso( record.get( "disabled_at" ) ) ,
            expires_at=from_iso( record.get( "expires_at" ) ) ,
            kind=record.get( "kind" ) or KIND_PERSON ,
            signs_in_owner=record.get( "signs_in_owner" , False ) ,
            made_by_control=record.get( "made_by_control" , False ) ,
            pin_hash=record.get( "pin_hash" , "" ) ,
            username=record.get( "username" , "" ) ,
            password_hash=record.get( "password_hash" , "" ) ,
            password_blocked=record.get( "password_blocked" , False ) ,
            totp_secret=record.get( "totp_secret" , "" ) ,
            totp_pending=record.get( "totp_pending" , "" ) ,
            totp_last_step=record.get( "totp_last_step" , 0 ) ,
            recovery_hashes=record.get( "recovery_hashes" , [] ) ,
            shortcuts=record.get( "shortcuts" ) or {} ,
            themes=record.get( "themes" ) ,
            themes_builtins=record.get( "themes_builtins" , 0 ) ,
            theme_id=record.get( "theme_id" , "" ) ,
        )


def valid_role( role: str ) -> bool:
    """A role an API key, an invite link or a new account may carry: admin,
    user or viewer. instance_admin is granted only through set_user_role, by
    the owner (valid_account_role)."""
    return role in ROLES


def valid_account_role( role: str ) -> bool:
    """A role an existing account may be given: valid_role, or
    instance_admin."""
    return valid_role( role ) or role == ROLE_INSTANCE_ADMIN


def role_rank( role: str ) -> int:
    """Where a role sits, viewer lowest. Anything unknown ranks 0, below a
    viewer, so a bad value can only ever narrow."""
    return ROLE_RANK.get( role , 0 )


def is_admin_role( role: str ) -> bool:
    """admin, and every role above it."""
    return role_rank( role ) >= role_rank( ROLE_ADMIN )


def lower_role( first: str , second: str ) -> str:
    """The lower of two roles: the ceiling a key or a minted key gets. A role
    that is not a known one fails closed to viewer."""
    result = first if role_rank( first ) <= role_rank( second ) else second
    return result if result in ROLE_RANK else ROLE_VIEWER


def valid_display_name( display_name: str ) -> bool:
    """Bounds the one piece of free text a user controls. The cap is about
    keeping the database and the UI sane; escaping for display is the
    frontend's job (static/js/dom.js never uses innerHTML for user values)."""
    return isinstance( display_name , str ) and 1 <= len( display_name.strip() ) <= 80


def create_user( store: Store , display_name: str , role: str , expires_at: datetime | None = None ) -> User:
    """Store a new account. The first admin ever created -- by the first-run
    bootstrap or `manage bootstrap-admin` -- also becomes the owner, in the
    same transaction, so there is no moment where admins exist and no owner
    does.

    Ids come from the bucket's sequence and are never reused, so a deleted
    account's id can never come back as a different person."""
    with store.transaction() as tx:
        return create_user_tx( tx , display_name , role , expires_at )


def create_user_tx( tx: Transaction , display_name: str , role: str , expires_at: datetime | None = None ) -> User:
    """create_user inside the caller's transaction, for an account that has to
    be created together with something else -- joining through an invite link
    creates the account, takes a place on the link, and starts the session
    all at once."""
    if not valid_role( role ):
        raise ValueError( f"invalid role: {role!r}" )
    user = User(
        id=tx.next_sequence( BUCKET_USERS ) ,
        display_name=display_name.strip() ,
        role=role ,
        created_at=utc_now() ,
        expires_at=expires_at ,
    )
    if role == ROLE_ADMIN and owner_adoptable( tx.store ) and owner_id_tx( tx ) is None:
        # The owner never expires.
        user.expires_at = None
        _set_owner_tx( tx , user.id )
    tx.put( BUCKET_USERS , user.id , user.to_record() )
    return user


def get_user( store: Store , user_id: int ) -> User | None:
    record = store.get( BUCKET_USERS , user_id )
    return None if record is None else User.from_record( record )


def list_users( store: Store ) -> list[ User ]:
    return [ User.from_record( record ) for _ , record in store.all( BUCKET_USERS ) ]


class RenameConflictError( Exception ):
    """The name was not what the caller expected: someone changed it since.
    current is the name it has now."""

    def __init__( self , current: str ) -> None:
        super().__init__( "the name was changed somewhere else in the meantime" )
        self.current = current


def rename_user( store: Store , user_id: int , display_name: str , expect: str | None = None ) -> bool:
    """Goes through update_value rather than get_user followed by a put. The
    read and the write land in one transaction, which is what stops two
    concurrent admin requests from each reading the old row and the slower one
    silently discarding the other's change.

    Disabling an account is not here: it has to take the account's sessions
    and login links with it in the same transaction, so it lives in
    app/models/credentials.py beside the other operations that span
    buckets.

    expect, when given, is the name the caller believes is stored, checked
    in the same transaction: RenameConflictError if it is not. It is what
    makes an undo of a rename safe -- putting the old name back must not
    overwrite one somebody chose in another tab since."""

    def mutate( record: Record ) -> None:
        if expect is not None and record[ "display_name" ] != expect.strip():
            raise RenameConflictError( record[ "display_name" ] )
        record[ "display_name" ] = display_name.strip()

    return store.update_value( BUCKET_USERS , user_id , mutate ) is not None


def any_admin_exists( store: Store ) -> bool:
    """Decides whether the server prints a first-run login link on boot. Once
    one enabled admin exists, that bootstrap path stays closed."""
    return any( user.is_admin and not user.disabled for user in list_users( store ) )


def owner_id_tx( tx: Transaction ) -> int | None:
    """The owner's id inside the caller's transaction, or None."""
    record = tx.get( BUCKET_META , META_OWNER_KEY )
    return None if record is None else record[ "user_id" ]


class OwnerProtectedError( Exception ):
    """Refusal for acting on the owner: deleting, disabling, revoking, or
    (from the web) anything else may_act_on_tx guards. Move ownership first:
    manage transfer-owner."""

    def __init__( self ) -> None:
        super().__init__(
            "the owner account cannot be deleted, disabled, or have its access revoked "
            "-- transfer ownership first (manage transfer-owner)"
        )


class OwnerRequiredError( Exception ):
    """Refusal for an admin who is not the owner acting on another admin."""

    def __init__( self ) -> None:
        super().__init__( "only the owner can do this to an admin account" )


def may_act_on_tx( tx: Transaction , actor_id: int | None , target: User | dict | None ) -> None:
    """The one rule for an admin acting on someone else's account, read
    inside the caller's transaction so ownership cannot move between the
    check and the change:

    - nobody acts on the owner, or on an instance's owner seat
      (OwnerProtectedError);
    - only the owner acts on another admin (OwnerRequiredError).

    Inside an instance (spec INST-26) the owner is the seat, and an instance
    admin sits between it and the admins:

    - only the owner acts on an instance admin (OwnerRequiredError), so one
      instance admin never acts on another;
    - an instance admin, or the owner, acts on an admin (OwnerRequiredError
      otherwise: inside an instance "the owner" in that error's code means
      the seat or an instance admin).

    An actor_id of None is the operator, through the CLI, and acting on your
    own account is your own business; neither is refused here. A route that
    also refuses acting on yourself (deleting, changing your own role) checks
    that first, with its own error. A missing target passes: the caller
    answers "no such user" itself.

    Every route that changes another account goes through this -- deleting,
    role, 2FA reset, login links, disabling, revoking, ending sessions, and
    minting, revoking, deleting or restoring an API key for someone else -- so
    the rule cannot be forgotten on one door and kept on the others."""
    if target is None or actor_id is None:
        return
    user = target if isinstance( target , User ) else User.from_record( target )
    if actor_id == user.id:
        return
    owner_id = owner_id_tx( tx )
    if user.id == owner_id or user.is_seat:
        raise OwnerProtectedError()
    if actor_id == owner_id:
        return
    if user.is_instance_admin:
        raise OwnerRequiredError()
    if not user.is_admin:
        return
    actor = tx.get( BUCKET_USERS , actor_id )
    if actor is None:
        raise OwnerRequiredError()
    acting = User.from_record( actor )
    if not acting.is_instance_admin or acting.disabled:
        raise OwnerRequiredError()


def may_act_on_id_tx( tx: Transaction , actor_id: int | None , user_id: int ) -> None:
    """may_act_on_tx for a caller holding only the target's id."""
    if actor_id is None or actor_id == user_id:
        return
    may_act_on_tx( tx , actor_id , tx.get( BUCKET_USERS , user_id ) )


def may_act_on( store: Store , actor_id: int | None , user_id: int ) -> None:
    """may_act_on_tx in its own transaction, for a route that must refuse
    before it does anything else. Where the change is a write, check inside
    it instead."""
    with store.transaction() as tx:
        may_act_on_id_tx( tx , actor_id , user_id )


def _set_owner_tx( tx: Transaction , user_id: int ) -> None:
    tx.put( BUCKET_META , META_OWNER_KEY , { "user_id": user_id } )


def get_owner_id( store: Store ) -> int | None:
    record = store.get( BUCKET_META , META_OWNER_KEY )
    return None if record is None else record[ "user_id" ]


def ensure_owner( store: Store ) -> int | None:
    """Adopt an owner for a database that predates the marker: the lowest-id
    enabled admin, which on any database that started from the first-run
    bootstrap is the account that bootstrap created. A no-op once an owner is
    recorded, so it is safe to call on every boot."""
    with store.transaction() as tx:
        owner_id = owner_id_tx( tx )
        if owner_id is not None:
            return owner_id
        if not owner_adoptable( tx.store ):
            return None
        for _key , record in tx.all( BUCKET_USERS ):  # key order is id order
            user = User.from_record( record )
            if user.is_admin and not user.disabled:
                _set_owner_tx( tx , user.id )
                return user.id
    return None


def transfer_owner( store: Store , user_id: int ) -> User | None:
    """Hand ownership to another enabled admin; None if there is no such user.

    Reachable only from the CLI: ownership is the one thing the web UI cannot
    change about itself, so a compromised admin session cannot promote itself
    past the other admins."""
    with store.transaction() as tx:
        record = tx.get( BUCKET_USERS , user_id )
        if record is None:
            return None
        user = User.from_record( record )
        if user.is_service:
            raise ServiceAccountError()
        if not user.is_admin or user.disabled:
            raise NotAdminError()
        # The owner never expires: an expiry set while it was an ordinary
        # admin goes with the promotion.
        if user.expires_at is not None:
            user.expires_at = None
            tx.put( BUCKET_USERS , user_id , user.to_record() )
        _set_owner_tx( tx , user_id )
    return user


def owner_adoptable( store: Store ) -> bool:
    """Whether a database may take an admin as its owner by itself (the first
    admin created, ensure_owner). control.db and a database with no scope
    may; an instance never does, because its owner is the seat it was created
    with, and an admin adopted there would hold the owner's powers in that
    instance."""
    return store.scope in ( "" , CONTROL_SCOPE )


def ensure_seat( store: Store ) -> int:
    """Give an instance database its owner seat, once: a KIND_OWNER admin
    named "Owner", marked as the owner. Answers the seat's id, new or
    existing. A database whose owner marker names someone who is not a seat
    is refused (NotASeatError): that is a database from before instances,
    which move_owner_to_control converts."""
    with store.transaction() as tx:
        seat_id = owner_id_tx( tx )
        if seat_id is not None:
            record = tx.get( BUCKET_USERS , seat_id )
            if record is None or not User.from_record( record ).is_seat:
                raise NotASeatError()
            return seat_id
        seat = User( id=tx.next_sequence( BUCKET_USERS ) , display_name="Owner" , role=ROLE_ADMIN , created_at=utc_now() , kind=KIND_OWNER )
        tx.put( BUCKET_USERS , seat.id , seat.to_record() )
        _set_owner_tx( tx , seat.id )
        return seat.id


def move_owner_to_control( instance: Store , control: Store ) -> int:
    """The owner's part of moving a database from before instances into an
    instance (spec INST-40). The owner of instance -- an ordinary account
    until now -- gets an account in control, the new owner there, with the
    same name, username, password and two-factor (opened under instance's
    root key and sealed again under control's). The install salt goes along,
    since password digests are salted with it. Then the account in instance
    becomes its owner seat: kind owner, no password, PIN or two-factor. Its
    id, sessions and keys stay, so the owner's data, browser and scripts keep
    working there. Doing it twice does nothing the second time. Answers the
    control owner's id."""
    owner_id = get_owner_id( instance )
    if owner_id is None:
        raise ValueError( "the database has no owner to move" )
    owner = get_user( instance , owner_id )
    if owner is None:
        raise ValueError( "the database's owner marker names no account" )
    control_owner_id = get_owner_id( control )
    if owner.is_seat and control_owner_id is not None:
        return control_owner_id

    from app.models.passwords import META_SALT_KEY

    salt = instance.get( BUCKET_META , META_SALT_KEY )

    def reseal( sealed: str ) -> str:
        if not sealed:
            return ""
        plain = encryption.xchacha_decrypt_string( encryption.subkey( instance.root , encryption.PURPOSE_TOTP ) , sealed )
        return encryption.xchacha_encrypt_string( encryption.subkey( control.root , encryption.PURPOSE_TOTP ) , plain )

    if control_owner_id is None:
        with control.transaction() as tx:
            moved = create_user_tx( tx , owner.display_name , ROLE_ADMIN )
            moved.username = owner.username
            moved.password_hash = owner.password_hash
            moved.password_blocked = owner.password_blocked
            moved.totp_secret = reseal( owner.totp_secret )
            moved.totp_pending = reseal( owner.totp_pending )
            moved.totp_last_step = owner.totp_last_step
            moved.recovery_hashes = list( owner.recovery_hashes )
            tx.put( BUCKET_USERS , moved.id , moved.to_record() )
            if salt is not None:
                tx.put( BUCKET_META , META_SALT_KEY , salt )
            # create_user_tx made it the owner: control.db's first admin.
            control_owner_id = moved.id

    def seat( record: Record ) -> None:
        record[ "kind" ] = KIND_OWNER
        record[ "display_name" ] = "Owner"
        record[ "expires_at" ] = None
        record[ "disabled_at" ] = None
        record[ "pin_hash" ] = ""
        record[ "username" ] = ""
        record[ "password_hash" ] = ""
        record[ "password_blocked" ] = False
        record[ "totp_secret" ] = ""
        record[ "totp_pending" ] = ""
        record[ "totp_last_step" ] = 0
        record[ "recovery_hashes" ] = []

    instance.update_value( BUCKET_USERS , owner_id , seat )
    return control_owner_id
