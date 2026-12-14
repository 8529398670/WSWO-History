"""Moving an account to another instance (portal contract capability
account_transfer, spec AUTH-79..88): POST /api/admin/users/{user_id}/export
streams a bundle of what the account made, and POST
/api/admin/users/{user_id}/import on another instance of this app reads one
into an account there. What ProjectPortal's "Move to another instance" calls,
relaying the one to the other; deleting the source afterwards is the
caller's, through the delete route. How the bundle is made and read is in
app/models/transfer.py. Go's twin is server/routes/transfer.go.

Neither has an MCP tool: the body is a binary stream, no use to an agent.
"""
from __future__ import annotations

import sys
from typing import Annotated , Any , ClassVar

import anyio
from msgspec import Meta
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.requests import ClientDisconnect , Request
from starlette.responses import Response , StreamingResponse
from starlette.types import ASGIApp

from app.apidocs import ADMIN , QUERY , Reply , route
from app.core.logs import KIND_ADMIN
from app.core.security import Guard , actor_from
from app.models import transfer , user_data
from app.models import webhooks
from app.routes.admin import UserIDPath
from app.routes.helpers import Refused , act_on_refusals , get_config , get_store , run
from app.routes.instance_limits import instance_rules
from app.routes.logs import audit
from app.routes.logs import webhook_actor
from app.routes.user_data import UserDataNotCopied


class StreamedBody( Guard ):
    """Lifts server.body_limit_bytes from the import (HTTP-6): its body is a
    bundle read as a stream, held to transfer.max_bytes instead (AUTH-83).
    Starlette's body limit set again inside a route replaces the outer one."""

    def __init__( self , app: ASGIApp ) -> None:
        super().__init__( RequestBodyLimitMiddleware( app , max_body_size=sys.maxsize ) )

    def refuse( self , request: Request ) -> Response | None:
        return None


class ImportUser( UserIDPath ):
    # Both are checked by hand, after the account (AUTH-80's order).
    on_name_clash: Annotated[ str , QUERY , Meta( description="A record whose name the account already has: suffix (the default) imports it with \" (from <exported account's name>)\" added; merge puts its items into the account's record of that name where the part supports it, and is suffix elsewhere; skip leaves it out." ) ] = ""
    dry_run: Annotated[ str , QUERY , Meta( description="true reads the whole bundle and says what would be imported, and writes nothing; false (the default) imports it." ) ] = ""


class TransferPart( Reply ):
    api_name: ClassVar[ str ] = "TransferPart"
    name: Annotated[ str , Meta( description="The part: a kind of record, as the app registered it." ) ]
    imported: Annotated[ int , Meta( description="Records imported as new ones." ) ]
    merged: Annotated[ int , Meta( description="Records whose items went into the account's record of the same name (on_name_clash merge)." ) ]
    skipped: Annotated[ int , Meta( description="Records not imported: a name clash under skip, what the account already had of its own, or a file whose bytes the bundle does not hold." ) ]
    clashes: Annotated[ list[ str ] , Meta( description="The bundle's names the account already had, at most 50; the counts cover the rest." ) ]


class ImportUserReply( Reply ):
    dry_run: bool
    parts: Annotated[ list[ TransferPart ] , Meta( description="What each part imported, in the order the app registered them." ) ]
    not_transferred: Annotated[ list[ UserDataNotCopied ] , Meta( description="The kinds of record that did not move, and why: shared between people, or not transferable yet." ) ]


@route(
    "POST /api/admin/users/{user_id}/export" , summary="Export an account's data to move it" ,
    tag="Admin" , role=ADMIN , errors=( 404 , 409 ) , reply_type=transfer.MEDIA_TYPE ,
    reply_description="The bundle: a gzip'd tar of manifest.json, files/<file id> and parts/<part>.jsonl" ,
    description="Everything the account made in the app (its themes and shortcuts, its files, and the "
    "app's own records), as one bundle for POST /api/admin/users/{user_id}/import on another instance "
    "of this app. Read from one snapshot and streamed as it is made. Sessions, API keys, login, "
    "invite and view links, webhooks, mirrors, the password, the PIN and two-factor never leave. "
    "Nothing changes here: moving is export, import, then deleting this account. The bundle holds "
    "the account's data in the clear, so whoever relays it keeps it no longer than the import takes. "
    "409 for the owner, an owner seat or a service account; the owner rule applies." ,
    mcp_http="a transfer bundle is a binary stream" ,
)
async def export_user( request: Request , body: UserIDPath ) -> Response:
    stream = transfer.ExportStream( get_store( request ) , body.user_id , actor_from( request ).user.id )
    try:
        with act_on_refusals( "export" ):
            plan = await run( stream.first )
    except BaseException:
        stream.stop()
        raise
    counts = plan.part_counts()
    audit( request , KIND_ADMIN , "user data exported" , { "user_id": body.user_id , "parts": counts } )

    async def pieces() -> Any:
        try:
            while True:
                piece = await run( stream.next_piece )
                if piece is None:
                    break
                yield piece
        finally:
            stream.stop()
        # The event waits for the whole bundle: one cut short sends none.
        await run( request.app.state.webhooks.emit , get_store( request ) , webhooks.EVENT_USER_EXPORTED , { "user_id": body.user_id , "parts": counts } , actor=webhook_actor( request ) )

    headers = {
        "Content-Disposition": f'attachment; filename="account-{body.user_id}.transfer.tar.gz"' ,
        "Cache-Control": "private, no-store" ,
    }
    return StreamingResponse( pieces() , media_type=transfer.MEDIA_TYPE , headers=headers )


