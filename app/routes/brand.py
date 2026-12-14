"""The icon files, the manifest and /js/brand.js (app/core/brand.py). Each
is made on first ask and kept until a setting or static/icon.png changes.
Go's twin is server/brand/handler.go."""
from __future__ import annotations

import threading
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from app.core import brand
from app.core.static_files import etag , etag_matches

# The file an app puts in static/ to use its own logo: a square PNG, 512px or
# larger.
OWN_ICON = "icon.png"

# What routes() serves. Every page's <head> links them.
PATHS = (
    "/favicon.ico" , "/icon.svg" , "/icon-192.png" , "/icon-512.png" ,
    "/apple-touch-icon.png" , "/site.webmanifest" , "/js/brand.js" ,
)


class Icons:
    def __init__( self , static_dir: Path ) -> None:
        self.own_path = static_dir / OWN_ICON
        self._lock = threading.Lock()
        self._key: tuple[ str , ... ] | None = None
        self._files: dict[ str , tuple[ bytes , str ] ] = {}

    def current( self , name: str , accent: str , initials: str , look: str = "" ) -> dict[ str , tuple[ bytes , str ] ]:
        """Every file for the settings as they are now. Drawing takes most of
        a second, so it runs once per change, off the event loop."""
        try:
            own = self.own_path.read_bytes()
        except OSError:
            own = b""
        made = brand.from_settings( name , accent , initials , look )
        key = ( made.name , made.initials , made.accent , made.look , etag( own ) if own else "" )
        with self._lock:
            if self._key == key:
                return self._files
            self._files = brand.build( made , own or None )
            self._key = key
            return self._files

    async def endpoint( self , request: Request ) -> Response:
        """Answered like a text asset (app/core/static_files.py): the browser
        keeps a copy but asks every load, so a new color or logo shows on the
        next page view rather than when a week-long cache runs out."""
        cfg = request.app.state.settings.get()
        files = await run_in_threadpool( self.current , cfg.project_name , cfg.accent , cfg.initials , cfg.look )
        body , kind = files[ request.url.path ]
        tag = etag( body )
        headers = { "cache-control": "private, no-cache" , "etag": tag }
        if etag_matches( request.headers.get( "if-none-match" , "" ) , tag ):
            return Response( status_code=304 , headers=headers )
        return Response( body , media_type=kind , headers=headers )


def routes( static_dir: Path ) -> list[ Route ]:
    """The routes. They go before the static catch-all."""
    icons = Icons( static_dir )
    return [ Route( path , icons.endpoint , methods=[ "GET" ] ) for path in PATHS ]
