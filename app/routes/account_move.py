"""Moving one account to another instance of this container (portal contract
capability account_move, spec INST-42..46): the owner's, or ProjectPortal's
control key's, one call for what export and import do between two
containers. See app/models/account_move.py. Go twin:
server/routes/account_move.go.

Synchronous: it runs in a worker thread, and the export in one more.
"""
from __future__ import annotations

from typing import Annotated

from msgspec import Meta
from starlette.requests import Request

from app.apidocs import ADMIN , PATH , Reply , route
from app.core.logs import KIND_ADMIN
from app.core.security import RequireControl , RequireOwnerOrControlKey , manager_from
from app.models import account_move
from app.models import webhooks
from app.routes.helpers import Refused , get_config
from app.routes.logs import audit
from app.routes.logs import webhook_actor
from app.routes.owner_instances import InstancePath
from app.routes.transfer import TransferPart
from app.routes.user_data import UserDataNotCopied


class MoveAccount( InstancePath ):
    user_id: Annotated[ int , PATH , Meta( ge=1 , description="The account to move, in instance iid." , extra={ "error": "invalid user id" } ) ]
    to_iid: Annotated[ str , Meta( description="The instance it moves to, another of this container's." ) ]
    into_user_id: Annotated[ int , Meta( description="An account of to_iid to merge into. Left out, the move creates one with the source's display name, role, expiry and username." ) ] = 0
    # Checked by hand, after the 404s (INST-44's order).
    on_name_clash: Annotated[ str , Meta( description="A record whose name the receiving account already has: suffix (the default), merge or skip, as the import's." ) ] = ""
    dry_run: Annotated[ bool , Meta( description="true runs the whole move and keeps nothing: nothing is created, imported or deleted." ) ] = False
    keep_source: Annotated[ bool , Meta( description="true leaves the source account where it is; by default it is deleted once the move has committed." ) ] = False


class MoveAccountReply( Reply ):
    dry_run: bool
    user_id: Annotated[ int , Meta( description="The receiving account in to_iid; 0 on a dry run that would have created one." ) ]
    created: Annotated[ bool , Meta( description="true when the move made the receiving account (or would have, on a dry run)." ) ]
    source_deleted: Annotated[ bool , Meta( description="false with keep_source, on a dry run, or when the delete after the move failed: then the account is in both instances until it is deleted." ) ]
    parts: Annotated[ list[ TransferPart ] , Meta( description="What each part imported, in the order the app registered them." ) ]
    not_transferred: Annotated[ list[ UserDataNotCopied ] , Meta( description="The kinds of record that did not move, and why." ) ]


@route(
    "POST /api/owner/instances/{iid}/users/{user_id}/move" , summary="Move an account to another instance" ,
    tag="Instances" , role=ADMIN , use=[ RequireControl , RequireOwnerOrControlKey ] , errors=( 400 , 403 , 404 , 409 , 410 , 413 , 503 ) ,
    description="Moves one account of instance iid, with everything it made, into instance to_iid of this "
    "container, in one step: the export and import of an account's data, inside the server, with no size "
    "cap. Records get new ids, names clash by on_name_clash, files are sealed again under the target's keys. "
    "Without into_user_id the move creates the receiving account; unless keep_source, the source account "
    "is deleted once the move has committed. 404 for an instance or account that is not there; 400 when "
    "to_iid is iid; 503 instance_offline, 410 instance_purged or 409 for an archived instance; 409 "
    "owner_seat for an owner seat, 409 for a service account, 409 instance_full past the target's "
    "max_accounts, 409 for a username the target already has; 413 instance_quota past its storage. "
    "For the owner's session in control, or a service account's admin key in control (ProjectPortal's)." ,
    mcp_http="For ProjectPortal's control key, which calls the HTTP API; an MCP connection works inside one instance." ,
)
def move_account( request: Request , body: MoveAccount ) -> MoveAccountReply:
    """Move an account between two instances of this container (INST-42..46)
    and log it in all three logs: control's, and each instance's own."""
    options = account_move.MoveOptions(
        to_iid=body.to_iid , into_user_id=body.into_user_id , on_name_clash=body.on_name_clash ,
        dry_run=body.dry_run , keep_source=body.keep_source ,
    )
    try:
        with account_move.moving( manager_from( request ) , get_config( request ).instances , body.iid , body.user_id , options ) as moved:
            report = moved.report
            reply = MoveAccountReply(
                dry_run=report.dry_run , user_id=moved.user_id , created=moved.created , source_deleted=moved.source_deleted ,
                parts=[ TransferPart( name=part.name , imported=part.copied , merged=part.merged , skipped=part.skipped , clashes=part.clashes ) for part in report.parts ] ,
                not_transferred=[ UserDataNotCopied( name=part.name , reason=part.reason ) for part in report.not_transferred ] ,
            )
            if report.dry_run:
                return reply
            counts = [ { "name": part.name , "imported": part.copied , "merged": part.merged , "skipped": part.skipped } for part in report.parts ]
            audit( request , KIND_ADMIN , "user data exported" , { "user_id": body.user_id , "parts": moved.exported } , scope=body.iid )
            audit( request , KIND_ADMIN , "user data imported" , { "user_id": moved.user_id , "from_display_name": report.from_name , "on_name_clash": options.on_name_clash or "suffix" , "parts": counts } , scope=body.to_iid )
            if moved.source_deleted:
                audit( request , KIND_ADMIN , "user deleted" , { "user_id": body.user_id , "moved": True } , scope=body.iid )
            elif moved.delete_error:
                audit( request , KIND_ADMIN , "moved account not deleted" , { "user_id": body.user_id , "error": moved.delete_error } , scope=body.iid )
            hooks , actor = request.app.state.webhooks , webhook_actor( request )
            hooks.emit( moved.source , webhooks.EVENT_USER_EXPORTED , { "user_id": body.user_id , "parts": moved.exported } , actor=actor )
            hooks.emit( moved.target , webhooks.EVENT_USER_IMPORTED , { "user_id": moved.user_id , "from_display_name": report.from_name , "parts": counts } , actor=actor )
            if moved.source_deleted:
                hooks.emit( moved.source , webhooks.EVENT_USER_DELETED , { "user_id": body.user_id , "moved": True } , actor=actor )
    except account_move.MoveRefusal as refusal:
        extra = { "field": refusal.field } if refusal.field else {}
        raise Refused( refusal.status , refusal.message , code=refusal.code , **extra ) from None
    audit( request , KIND_ADMIN , "account moved" , {
        "from_iid": body.iid , "to_iid": body.to_iid , "from_user_id": body.user_id , "to_user_id": reply.user_id ,
        "created": reply.created , "source_deleted": reply.source_deleted , "on_name_clash": options.on_name_clash or "suffix" ,
    } )
    return reply
