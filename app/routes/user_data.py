"""POST /api/admin/users/{user_id}/copy-from (portal contract capability
user_data_copy): one account's data copied to another in this database. What
ProjectPortal's "Duplicate a person" and "Import data from someone" call after
making the account. What is copied is the parts the app registered
(app/models/user_data.py). Go's twin is server/routes/user_data.go."""
from __future__ import annotations

from typing import Annotated , ClassVar , Literal

from msgspec import UNSET , Meta , UnsetType
from starlette.requests import Request

from app.apidocs import ADMIN , Reply , route
from app.core.logs import KIND_ADMIN
from app.core.security import actor_from
from app.models import user_data
from app.models import webhooks
from app.routes.admin import UserIDPath
from app.routes.helpers import Refused , act_on_refusals , get_store
from app.routes.logs import audit
from app.routes.logs import webhook_actor


class CopyUserData( UserIDPath ):
    from_user_id: Annotated[ int , Meta( ge=1 , description="The account whose data is copied. user_id, in the path, receives the copy." , extra={ "error": "invalid from_user_id" } ) ]
    on_name_clash: Annotated[ Literal[ "suffix" , "merge" , "skip" ] , Meta( description="A record whose name the target already has: suffix (the default) copies it with \" (from <source's name>)\" added; merge puts its items into the target's record of that name where the part supports it, and is suffix elsewhere; skip leaves it out." , extra={ "error": "on_name_clash must be suffix, merge or skip" } ) ] | UnsetType = UNSET
    dry_run: Annotated[ bool , Meta( description="Say what would be copied, and write nothing." ) ] = False


class UserDataPart( Reply ):
    api_name: ClassVar[ str ] = "UserDataPart"
    name: Annotated[ str , Meta( description="The part: a kind of record, as the app registered it." ) ]
    copied: Annotated[ int , Meta( description="Records copied as new ones." ) ]
    merged: Annotated[ int , Meta( description="Records whose items went into the target's record of the same name (on_name_clash merge)." ) ]
    skipped: Annotated[ int , Meta( description="Records not copied: a name clash under skip, or what the target already had of its own." ) ]
    clashes: Annotated[ list[ str ] , Meta( description="The source's names the target already had, at most 50; the counts cover the rest." ) ]


class UserDataNotCopied( Reply ):
    api_name: ClassVar[ str ] = "UserDataNotCopied"
    name: str
    reason: str


class CopyUserDataReply( Reply ):
    dry_run: bool
    parts: Annotated[ list[ UserDataPart ] , Meta( description="What each part copied, in the order the app registered them." ) ]
    not_copied: Annotated[ list[ UserDataNotCopied ] , Meta( description="The kinds of record this app never copies, and why: records shared between people." ) ]


@route(
    "POST /api/admin/users/{user_id}/copy-from" , summary="Copy another account's data into this one" ,
    tag="Admin" , role=ADMIN , errors=( 400 , 404 , 409 ) ,
    description="Copies what from_user_id made in the app (its themes and shortcuts, its files, and the "
    "app's own records) to user_id, as new records, in one step: all of it or none. Sessions, API keys, "
    "login and invite links, webhooks, the password, the PIN and two-factor are never copied. Themes "
    "and shortcuts are copied only to an account with none of its own. 409 when either account is the "
    "owner, an owner seat or a service account; the owner rule applies to both accounts. dry_run says "
    "what would be copied and writes nothing." ,
    mcp="admin_copy_user_data" ,
)
def copy_user_data( request: Request , body: CopyUserData ) -> CopyUserDataReply:
    options = user_data.CopyOptions(
        on_name_clash=user_data.CLASH_SUFFIX if isinstance( body.on_name_clash , UnsetType ) else body.on_name_clash ,
        dry_run=body.dry_run ,
    )
    try:
        with act_on_refusals( "copy data to or from" ):
            report = user_data.copy_user_data( get_store( request ) , body.user_id , body.from_user_id , actor_from( request ).user.id , options )
    except ( user_data.CopySameAccountError , user_data.CopyClashModeError ) as refusal:
        raise Refused( 400 , str( refusal ) ) from None
    except user_data.CopyNoSuchUserError:
        raise Refused( 404 , "no such user" ) from None
    except user_data.CopyNeverError as refusal:
        raise Refused( 409 , str( refusal ) ) from None
    reply = CopyUserDataReply(
        dry_run=report.dry_run ,
        parts=[ UserDataPart( name=part.name , copied=part.copied , merged=part.merged , skipped=part.skipped , clashes=part.clashes ) for part in report.parts ] ,
        not_copied=[ UserDataNotCopied( name=part.name , reason=part.reason ) for part in report.not_copied ] ,
    )
    if report.dry_run:
        return reply
    counts = [ { "name": part.name , "copied": part.copied , "merged": part.merged , "skipped": part.skipped } for part in report.parts ]
    audit( request , KIND_ADMIN , "user data copied" , { "user_id": body.user_id , "from_user_id": body.from_user_id , "on_name_clash": options.on_name_clash , "parts": counts } )
    request.app.state.webhooks.emit( get_store( request ) , webhooks.EVENT_USER_DATA_COPIED , { "from_user_id": body.from_user_id , "to_user_id": body.user_id , "parts": counts } , actor=webhook_actor( request ) )
    return reply
