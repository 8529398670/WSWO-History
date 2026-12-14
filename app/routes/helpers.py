"""Small pieces every route module uses: the shared dependencies, the one
error shape, and the rule for calling synchronous code.

The rule: SQLite and bcrypt are synchronous, and an async handler that calls
them directly stalls every other request while it waits. A plain-function
@route handler already runs in a worker thread and calls the models directly;
an async one reaches them through `await run(...)`, which runs the call in a
worker thread.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated , Any , Literal

from msgspec import Meta

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.apidocs.route import QUERY , Reply , Request as RequestType
from app.core.config import Config
from app.core.config_live import Holder
from app.core.db import Store
from app.core.middleware import internal_error
from app.models import RestoreError , RestoreForbiddenError , RestoreGoneError , RestoreOutrankedError
from app.core.error_codes import CODE_INVALID , CODE_OWNER_PROTECTED , CODE_OWNER_REQUIRED , CODE_SERVICE_ACCOUNT , CODE_SESSION_ONLY , Coded , error_body
from app.models.users import OwnerProtectedError , OwnerRequiredError , ServiceAccountError

run = run_in_threadpool

# Every list the API hands out is paged the same way: ?limit= and ?offset= in,
# and {"<rows>": [...], "next": <offset of the next page, or null>, "total":
# <rows in all>} out.
#
# An offset rather than a cursor, on purpose. Most of these lists sort on a
# field that is encrypted at rest, so every page has to read the whole list
# anyway and a cursor would save nothing; and the natural cursor for a key or
# a session is its record id, which has no business in a URL. The cost is that
# a row deleted between two pages shifts the next one by a row. The screens
# reload from the first page after any change, so they never see that.
#
# Paging here bounds the response, not the read. See Known limits in
# references/architecture.md.
#
# A list a screen can sort also takes ?sort=<field>&dir=asc|desc, and one it can
# search takes ?q=, both on the whole list before it is cut, since the browser
# only ever holds a page of it. See Page, sorted_page and match_rows.
PAGE_DEFAULT = 200
PAGE_MAX = 1000
PAGE_LIMIT_MESSAGE = "limit must be 1-1000"
PAGE_OFFSET_MESSAGE = "offset must be 0 or more"


# A date and time, as ISO text in UTC.
DateTime = Annotated[ str , Meta( extra_json_schema={ "format": "date-time" } ) ]


def get_store( request: Request ) -> Store:
    """The one database this request may read: its own instance's, or
    control.db for the owner's own screens (spec INST-7). LoadActor binds it
    from the credential, or a public sign-in route from the credential in its
    body (security.bind). Asking for it on a request bound to none is a
    programming error: it answers 500, logged, and never falls back to any
    database."""
    from app.core.security import bound_store  # here: security imports this module's neighbours

    store = bound_store( request )
    if store is None:
        raise Refused.internal( "get_store: this request is bound to no database (a sign-in route must call security.bind first)" )
    return store


def get_settings( request: Request ) -> Holder:
    return request.app.state.settings


def get_config( request: Request ) -> Config:
    """The running configuration. config.yaml can change while the server
    runs (see app/core/config_live.py), so read it once per request and use
    that copy throughout -- never keep one from an earlier request."""
    return request.app.state.settings.get()


def two_factor_off_hint( request: Request ) -> str:
    """Finish a two_factor_needed refusal when the server has two-factor
    switched off, since the owner cannot turn it on until it is."""
    if get_config( request ).two_factor_enabled:
        return ""
    return "; two-factor sign-in is off on this server, so switch two_factor on in Settings first"


def field_of( row: Any , name: str ) -> Any:
    """A row's field: a dict's key or a Struct's attribute."""
    return row.get( name ) if isinstance( row , dict ) else getattr( row , name , None )


def match_rows( rows: list[ Any ] , query: str , *fields: str ) -> list[ Any ]:
    """The rows with query in one of fields, in any case. An empty query keeps
    them all. Here rather than in the browser, like sorting."""
    wanted = query.strip().lower()
    if not wanted:
        return rows
    return [ row for row in rows if any( isinstance( field_of( row , field ) , str ) and wanted in field_of( row , field ).lower() for field in fields ) ]


def sort_rows( rows: list[ dict[ str , Any ] ] , field: str , descending: bool ) -> list[ dict[ str , Any ] ]:
    """Order rows by one field. Rows without it go last whichever way the list
    runs, because "never used" is not the oldest date. Rows that tie stay in
    the list's own order, so a page holds still. Dates are ISO text in UTC,
    which sorts as they read."""

    def value( row: Any ) -> Any:
        found = field_of( row , field )
        return found.lower() if isinstance( found , str ) else found

    present = [ row for row in rows if field_of( row , field ) not in ( None , "" ) ]
    absent = [ row for row in rows if field_of( row , field ) in ( None , "" ) ]
    return sorted( present , key=value , reverse=descending ) + absent


# Page's two fields, for a request that cannot take Page as its base because
# it already has one (a path type): limit: Limit = PAGE_DEFAULT, offset:
# Offset = 0, written where Go embeds Page.
Limit = Annotated[ int , QUERY , Meta( ge=1 , le=PAGE_MAX , description="Rows to return. Default 200." , extra={ "error": PAGE_LIMIT_MESSAGE } ) ]
Offset = Annotated[ int , QUERY , Meta( ge=0 , description="Rows to skip: the next value of the previous page." , extra={ "error": PAGE_OFFSET_MESSAGE } ) ]


class Page( RequestType ):
    """The query every paged list takes, and an MCP list tool's arguments."""

    limit: Limit = PAGE_DEFAULT
    offset: Offset = 0


