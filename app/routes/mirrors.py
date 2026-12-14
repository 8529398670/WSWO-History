"""Mirrors (portal contract capability user_data_mirror, spec AUTH-69..76):
one account's data kept copied into another, and back when two-way. See
app/models/mirrors.py. Go's twin is server/routes/mirrors.go."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Annotated , ClassVar , Iterator , Literal

import msgspec
from msgspec import UNSET , Meta , UnsetType
from starlette.requests import Request

from app.apidocs import ADMIN , PATH , QUERY , Reply , route
from app.apidocs import Request as RequestType
from app.core.logs import KIND_ADMIN
from app.core.security import actor_from
from app.models import mirrors , user_data
from app.models import webhooks
from app.routes.helpers import DateTime , Refused , act_on_refusals , get_store
from app.routes.logs import audit
from app.routes.logs import webhook_actor
from app.routes.user_data import UserDataNotCopied


class MirrorIDPath( RequestType ):
    mirror_id: Annotated[ int , PATH , Meta( ge=1 , description="The mirror's id, from GET /api/admin/mirrors (admin_list_mirrors over MCP)." , extra={ "error": "invalid mirror id" } ) ]


class CreateMirror( RequestType ):
    from_user_id: Annotated[ int , Meta( ge=1 , description="The account whose data is mirrored." , extra={ "error": "invalid from_user_id" } ) ]
    to_user_id: Annotated[ int , Meta( ge=1 , description="The account that receives the copies." , extra={ "error": "invalid to_user_id" } ) ]
    two_way: Annotated[ bool , Meta( description="Mirror to_user_id's data back to from_user_id too. When a record changed on both sides, the later change wins." ) ] = False
    on_name_clash: Annotated[ Literal[ "suffix" , "merge" , "skip" ] , Meta( description="A record whose name the other account already has: suffix (the default) copies it with \" (from <name>)\" added; skip leaves it out. merge is suffix here." , extra={ "error": "on_name_clash must be suffix, merge or skip" } ) ] | UnsetType = UNSET


class ListMirrors( RequestType ):
    user_id: Annotated[ int , QUERY , Meta( ge=0 , description="Only the mirrors this account is on, either side." , extra={ "error": "invalid user id" } ) ] = 0


class DeleteMirror( MirrorIDPath ):
    remove_copies: Annotated[ bool , Meta( description="Delete the copies the mirror made too. Without it they stay, as ordinary records of the account they are in." ) ] = False


class MirrorPartReport( Reply ):
    api_name: ClassVar[ str ] = "MirrorPart"
    name: str
    copied: Annotated[ int , Meta( description="New records copied to the other side." ) ]
    updated: Annotated[ int , Meta( description="Copies brought up to date." ) ]
    deleted: Annotated[ int , Meta( description="Copies deleted because their record was." ) ]
    conflicts: Annotated[ int , Meta( description="Two-way: records changed on both sides; the later change won." ) ]
    skipped: Annotated[ int , Meta( description="Records left out: a name clash under skip, or one the part could not copy now." ) ]


class Mirror( Reply ):
    api_name: ClassVar[ str ] = "Mirror"
    api_doc: ClassVar[ str ] = "A mirror: from_user_id's data kept copied into to_user_id's, and back when two_way."
    id: int
    from_user_id: int
    to_user_id: int
    two_way: bool
    on_name_clash: str
    created_by: int
    created_at: DateTime
    last_sync_at: DateTime | None
    last_report: list[ MirrorPartReport ]
    not_mirrored: list[ UserDataNotCopied ]
    last_error: str


class MirrorReply( Reply ):
    mirror: Mirror | None


class MirrorsReply( Reply ):
    mirrors: list[ Mirror ]


class DeleteMirrorReply( Reply ):
    ok: bool
    removed: Annotated[ int , Meta( description="Copies deleted (remove_copies)." ) ]


def mirror_row( mirror: mirrors.Mirror ) -> Mirror:
    return msgspec.convert( mirror.to_record() , Mirror )


@contextmanager
def mirror_refusals( what: str ) -> Iterator[ None ]:
    """The answer to a mirror route's error: the owner rule's, and the
    refusals of a copy."""
    try:
        with act_on_refusals( what ):
            yield
    except ( user_data.CopySameAccountError , user_data.CopyClashModeError ) as refusal:
        raise Refused( 400 , str( refusal ) ) from None
    except mirrors.MirrorNotFoundError:
        raise Refused( 404 , "mirror not found" ) from None
    except user_data.CopyNoSuchUserError:
        raise Refused( 404 , "no such user" ) from None
    except ( user_data.CopyNeverError , mirrors.MirrorExistsError ) as refusal:
        raise Refused( 409 , str( refusal ) ) from None


@route(
    "POST /api/admin/mirrors" , summary="Mirror one account's data into another" , tag="Admin" , role=ADMIN ,
    errors=( 400 , 404 , 409 ) ,
    description="Copies what from_user_id makes in the app to to_user_id, and keeps the copies current: new "
    "records, changes and deletes follow within about a minute. two_way mirrors to_user_id's back as well; "
    "when a record changed on both sides, the later change wins. Records that arrived through a mirror are "
    "never mirrored onward. The parts are copy-from's (themes and shortcuts are not mirrored); the refusals "
    "are copy-from's, plus 409 when the two accounts already have a mirror. The first sync runs now, and the "
    "reply carries its report." ,
    mcp="admin_create_mirror" ,
)
def create_mirror( request: Request , body: CreateMirror ) -> MirrorReply:
    """Sets up a mirror and runs its first sync."""
    on_name_clash = "" if isinstance( body.on_name_clash , UnsetType ) else body.on_name_clash
    with mirror_refusals( "mirror data to or from" ):
        mirror = mirrors.create_mirror( get_store( request ) , body.from_user_id , body.to_user_id , body.two_way , on_name_clash , actor_from( request ).user.id )
    audit( request , KIND_ADMIN , "mirror created" , {
        "mirror_id": mirror.id , "from_user_id": mirror.from_user_id , "to_user_id": mirror.to_user_id ,
        "two_way": mirror.two_way , "on_name_clash": mirror.on_name_clash ,
    } )
    request.app.state.webhooks.emit( get_store( request ) , webhooks.EVENT_MIRROR_CREATED , { "mirror_id": mirror.id , "from_user_id": mirror.from_user_id , "to_user_id": mirror.to_user_id , "two_way": mirror.two_way } , actor=webhook_actor( request ) )
    return MirrorReply( mirror=mirror_row( mirror ) )


@route(
    "GET /api/admin/mirrors" , summary="Mirrors between accounts" , tag="Admin" , role=ADMIN ,
    description="Every mirror, or with user_id only those that account is on, with each one's last sync, its "
    "report and any error." ,
    mcp="admin_list_mirrors" ,
)
def list_mirrors( request: Request , body: ListMirrors ) -> MirrorsReply:
    """Every mirror, or one account's."""
    return MirrorsReply( mirrors=[ mirror_row( mirror ) for mirror in mirrors.list_mirrors( get_store( request ) , body.user_id ) ] )