class BodyReader:
    """The request body as a file a worker thread reads: each read waits on
    the event loop for the next piece as it arrives (request.stream()), so
    the body is never held whole. A Content-Length past limit is refused at
    the first read, once the account has been checked."""

    def __init__( self , request: Request , limit: int ) -> None:
        self._pieces = request.stream().__aiter__()
        self._buffer = bytearray()
        self._ended = False
        self._limit = limit
        length = request.headers.get( "content-length" , "" )
        self._declared = int( length ) if length.isdigit() else None

    async def _next( self ) -> bytes:
        return await self._pieces.__anext__()

    def read( self , size: int = -1 ) -> bytes:
        if self._declared is not None and self._declared > self._limit:
            raise transfer.TooLargeError( self._limit )
        while ( size < 0 or len( self._buffer ) < size ) and not self._ended:
            try:
                self._buffer += anyio.from_thread.run( self._next )
            except StopAsyncIteration:
                self._ended = True
            except ClientDisconnect:
                raise transfer.BadBundleError( "the body did not arrive" ) from None
        if size < 0:
            size = len( self._buffer )
        data = bytes( self._buffer[ :size ] )
        del self._buffer[ :size ]
        return data


def _check( request: Request , body: ImportUser ) -> None:
    """AUTH-80's order: the account first, then the query, before a byte of
    the bundle is read."""
    transfer.check_account( get_store( request ) , body.user_id , actor_from( request ).user.id )
    if not user_data.valid_clash_mode( body.on_name_clash ):
        raise Refused( 400 , str( user_data.CopyClashModeError() ) , field="on_name_clash" )
    if body.dry_run not in ( "" , "true" , "false" ):
        raise Refused( 400 , "dry_run must be true or false" , field="dry_run" )


def _import( request: Request , user_id: int , source: BodyReader , options: transfer.ImportOptions ) -> transfer.ImportReport:
    storage_limit = 0
    storage_limit = instance_rules( request )[ 0 ].storage_bytes
    return transfer.import_user_data(
        get_store( request ) , user_id , actor_from( request ).user.id , source , options , get_config( request ).transfer_max_bytes , storage_limit
    )


@route(
    "POST /api/admin/users/{user_id}/import" , summary="Import an account's data from another instance" ,
    tag="Admin" , role=ADMIN , errors=( 400 , 404 , 409 , 413 ) , body_type=transfer.MEDIA_TYPE , use=[ StreamedBody ] ,
    description="The body is a bundle from POST /api/admin/users/{user_id}/export on another instance of "
    "this app, sent as it came; it is exempt from server.body_limit_bytes and capped at "
    "transfer.max_bytes, as sent and as unpacked (413 too_large). Every record arrives as a new one of "
    "user_id's, with a new id, in one step: all of it or none. Themes and shortcuts arrive only in an "
    "account with none of its own. 400 bad_bundle for a bundle that is not well formed; 409 "
    "format_unsupported, app_mismatch or unknown_part for one this app cannot read; 413 "
    "instance_quota when the files would pass the instance's storage. 409 for the owner, an owner "
    "seat or a service account; the owner rule applies. dry_run=true reads it all and writes nothing." ,
    mcp_http="a transfer bundle is a binary stream" ,
)
async def import_user( request: Request , body: ImportUser ) -> ImportUserReply:
    options = transfer.ImportOptions( on_name_clash=body.on_name_clash or user_data.CLASH_SUFFIX , dry_run=body.dry_run == "true" )
    source = BodyReader( request , get_config( request ).transfer_max_bytes )
    with act_on_refusals( "import into" ):
        await run( _check , request , body )
        report = await run( _import , request , body.user_id , source , options )
    reply = ImportUserReply(
        dry_run=report.dry_run ,
        parts=[ TransferPart( name=part.name , imported=part.copied , merged=part.merged , skipped=part.skipped , clashes=part.clashes ) for part in report.parts ] ,
        not_transferred=[ UserDataNotCopied( name=part.name , reason=part.reason ) for part in report.not_transferred ] ,
    )
    if report.dry_run:
        return reply
    counts = [ { "name": part.name , "imported": part.copied , "merged": part.merged , "skipped": part.skipped } for part in report.parts ]
    audit( request , KIND_ADMIN , "user data imported" , { "user_id": body.user_id , "from_display_name": report.from_name , "on_name_clash": options.on_name_clash , "parts": counts } )
    await run( request.app.state.webhooks.emit , get_store( request ) , webhooks.EVENT_USER_IMPORTED , { "user_id": body.user_id , "from_display_name": report.from_name , "parts": counts } , actor=webhook_actor( request ) )
    return reply