# The ?dir= of a list a screen can sort, declared last on its request, after
# the list's own sort field: dir: Dir = "".
Dir = Annotated[ Literal[ "asc" , "desc" ] , QUERY , Meta( description="Default asc." , extra={ "error": "dir must be asc or desc" } ) ]


class Paged( Reply ):
    """What every paged reply carries beside its rows."""

    next: Annotated[ int | None , Meta( description="Offset of the next page, or null on the last one." ) ]
    total: int


def cut_page( rows: list[ Any ] , page: Page ) -> dict[ str , Any ]:
    """One page of rows, which must already be in their final order: the
    rows, next and total, for a reply's constructor."""
    total = len( rows )
    start = min( page.offset , total )
    end = min( start + page.limit , total )
    return { "rows": rows[ start:end ] , "next": end if end < total else None , "total": total }


def sorted_page( rows: list[ Any ] , field: str , direction: str , page: Page ) -> dict[ str , Any ]:
    """cut_page for a list a screen can sort: field is a row field by name,
    already checked against the route's sort Literal."""
    if field:
        rows = sort_rows( rows , field , direction == "desc" )
    return cut_page( rows , page )


# One error shape for the whole API, so the frontend has one thing to handle
# and no handler accidentally leaks internal detail.


# The Retry-After on a 503 refusal, as the credential check gives one for an
# instance being restored.
UNAVAILABLE_RETRY_SECONDS = "30"


class Refused( Exception ):
    """A rule saying no, kept apart from how it is delivered: a route sends it
    as a status and an error body (response), an MCP tool as a tool error with
    the same words. A helper both doors call raises it, so the rule is written
    once. extra is more for the caller, such as the current value a 409 was
    about. code is the machine-readable reason (app/core/error_codes.py):
    left empty it is the one the status says, so it is set only where the
    status cannot tell (the owner ladder, key minting, a service account).
    Refused.internal is a failure on our side: a 500 whose cause goes to the
    log, never to the caller."""

    def __init__( self , status: int , message: str , code: str = "" , **extra: Any ) -> None:
        super().__init__( message )
        self.status , self.message , self.code , self.extra = status , message , code , extra
        self.cause: object = message

    @classmethod
    def internal( cls , cause: object ) -> Refused:
        refused = cls( 500 , "internal error" )
        refused.cause = cause
        return refused

    def response( self , request: Request | None = None ) -> JSONResponse:
        # A failure on our side is a 500 whose cause goes to the log. A 5xx
        # stated on purpose, with a code (503 instance_offline), is an answer,
        # and goes out as it is.
        if self.status >= 500 and not self.code and request is not None:
            return server_error( request , self.cause )
        headers = { "Retry-After": UNAVAILABLE_RETRY_SECONDS } if self.status == 503 else None
        return JSONResponse( error_body( self.status , self.message , self.code , **self.extra ) , status_code=self.status , headers=headers )


@contextmanager
def act_on_refusals( what: str ) -> Iterator[ None ]:
    """Turns users.may_act_on_tx's refusals into the 403 every account route
    gives, with the same wording. what is the action, worded to follow
    "cannot": "reissue a login link for"."""
    try:
        yield
    except OwnerProtectedError:
        raise Refused( 403 , f"nobody can {what} the owner account" , code=CODE_OWNER_PROTECTED ) from None
    except OwnerRequiredError:
        raise Refused( 403 , f"only the owner can {what} an admin account" , code=CODE_OWNER_REQUIRED ) from None
    except ServiceAccountError:
        raise service_account_refusal() from None
    except Coded as stated:
        # A rule the model states with its own answer, such as the owner's
        # seat having no login link of its own (spec INST-21).
        raise Refused( stated.status , stated.message , code=stated.code ) from None


def refuse_key_born( request: Request ) -> None:
    """Refuse, as session_only, a request from a browser session a key's login
    link opened (Actor.key_born) when it asks for a way in that would not
    answer to that key: a password, a PIN, two-factor, or a new secret for
    another key. Revoking the key ends the session and everything else it made
    (Actor.lineage_key); these would outlive it."""
    from app.core.security import actor_from  # here: security imports this module's neighbours
    actor = actor_from( request )
    if actor is not None and actor.key_born:
        raise Refused( 403 , "this needs a session you signed in to yourself, not one an API key's login link opened" , code=CODE_SESSION_ONLY )


def service_account_refusal() -> Refused:
    """The answer to a way in for a service account (users.KIND_SERVICE): it
    has API keys only, and is never signed into."""
    return Refused( 403 , str( ServiceAccountError() ) , code=CODE_SERVICE_ACCOUNT )


def error( status: int , message: str , code: str = "" ) -> JSONResponse:
    return JSONResponse( error_body( status , message , code ) , status_code=status )


def bad_request( message: str , field: str = "" ) -> JSONResponse:
    """A 400; field names the one field it is about, when it is one."""
    if field:
        return JSONResponse( error_body( 400 , message , CODE_INVALID , field=field ) , status_code=400 )
    return error( 400 , message )


def forbidden( message: str ) -> JSONResponse:
    return error( 403 , message )


def not_found( message: str ) -> JSONResponse:
    return error( 404 , message )


def restore_refusal( refusal: RestoreError ) -> Refused:
    """The refusal for each way a restore can be refused."""
    if isinstance( refusal , RestoreGoneError ):
        return Refused( 404 , str( refusal ) )
    if isinstance( refusal , ( RestoreForbiddenError , RestoreOutrankedError ) ):
        return Refused( 403 , str( refusal ) )
    return Refused( 409 , str( refusal ) )


def server_error( request: Request , cause: object ) -> JSONResponse:
    """A 500 a handler decided on. cause says why: it is what the log line
    shows, and the client never sees it."""
    return internal_error( request , cause )
