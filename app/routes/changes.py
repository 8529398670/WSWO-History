"""The one stream a page keeps open to hear that something it shows has changed
(see app/core/changes.py)."""
from __future__ import annotations

from typing import Annotated

from msgspec import Meta
from starlette.requests import Request
from starlette.responses import Response

from app.apidocs import QUERY , SESSION_ONLY , route
from app.apidocs import Request as RequestType
from app.core import changes , sse
from app.core.security import decrypt_cookie , manager_from , scope_from , still_signed_in
from app.routes.helpers import Refused , error , get_config , run


class WatchChanges( RequestType ):
    topics: Annotated[ str , QUERY , Meta( description="The topics this page watches, comma-separated: lower-case words like jobs or files, at most 32." ) ] = ""


@route(
    "GET /api/changes" , summary="Hear when what a page shows has changed" ,
    tag="Account" , access=SESSION_ONLY , reply_type="text/event-stream" , errors=( 400 , ) ,
)
async def stream_changes( request: Request , body: WatchChanges ) -> Response:
    """What static/js/changes.js opens. Each event is "change" with a topic as
    its data, and the page reads that topic's list again the way it always
    does; "changed" means look again at everything, and comes first and after
    any nudge was dropped.

    A browser session only: EventSource cannot send an Authorization header,
    and a script holding a key can ask the route it cares about instead.

    The guard let this in once. The cookie is kept to ask again every tick,
    because the session can end while the stream stays open."""
    if request.method == "HEAD":
        return Response( headers=sse.HEADERS )
    topics = changes.parse( body.topics )
    if topics is None:
        raise Refused( 400 , "bad_topics" )
    cfg , manager = get_config( request ) , manager_from( request )
    credential = decrypt_cookie( cfg , request.cookies.get( cfg.session_cookie_name , "" ) )
    hub , client = request.app.state.changes.join( scope_from( request ) or "" , topics )
    if client is None:
        return error( 503 , "too many live streams" )

    async def allowed() -> bool:
        return await run( still_signed_in , manager , credential )

    return sse.EventStream( hub , client , allowed , opening=( sse.retry( sse.RETRY_MS ) , sse.CHANGED ) )