@route(
    "POST /api/admin/mirrors/{mirror_id}/sync" , summary="Bring a mirror up to date now" , tag="Admin" , role=ADMIN ,
    errors=( 404 , 409 ) ,
    description="Runs the mirror's sync now and answers with it; the sync also runs on its own every 30 "
    "seconds or so." ,
    mcp="admin_sync_mirror" ,
)
def sync_mirror( request: Request , body: MirrorIDPath ) -> MirrorReply:
    """Runs one mirror's sync now, rather than waiting for the job."""
    with mirror_refusals( "mirror data to or from" ):
        mirror = mirrors.sync_mirror( get_store( request ) , body.mirror_id )
    return MirrorReply( mirror=mirror_row( mirror ) )


@route(
    "POST /api/admin/mirrors/{mirror_id}/delete" , summary="End a mirror" , tag="Admin" , role=ADMIN ,
    errors=( 404 , ) ,
    description="The mirror stops. Its copies stay, as ordinary records of the account they are in, unless "
    "remove_copies is true." ,
    mcp="admin_delete_mirror" , destructive=True ,
)
def delete_mirror( request: Request , body: DeleteMirror ) -> DeleteMirrorReply:
    """Ends a mirror."""
    with mirror_refusals( "end a mirror of" ):
        mirror , removed = mirrors.delete_mirror( get_store( request ) , body.mirror_id , body.remove_copies , actor_from( request ).user.id )
    audit( request , KIND_ADMIN , "mirror deleted" , {
        "mirror_id": mirror.id , "from_user_id": mirror.from_user_id , "to_user_id": mirror.to_user_id ,
        "remove_copies": body.remove_copies , "removed": removed ,
    } )
    request.app.state.webhooks.emit( get_store( request ) , webhooks.EVENT_MIRROR_DELETED , { "mirror_id": mirror.id , "from_user_id": mirror.from_user_id , "to_user_id": mirror.to_user_id , "removed": removed } , actor=webhook_actor( request ) )
    return DeleteMirrorReply( ok=True , removed=removed )
