"""The only place that decides who a request belongs to and whether it is
allowed to change anything. Route handlers read the answer; they never
re-derive it. One implementation means one place to get right, and one place
to look when auditing.

There are two ways to prove who you are, and they meet here rather than
anywhere downstream: a session cookie (a browser) or an API key in an
Authorization header (a script, a cron job, another service). Everything past
this module sees one Actor and one effective role, so a route does not know or
care which door the request came through.
"""
from __future__ import annotations

import base64
import re
import threading
import time
from dataclasses import dataclass
from typing import Any , Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse , Response
from starlette.types import ASGIApp , Message , Receive , Scope , Send

from app.core import encryption , instances
from app.core.config import Config
from app.core.config_live import Holder
from app.core.db import Store
from app.core.error_codes import CODE_INSTANCE_OFFLINE , CODE_RATE_LIMITED , CODE_KEY_MINTING_OFF , CODE_NOT_ADMIN , CODE_NOT_AUTHENTICATED , CODE_NOT_FOUND , CODE_SESSION_ONLY , CODE_VIEW_ONLY , error_body
from app.models import utc_now
from app.models.api_keys import APIKey , load_api_key , narrow_role
from app.models.sessions import DUMMY_SHA256 , Session , destroy_session , load_session , touch_session
from app.models.users import ROLE_ADMIN , ROLE_VIEWER , User , get_owner_id , is_admin_role

# Auth method names, as reported by /api/me. Worth exposing so a client can
# tell a browser session from a key without guessing.
METHOD_SESSION = "session"
METHOD_API_KEY = "api_key"


@dataclass
class Actor:
    """Who a request belongs to, plus how they proved it.

    role is the *effective* role, not the account's: a user-scoped API key
    held by an admin authenticates as a user. Every permission check reads
    this field, so the narrowing cannot be forgotten at a call site."""

    user: User
    role: str
    session: Session | None = None
    api_key: APIKey | None = None
    # This request moved the session's end, so the response carries the cookie
    # again. See LoadActor.
    session_extended: bool = False

    @property
    def is_admin( self ) -> bool:
        """admin, or instance_admin: anyone with admin powers. A key never
        carries instance_admin, but a session of such an account does."""
        return is_admin_role( self.role )

    @property
    def is_viewer( self ) -> bool:
        """Looks and changes nothing: see ViewOnly."""
        return self.role == ROLE_VIEWER

    @property
    def viewing( self ) -> bool:
        """A session a view link made: the account seen read-only by someone
        holding the link (models.view_links)."""
        return self.session is not None and bool( self.session.view_link_id )

    @property
    def via_api_key( self ) -> bool:
        """Distinguishes the two doors. It decides the CSRF question below, and
        it is what an endpoint reads if it genuinely must be browser-only."""
        return self.api_key is not None

    @property
    def key_id( self ) -> str:
        """The id of the API key this request came with, or "" for a browser
        session. A login link or invite link a key makes records it, so
        revoking the key voids them (see login_tokens.void_links_minted_by_key)."""
        return self.api_key.id if self.api_key is not None else ""

    @property
    def lineage_key( self ) -> str:
        """The key whatever this request makes is answerable to: the calling
        key, or for a browser session that a key's login link opened, that key
        (Session.minted_by_key). Every key, login link and invite link a
        request makes records it, so revoking the key -- or its expiry, for a
        key -- ends what it made through a session too. key_id stays the
        calling key alone, for what only a key does to itself (rotating)."""
        if self.key_id:
            return self.key_id
        return self.session.minted_by_key if self.session is not None else ""

    @property
    def key_born( self ) -> bool:
        """True for a browser session a key's login link opened. It may do
        what any session does, except what would hand out a way in that
        nothing ties to the key: a password, a PIN, two-factor, or a fresh
        secret for another key. Those need a session the person signed in to
        themselves."""
        return not self.key_id and self.session is not None and bool( self.session.minted_by_key )

    @property
    def method( self ) -> str:
        return METHOD_API_KEY if self.via_api_key else METHOD_SESSION


# ---------------------------------------------------------------------------
# the session cookie
# ---------------------------------------------------------------------------


def set_session_cookie( response: Response , cfg: Config , credential: str ) -> None:
    """Store the session credential encrypted with the server key: the whole
    three-part credential, so the scope travels inside the sealed value,
    never beside it (spec INST-13). The server
    already checks the credential against the database, so the encryption is
    not what makes the session unforgeable -- it means the cookie is opaque to
    anyone reading it out of a browser profile or a proxy log, and that a
    tampered cookie fails to decrypt instead of reaching the lookup."""
    _write_session_cookie( response , cfg , encryption.xchacha_encrypt_string( encryption.subkey( cfg.secret_key , encryption.PURPOSE_COOKIE ) , credential ) , cfg.session_ttl_seconds )


def _write_session_cookie( response: Response , cfg: Config , sealed: str , max_age: int ) -> None:
    """The one place the cookie's attributes are spelled, so the copy sent when
    a session extends cannot drift from the one sent at sign-in."""
    response.set_cookie(
        cfg.session_cookie_name ,
        sealed ,
        max_age=max_age ,
        path="/" ,
        secure=cfg.secure_cookies ,
        httponly=True ,
        samesite="strict" ,
    )


def clear_session_cookie( response: Response , cfg: Config ) -> None:
    response.delete_cookie( cfg.session_cookie_name , path="/" , secure=cfg.secure_cookies , httponly=True , samesite="strict" )
    if cfg.secure_cookies:
        # A cookie from before the __Host- prefix goes too.
        response.delete_cookie( cfg.cookie_name , path="/" , secure=True , httponly=True , samesite="strict" )


def decrypt_cookie( cfg: Config , raw: str ) -> str:
    """Turn the stored cookie back into a session credential. Exposed because
    logging out has to destroy the server-side record, not just drop the
    cookie -- otherwise a copy of the cookie taken earlier still works.
    Raises encryption.CipherTextError for anything that is not ours."""
    return encryption.xchacha_decrypt_string( encryption.subkey( cfg.secret_key , encryption.PURPOSE_COOKIE ) , raw )


# ---------------------------------------------------------------------------
# scopes: which database a request is bound to (spec 14-instances.md)
#
# A request belongs to at most one scope: an instance id, or "c" for control.
# Only its credential chooses it (INST-6) -- never the path, a query
# parameter, a header or the body -- and the request's handlers read that one
# database and no other (get_store in app/routes/helpers.py). LoadActor binds
# it from the cookie or the key; a public route handed a credential in its
# body (a login link, an invite link, a two-factor challenge) binds it with
# bind() before it reads anything. Whatever was borrowed is given back when
# the request ends.
# ---------------------------------------------------------------------------


class Binding:
    """What a request is bound to: its scope and database, and the release
    functions of the instance databases it borrowed. One per request, made by
    LoadActor and kept on request.state.binding."""

    __slots__ = ( "scope" , "store" , "releases" , "offline" )

    def __init__( self ) -> None:
        self.scope = ""
        self.store: Store | None = None
        self.releases: list[ Callable[ [] , None ] ] = []
        # The credential named an instance being restored (spec INST-38).
        self.offline = False

    def bind( self , scope: str , store: Store , release: Callable[ [] , None ] ) -> None:
        self.scope , self.store = scope , store
        self.releases.append( release )

    def release( self ) -> None:
        """Give back every database the request borrowed."""
        releases , self.releases = self.releases , []
        for give_back in releases:
            give_back()


def _nothing() -> None:
    pass


def scope_of( credential: object ) -> str | None:
    """The scope a credential names: "c" for control, an instance id, or ""
    for a two-part credential from before instances. None for anything else,
    which resolves nowhere."""
    if not isinstance( credential , str ):
        return None
    parts = credential.split( "." )
    if len( parts ) == 2:
        return ""
    if len( parts ) == 3 and ( parts[ 0 ] == instances.CONTROL_SCOPE or instances.valid_iid( parts[ 0 ] ) ):
        return parts[ 0 ]
    return None


def open_scope( manager: instances.Manager , scope: str ) -> tuple[ Store , Callable[ [] , None ] ]:
    """Borrow the database of a scope: control.db, an active instance, or, for
    a two-part credential (scope ""), the one instance those still resolve in.
    An unknown scope, an archived instance, and legacy credentials turned off
    all raise instances.Unknown, which every caller answers exactly like a
    wrong secret (spec INST-15); one being restored raises instances.Offline.
    Synchronous: call it from a worker thread."""
    if scope == instances.CONTROL_SCOPE:
        return manager.control , _nothing
    if scope == "":
        iid , on = manager.legacy()
        if not on:
            raise instances.Unknown()
        return manager.acquire( iid )
    return manager.acquire( scope )


def _legacy_scope( manager: instances.Manager ) -> str:
    return manager.legacy()[ 0 ]


def note_legacy( manager: instances.Manager , kind: str , credential: str ) -> None:
    """Count a credential that just resolved, if it is a two-part one from
    before instances, for the Instances screen (spec INST-16). kind is
    "session", "key" or "link". Call it only once the credential was
    accepted."""
    parts = credential.strip().strip( "/" ).split( "." )
    if len( parts ) != 2 or parts[ 0 ] == "":
        return
    manager.note_legacy_use( kind , parts[ 0 ] )


def binding_from( request: Request ) -> Binding | None:
    return getattr( request.state , "binding" , None )


def bound_store( request: Request ) -> Store | None:
    """The database this request is bound to, or None when it is bound to
    nothing, for code that works either way (the activity log, /api/me).
    Handlers use get_store (app/routes/helpers.py), which never falls back."""
    bound = binding_from( request )
    return None if bound is None else bound.store


def scope_from( request: Request ) -> str | None:
    """The request's scope: "c", an instance id, or None when it is bound to
    nothing. A request with a two-part credential reports the instance those
    resolve in."""
    bound = binding_from( request )
    if bound is None or bound.store is None:
        return None
    return bound.scope


def in_control( request: Request ) -> bool:
    """True for a request bound to control.db."""
    return scope_from( request ) == instances.CONTROL_SCOPE


def manager_from( request: Request ) -> instances.Manager:
    """control.db and every instance: request.app.state.instances."""
    return request.app.state.instances


def instance_of( request: Request ) -> instances.Instance | None:
    """The registry row of the request's instance; None in control or
    unbound."""
    scope = scope_from( request )
    if not scope or scope == instances.CONTROL_SCOPE:
        return None
    return manager_from( request ).get( scope )


def bind( request: Request , credential: object ) -> Store:
    """Tie the request to the database a credential names, for a public route
    that is handed a credential in its body -- a login link, an invite link, a
    two-factor challenge -- before it reads anything (spec INST-7). Raises
    instances.Unknown or instances.Offline for a scope that does not resolve;
    the route answers as it would for a bad credential, after the same hash
    work (login_tokens.dummy_compare for a login link). Synchronous: call it
    from a worker thread (a plain-function @route handler runs in one)."""
    scope = scope_of( credential.strip().strip( "/" ) if isinstance( credential , str ) else credential )
    if scope is None:
        raise instances.Unknown()
    return bind_scope( request , scope )


def bind_scope( request: Request , scope: str ) -> Store:
    """bind for a scope already known, such as the instance hint a sign-in
    page set (INST-18).

    A sign-in route may be reached by a browser already signed in somewhere
    else: the request is then bound to that session's scope. Binding to
    another scope moves the request there and forgets the actor, so nothing
    after it reads one database with the other's account. The session it
    leaves is ended by destroy_cookie_session, in its own database."""
    manager = manager_from( request )
    if scope == "":
        scope = _legacy_scope( manager )
    bound = binding_from( request )
    if bound is None:
        bound = request.state.binding = Binding()
    if bound.store is not None and bound.scope == scope and scope != "":
        return bound.store
    if scope == "":
        raise instances.Unknown()
    store , release = open_scope( manager , scope )
    if bound.store is not None and bound.scope != scope:
        request.state.actor = None
    bound.bind( scope , store , release )
    return store


# The cookie /i/{scope} sets: which scope the password form on the sign-in
# page is for (spec INST-18). Not a secret.
HINT_COOKIE = "instance_hint"
HINT_MAX_AGE_SECONDS = 30 * 24 * 60 * 60


def set_hint( response: Response , cfg: Config , scope: str ) -> None:
    """Remember scope for the sign-in page, or forget it when scope is not
    shaped like one."""
    if scope != instances.CONTROL_SCOPE and not instances.valid_iid( scope ):
        response.delete_cookie( HINT_COOKIE , path="/" , secure=cfg.secure_cookies , httponly=True , samesite="strict" )
        return
    response.set_cookie( HINT_COOKIE , scope , max_age=HINT_MAX_AGE_SECONDS , path="/" , secure=cfg.secure_cookies , httponly=True , samesite="strict" )


def hint_scope( request: Request ) -> str:
    """The scope the password form is for: the instance_hint cookie, or with
    none, the only instance when there is exactly one (INST-19). "" means
    none: it answers like an unknown scope."""
    scope = request.cookies.get( HINT_COOKIE , "" )
    if scope == instances.CONTROL_SCOPE or instances.valid_iid( scope ):
        return scope
    return manager_from( request ).only() or ""


def fake_salt( cfg: Config , scope: str ) -> str:
    """The stand-in salt for a scope that does not resolve, so the sign-in
    page cannot tell a real instance from a made-up one (INST-19). Stable per
    scope, and shaped like passwords.install_salt's."""
    mac = encryption.hmac_sha256_hex( encryption.subkey( cfg.secret_key , "fake-salt" ) , scope )
    return base64.urlsafe_b64encode( bytes.fromhex( mac )[ :16 ] ).rstrip( b"=" ).decode( "ascii" )


def account_key( request: Request , user_id: int ) -> tuple[ str , int ]:
    """Names an account for a guess limiter (models.attempts): account ids
    repeat across instances, so the scope goes with them (INST-10)."""
    return ( scope_from( request ) or "" , user_id )


def name_key( request: Request , name: str ) -> str:
    """account_key for a username."""
    return f"{scope_from(request) or ''}|{name}"


# ---------------------------------------------------------------------------
# resolving the caller
# ---------------------------------------------------------------------------


def _resolve_session( manager: instances.Manager , cfg: Config , cookies: dict[ str , str ] , bound: Binding ) -> Actor | None:
    raw = cookies.get( cfg.session_cookie_name , "" )
    if raw == "":
        return None
    try:
        credential = decrypt_cookie( cfg , raw )
    except ( encryption.CipherTextError , encryption.BadKeyError ):
        return None
    scope = scope_of( credential )
    if scope is None:
        return None
    try:
        store , release = open_scope( manager , scope )
    except instances.Offline:
        bound.offline = True
        return None
    except instances.Unknown:
        _dummy_sha256( credential )
        return None
    loaded = load_session( store , credential )
    if loaded is None:
        release()
        return None
    if scope == "":
        note_legacy( manager , "session" , credential )
    bound.bind( scope or _legacy_scope( manager ) , store , release )
    session , user = loaded
    extended = touch_session( store , session , cfg.session_ttl_seconds , cfg.session_max_age_seconds )
    # A view link's session is the account seen read-only (models.view_links).
    return Actor( user=user , role=ROLE_VIEWER if session.view_link_id else user.role , session=session , session_extended=extended )


def _dummy_sha256( credential: str ) -> None:
    """The hash work a lookup that found a record does, for one refused
    before it (spec INST-15)."""
    encryption.constant_time_equal( DUMMY_SHA256 , encryption.sha256_hex( credential.rpartition( "." )[ 2 ] ) )


def load_cookie_session( manager: instances.Manager , cfg: Config , raw: str ) -> tuple[ Store , Session , User , str , Callable[ [] , None ] ] | None:
    """The session a stored cookie value names, with the database it lives
    in, for code that is not a request through LoadActor: signing in on a
    browser that already holds a session (AUTH-10). Returns (store, session,
    user, credential, release), and release must be called; None for no live
    session. Synchronous."""
    try:
        credential = decrypt_cookie( cfg , raw )
    except ( encryption.CipherTextError , encryption.BadKeyError ):
        return None
    scope = scope_of( credential )
    if scope is None:
        return None
    try:
        store , release = open_scope( manager , scope )
    except instances.InstanceError:
        return None
    loaded = load_session( store , credential )
    if loaded is None:
        release()
        return None
    return store , loaded[ 0 ] , loaded[ 1 ] , credential , release


def destroy_cookie_session( manager: instances.Manager , cfg: Config , raw: str ) -> None:
    """Delete the session a stored cookie value names, in the database it
    lives in, whatever the request is bound to now. Synchronous."""
    try:
        credential = decrypt_cookie( cfg , raw )
    except ( encryption.CipherTextError , encryption.BadKeyError ):
        return
    scope = scope_of( credential )
    if scope is None:
        return
    try:
        store , release = open_scope( manager , scope )
    except instances.InstanceError:
        return
    try:
        destroy_session( store , credential )
    finally:
        release()


def _resolve_api_key( manager: instances.Manager , cfg: Config , authorization: str , bound: Binding ) -> Actor | None:
    """Reads "Authorization: Bearer <scope>.<id>.<secret>".

    One header and one scheme, deliberately: a second accepted spelling (an
    X-API-Key, a query parameter) is a second code path to audit, and a
    credential in a query string ends up in access logs and browser history.

    cfg.api_keys_enabled is checked here rather than only on the routes that
    mint keys, so turning the feature off actually closes the door: the header
    stops being believed at all, and existing keys stop authenticating."""
    if not cfg.api_keys_enabled:
        return None
    # The scheme and the key, split on any whitespace, and nothing else.
    parts = authorization.split()
    if len( parts ) != 2 or parts[ 0 ].lower() != "bearer":
        return None
    credential = parts[ 1 ]
    scope = scope_of( credential )
    if scope is None:
        return None
    try:
        store , release = open_scope( manager , scope )
    except instances.Offline:
        bound.offline = True
        return None
    except instances.Unknown:
        _dummy_sha256( credential )
        return None
    loaded = load_api_key( store , credential )
    if loaded is None:
        release()
        return None
    # A service account is ProjectPortal's. While auth.portal is off its keys
    # are not believed; they stay, so switching it back on lets the portal in
    # again with the same key.
    if loaded[ 1 ].is_service and not cfg.portal_enabled:
        release()
        return None
    scope = scope or _legacy_scope( manager )
    # An instance the owner switched keys off for believes none (INST-32).
    instance = manager.get( scope )
    if instance is not None and instance.auth_overrides.api_keys_off:
        release()
        return None
    bound.bind( scope , store , release )
    note_legacy( manager , "key" , credential )
    key , user = loaded
    # The ceiling, applied per request. See narrow_role: the stored role is
    # what was asked for, this is what is granted.
    return Actor( user=user , role=narrow_role( user.role , key.role ) , api_key=key )


def _has_bearer( authorization: str ) -> bool:
    """True when the request carries any Authorization header. Any at all is
    an attempt at a key, and one that does not hold a good key is nobody
    (_resolve_api_key): it never falls back to the cookie. Splitting only on a
    space let "Bearer<TAB>key" fall back and run as the signed-in account
    (S16)."""
    return authorization.strip() != ""


def resolve_actor( manager: instances.Manager , cfg: Config , cookies: dict[ str , str ] , authorization: str , bound: Binding ) -> Actor | None:
    """An Authorization: Bearer header decides it: the request is that key or
    no one, and the cookie is not read. Otherwise the cookie. A script using
    a narrow key must not quietly run as the full account whose cookie
    happens to be in the jar, and a bad key is no one, not the cookie.

    The credential names its scope (INST-14), and the database it is looked
    up in is that scope's alone; a found one is bound to the request (bound).

    The CSRF rule below stays sound: a header is never ambient -- a page on
    another site cannot add one without a CORS preflight this server does not
    answer -- and a request that skips the token check by carrying a key
    needed that key to begin with."""
    if _has_bearer( authorization ):
        return _resolve_api_key( manager , cfg , authorization , bound )
    return _resolve_session( manager , cfg , cookies , bound )


def api_path( path: str ) -> bool:
    """A path the API answers, rather than the page."""
    return path == "/api" or path.startswith( "/api/" ) or path == "/mcp" or path.startswith( "/mcp/" )


# The API paths a control credential reaches: the caller's own account,
# sessions, keys and two-factor; the owner's screens; and what any page needs
# (spec INST-8). Every other /api path, and /mcp, answers 404 to control. Deny
# by default: an app route is unreachable from control until it is added here.
CONTROL_PREFIXES = (
    "/api/account/" ,
    "/api/bulk/account/" ,
    "/api/keys" ,
    "/api/owner/" ,
    "/api/login" ,
    "/api/join/" ,
)

CONTROL_PATHS = frozenset( {
    "/api/me" ,
    "/api/logout" ,
    "/api/language" ,
    "/api/health" ,
    "/api/ready" ,
    "/api/api.json" ,
    "/api/api.md" ,
    "/api/mcp.json" ,
    "/api/mcp.md" ,
    "/api/logs/events" ,
    # Live reload of the frontend's own files (app/core/live_reload.py): no data.
    "/api/live" ,
} )


def control_allowed( method: str , path: str ) -> bool:
    """Whether a control credential may call method path. Pages and static
    files are always fine: they hold no data."""
    if not path.startswith( "/api/" ) and path not in ( "/api" , "/mcp" , "/metrics" ):
        return True
    if path in CONTROL_PATHS:
        return True
    return any( path.startswith( prefix ) for prefix in CONTROL_PREFIXES )


class _Budgets:
    """Each instance's requests this minute, for its requests_per_minute
    (spec INST-32)."""

    def __init__( self ) -> None:
        self._lock = threading.Lock()
        self._counts: dict[ str , tuple[ float , int ] ] = {}

    def over( self , iid: str , limit: int ) -> int:
        """Count one request; the seconds to wait when it is over, or 0."""
        if limit <= 0:
            return 0
        now = time.monotonic()
        with self._lock:
            start , count = self._counts.get( iid , ( now , 0 ) )
            if now - start >= 60:
                start , count = now , 0
            count += 1
            self._counts[ iid ] = ( start , count )
        if count > limit:
            return int( 60 - ( now - start ) ) + 1
        return 0


class LoadActor:
    """Runs on every request. It resolves the caller once and stashes the
    result on request.state, so a handler and a guard asking "who is this" do
    not cost two database reads. It also binds the request to the one
    database its credential names (request.state.binding), and gives back
    whatever the request borrowed when it ends, in a finally.

    It never rejects anything for being anonymous -- that is the guards' job
    -- because plenty of routes are fine for anonymous visitors. What it does
    refuse is what only the scope decides: an instance being restored (503
    instance_offline, INST-38), an instance past its requests_per_minute (429,
    INST-32), and a control credential outside control_allowed (404, INST-8).

    The lookup touches SQLite, so it runs in a worker thread rather than on
    the event loop.

    It reads the running configuration per request: whether API keys are
    believed at all (auth.api_keys) can change while the server runs."""

    def __init__( self , app: ASGIApp , manager: instances.Manager , settings: Holder ) -> None:
        self.app = app
        self.manager = manager
        self.settings = settings
        self.budgets = _Budgets()

    async def __call__( self , scope: Scope , receive: Receive , send: Send ) -> None:
        if scope[ "type" ] != "http":
            await self.app( scope , receive , send )
            return
        request = Request( scope )
        bound = Binding()
        request.state.binding = bound
        try:
            cfg = self.settings.get()
            actor = await run_in_threadpool(
                resolve_actor , self.manager , cfg , dict( request.cookies ) , request.headers.get( "authorization" , "" ) , bound
            )
            request.state.actor = actor
            refusal = self._refusal( request , actor , bound , cfg )
            if refusal is not None:
                await refusal( scope , receive , send )
                return
            if actor is not None and actor.session_extended:
                send = self._sending_cookie( send , request.cookies[ cfg.session_cookie_name ] , actor.session )
            await self.app( scope , receive , send )
        finally:
            bound.release()

    def _refusal( self , request: Request , actor: Actor | None , bound: Binding , cfg: Config ) -> Response | None:
        path = request.url.path
        # A credential for an instance being restored is answered 503 without
        # its secret being checked: only someone who already holds the
        # instance id learns that a restore is running (spec INST-38). The
        # page itself still loads, so it can say so.
        if bound.offline and actor is None and api_path( path ):
            response = _refuse( 503 , "this instance is being restored" , CODE_INSTANCE_OFFLINE )
            response.headers[ "Retry-After" ] = "30"
            return response
        # An instance past its requests_per_minute waits, so one busy
        # instance cannot starve the others (spec INST-32).
        instance = instance_of( request )
        if instance is not None:
            wait = self.budgets.over( instance.iid , instance.effective( cfg.instances ).requests_per_minute )
            if wait > 0:
                response = _refuse( 429 , "too many requests" , CODE_RATE_LIMITED )
                response.headers[ "Retry-After" ] = str( wait )
                return response
        # Control reaches only the owner's own screens (spec INST-8).
        if in_control( request ) and not control_allowed( request.method , path ):
            return _refuse( 404 , "not_found" , CODE_NOT_FOUND )
        return None

    def _sending_cookie( self , send: Send , sealed: str , session: Session ) -> Send:
        """The browser drops the cookie at its own expiry, so extending only
        the record would still sign this person out when that arrived. Unless
        the route set the cookie itself: logging out or switching account on
        the request that extended has to win, and two headers for one cookie
        would leave the answer to their order."""
        cfg = self.settings.get()
        carrier = Response()
        _write_session_cookie( carrier , cfg , sealed , int( ( session.expires_at - utc_now() ).total_seconds() ) )
        header = next( item for item in carrier.raw_headers if item[ 0 ] == b"set-cookie" )
        name = cfg.session_cookie_name.encode( "latin-1" ) + b"="

        async def send_with_cookie( message: Message ) -> None:
            if message[ "type" ] == "http.response.start":
                headers = list( message.get( "headers" , [] ) )
                if not any( key.lower() == b"set-cookie" and value.startswith( name ) for key , value in headers ):
                    headers.append( header )
                message[ "headers" ] = headers
            await send( message )

        return send_with_cookie


def actor_from( request: Request ) -> Actor | None:
    return getattr( request.state , "actor" , None )


# ---------------------------------------------------------------------------
# guards
#
# RequireLogin, RequireAdmin, RequireSession and RequireAPIKey are middleware
# attached to routes where they are registered (app/routes/__init__.py), rather than
# helpers called at the top of each handler, so a new protected route is
# protected by where it is registered -- forgetting the check is not something
# you can do silently.
# ---------------------------------------------------------------------------


def _refuse( status: int , message: str , code: str = "" ) -> JSONResponse:
    return JSONResponse( error_body( status , message , code ) , status_code=status )


class Guard:
    """Base for the guards: subclasses return a refusal, or None to let the
    request through."""

    # The error statuses it can answer with, for the API docs.
    statuses: tuple[ int , ... ] = ()

    def __init__( self , app: ASGIApp ) -> None:
        self.app = app

    def refuse( self , request: Request ) -> Response | None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def __call__( self , scope: Scope , receive: Receive , send: Send ) -> None:
        refusal = self.refuse( Request( scope ) )
        if refusal is not None:
            await refusal( scope , receive , send )
            return
        await self.app( scope , receive , send )


class RequireLogin( Guard ):
    statuses = ( 401 , )

    def refuse( self , request: Request ) -> Response | None:
        if actor_from( request ) is None:
            return _refuse( 401 , "not authenticated" , CODE_NOT_AUTHENTICATED )
        return None


class RequireAdmin( Guard ):
    statuses = ( 401 , 403 )

    def refuse( self , request: Request ) -> Response | None:
        actor = actor_from( request )
        if actor is None:
            return _refuse( 401 , "not authenticated" , CODE_NOT_AUTHENTICATED )
        if not actor.is_admin:
            return _refuse( 403 , "forbidden" , CODE_NOT_ADMIN )
        return None


class RequireSession( Guard ):
    """Refuses a request that authenticated with an API key, even a correctly
    scoped one. It guards what a key must not reach (see
    app/routes/__init__.py): minting, renaming and revoking API keys, your own
    password, PIN and two-factor, other people's files, and the owner's
    screens.

    Accounts and ways in are not on that list. An admin key may create and
    delete accounts, change roles and hand out login links and invite links.
    A key makes its own account a login link only once that account switched
    it on from a session (APIKey.may_sign_in), and then one that works once,
    for at most 15 minutes. What keeps revoking a leaked key meaningful is
    that every link records the key that made it, and revoking or deleting
    the key voids those still usable and ends every session one of its login
    links signed in (login_tokens.void_links_minted_by_key). Disabling or
    demoting the key's account does the same for all its keys. What it does
    not undo is anything such a session did meanwhile, or the accounts made
    through an invite link it handed out: those show in the activity log and
    the user list.

    Keys themselves stay browser-only, with one exception kept on a short
    leash. A key that could mint a key freely would leave a successor behind
    with nothing to tie it to the one revoked. So only the owner may let a
    key mint, from a browser session, and only one of the owner's own admin
    keys that was not minted itself (APIKey.may_mint_keys, RequireKeyMinting
    below). Every key it mints records it (minted_by_key), can never mint or
    make sign-in links in turn, and is revoked with it: revoking or deleting
    a key revokes every key below it, down the whole chain
    (api_keys.revoke_minted_tx), and voids what each of them made. Revoking
    the minting key is still the one switch that ends it all."""

    statuses = ( 401 , 403 )

    def refuse( self , request: Request ) -> Response | None:
        actor = actor_from( request )
        if actor is None:
            return _refuse( 401 , "not authenticated" , CODE_NOT_AUTHENTICATED )
        if actor.via_api_key:
            return _refuse( 403 , "this endpoint requires a signed-in session, not an API key" , CODE_SESSION_ONLY )
        return None


class RequireKeyMinting( Guard ):
    """In front of the key-minting routes (/api/admin/users/{id}/keys and
    revoking a key through /api/admin/keys/{id}/revoke), after RequireAdmin:
    an admin session passes, and an API key only when the owner let it mint
    keys (APIKey.may_mint_keys). Any other key gets 403 key_minting_off."""

    statuses = ( 401 , 403 )

    def refuse( self , request: Request ) -> Response | None:
        actor = actor_from( request )
        if actor is None:
            return _refuse( 401 , "not authenticated" , CODE_NOT_AUTHENTICATED )
        if actor.api_key is not None and not actor.api_key.may_mint_keys:
            return _refuse( 403 , "key_minting_off" , CODE_KEY_MINTING_OFF )
        return None


class RequireAPIKey( Guard ):
    """RequireSession's mirror: refuses a browser session and lets only a key
    through. It guards /mcp, which is for agents and scripts. Taking only a
    header credential there means no ambient cookie can ride along on a
    request some other page caused, so the endpoint needs no CSRF token and
    the no-credentials rule for keys covers everything it can do."""

    statuses = ( 401 , 403 )

    def refuse( self , request: Request ) -> Response | None:
        actor = actor_from( request )
        if actor is None:
            response = _refuse( 401 , "not authenticated" , CODE_NOT_AUTHENTICATED )
            response.headers[ "WWW-Authenticate" ] = "Bearer"
            return response
        if not actor.via_api_key:
            return _refuse( 403 , "this endpoint requires an API key, not a signed-in session" )
        return None


# What a viewer may still send besides reads: signing out, ending its own
# sessions, and cancelling its own login link -- each only takes a way in
# away (so is the bulk route that ends several at once). /mcp is let
# through because a viewer key reads through it, and MCP hides every tool that
# is not a read from a viewer (Tool.visible_to). The public sign-in routes are let through because they do not act as the
# signed-in account at all: opening a login link for another account in a
# browser a viewer is signed in on has to work.
VIEW_ONLY_ALLOWED = re.compile(
    r"^/(?:api/logout|api/account/login-link/cancel|api/account/sessions/revoke-others"
    r"|api/account/sessions/[^/]+/revoke|api/bulk/account/sessions/revoke|mcp|api/login(?:/[^/]+)?|api/join/[^/]+|api/view"
    # A key rotating its own secret takes the old one away (portal contract v3).
    r"|api/keys/self/rotate"
    # A viewer key may make a viewer agent key (no stronger than itself), and
    # revoke itself, which only takes power away.
    r"|api/keys/self/mint|api/keys/self/revoke)$"
)


def viewer_may_call( route: str ) -> bool:
    """Whether a viewer may call a route, given as "METHOD /path" (a real
    path or a route's template). ViewOnly asks it of every request, and MCP of
    every tool (Tool.visible_to), so the two cannot disagree."""
    method , _ , path = route.partition( " " )
    return method in ( "GET" , "HEAD" , "OPTIONS" ) or VIEW_ONLY_ALLOWED.match( path ) is not None


# What a view link's session may not even read: the account's sign-in
# settings. Someone looking at what Alice sees has no business with her
# devices, keys or links.
VIEW_LINK_HIDDEN = (
    "/api/account/sessions" , "/api/bulk/account/sessions" , "/api/account/login-link" , "/api/account/view-links" ,
    "/api/account/two-factor" , "/api/account/password" , "/api/account/pin" , "/api/keys" , "/api/bulk/keys" ,
)


def view_link_may_call( route: str ) -> bool:
    """Whether a view link's session may send route, given as "METHOD /path":
    reads, except of the account's sign-in settings, and signing out (and
    opening another view link). Everything else answers 403 view_only, before
    the viewer rule is asked (ViewOnly)."""
    method , _ , path = route.partition( " " )
    if method == "POST" and path in ( "/api/logout" , "/api/view" ):
        return True
    if method not in ( "GET" , "HEAD" , "OPTIONS" ):
        return False
    return not any( path == hidden or path.startswith( hidden + "/" ) for hidden in VIEW_LINK_HIDDEN )


def signing_in( path: str ) -> bool:
    """The public sign-in routes. A viewer's browser posting to one is not
    acting as the viewer, it is becoming someone (possibly someone else), so
    the view-only rule does not apply there."""
    return path == "/api/login" or path.startswith( ( "/api/login/" , "/api/join/" ) ) or path == "/api/view"


class ViewOnly:
    """The viewer role's one rule, for every route at once: a viewer's
    session or key may read (GET and HEAD) and nothing else, bar
    VIEW_ONLY_ALLOWED. Anything else answers 403 {"error": "view_only", "code": "view_only"} before
    a handler runs.

    Middleware right after LoadActor rather than a guard on each route, so a
    route an app adds later is covered without anyone remembering to: the
    role is read off the actor, so a viewer account's admin key and a
    viewer-scoped key are both held to it."""

    statuses = ( 403 , )

    def __init__( self , app: ASGIApp ) -> None:
        self.app = app

    async def __call__( self , scope: Scope , receive: Receive , send: Send ) -> None:
        if scope[ "type" ] == "http":
            actor = actor_from( Request( scope ) )
            route = f"{scope['method']} {scope['path']}"
            if actor is not None and actor.viewing and not view_link_may_call( route ) and not signing_in( scope[ "path" ] ):
                await _refuse( 403 , "a view link shows the account read-only, without its sign-in settings" , CODE_VIEW_ONLY )( scope , receive , send )
                return
            if actor is not None and actor.is_viewer and not viewer_may_call( route ):
                await _refuse( 403 , "view_only" , CODE_VIEW_ONLY )( scope , receive , send )
                return
        await self.app( scope , receive , send )


def is_owner( request: Request ) -> bool:
    """The owner's own session: in control, or as the seat in an instance.
    Container-level figures and powers go only to it (spec INST-28). Reads
    SQLite: call it from a worker thread."""
    actor = actor_from( request )
    if actor is None or actor.via_api_key or not actor.is_admin:
        return False
    store = bound_store( request )
    if store is None:
        return False
    owner_id = get_owner_id( store )
    return owner_id is not None and owner_id == actor.user.id


def is_control_key( request: Request ) -> bool:
    """An admin-role API key of a service account, in control: the key
    ProjectPortal holds for the whole container (spec INST-33)."""
    actor = actor_from( request )
    if actor is None or actor.api_key is None or not in_control( request ):
        return False
    return actor.user.is_service and actor.api_key.role == ROLE_ADMIN


def is_instance_admin( request: Request ) -> bool:
    """An instance admin's own session, inside its instance, or the owner's
    (is_owner). Reads SQLite: call it from a worker thread."""
    actor = actor_from( request )
    if actor is None or actor.via_api_key:
        return False
    if actor.user.is_instance_admin and not actor.user.disabled and not in_control( request ):
        return True
    return is_owner( request )


class _ThreadGuard:
    """A guard whose check reads SQLite, so it runs in a worker thread.
    Refused requests get the 404 an unknown route gets."""

    statuses = ( 404 , )

    def __init__( self , app: ASGIApp ) -> None:
        self.app = app

    @staticmethod
    def allowed( request: Request ) -> bool:  # pragma: no cover - overridden
        raise NotImplementedError

    async def __call__( self , scope: Scope , receive: Receive , send: Send ) -> None:
        if not await run_in_threadpool( self.allowed , Request( scope ) ):
            await _refuse( 404 , "not_found" , CODE_NOT_FOUND )( scope , receive , send )
            return
        await self.app( scope , receive , send )


class RequireOwner( _ThreadGuard ):
    """Lets through only the owner, signed in from a browser: in control, or
    as the seat inside an instance (is_owner). It guards what reaches outside
    one instance (spec INST-28) -- config.yaml, backups, webhooks, the portal
    connection -- and the owner's own switches. Everyone else, any API key
    included, gets the 404 an unknown route gets: those screens are not
    something to advertise.

    A session, not a key: these reach the whole container, and a key is a
    credential that lives in files."""

    allowed = staticmethod( is_owner )


class RequireInstanceAdmin( _ThreadGuard ):
    """Lets through an instance admin or the owner, signed in from a browser:
    the powers that stay inside one instance (spec INST-29), such as reading
    its activity log. Everyone else, any API key included, gets the 404 an
    unknown route gets, as with RequireOwner."""

    allowed = staticmethod( is_instance_admin )


class RequireControl( Guard ):
    """Lets through only a request in control scope. It goes on the owner's
    Instances screen, so nothing inside an instance, its seat included,
    learns that another exists: they get the 404 an unknown route gets (spec
    INST-22, INST-28)."""

    statuses = ( 404 , )

    def refuse( self , request: Request ) -> Response | None:
        if not in_control( request ):
            return _refuse( 404 , "not_found" , CODE_NOT_FOUND )
        return None


def owner_or_control_key( request: Request ) -> bool:
    """is_owner, or is_control_key. Reads SQLite: call it from a worker
    thread."""
    return is_owner( request ) or is_control_key( request )


class RequireOwnerOrControlKey( _ThreadGuard ):
    """RequireOwner for the Instances routes a control key may also call:
    listing, creating and renaming instances, and appointing their instance
    admins (spec INST-33). It lets through the owner's
    own session, or an admin-role API key of a service account in control,
    which is how ProjectPortal holds one. Every other Instances route stays
    the owner's session's alone. Anyone else gets the 404 an unknown route
    gets. It runs after RequireAdmin and RequireControl."""

    allowed = staticmethod( owner_or_control_key )


def still_signed_in( manager: instances.Manager , credential: str ) -> bool:
    """Whether the session a cookie's credential names is still good: for a
    stream, which the guards check only when it connects. Straight to
    load_session, not through resolve_actor, for the reason still_reads_logs
    gives: an open page re-checking is not the person being there.
    Synchronous."""
    scope = scope_of( credential )
    if scope is None:
        return False
    try:
        store , release = open_scope( manager , scope )
    except instances.InstanceError:
        return False
    try:
        loaded = load_session( store , credential )
        return loaded is not None and not loaded[ 1 ].disabled
    finally:
        release()


def still_reads_logs( manager: instances.Manager , credential: str ) -> bool:
    """RequireInstanceAdmin for the Logs screen's stream, which is only
    checked when it connects. credential is the session it connected with:
    the owner's, or an instance admin's inside their instance. Straight to
    load_session, not through resolve_actor: it must not touch last_seen_at,
    since a stream staying open is not the person being there, and an API
    key has no business answering for a session that ended. Synchronous."""
    scope = scope_of( credential )
    if scope is None:
        return False
    try:
        store , release = open_scope( manager , scope )
    except instances.InstanceError:
        return False
    try:
        loaded = load_session( store , credential )
        if loaded is None:
            return False
        user = loaded[ 1 ]
        if not user.is_admin or user.disabled:
            return False
        if user.is_instance_admin and scope != instances.CONTROL_SCOPE:
            return True
        return get_owner_id( store ) == user.id
    finally:
        release()


def log_actor( actor: Actor | None ) -> dict:
    """Who an activity-log entry belongs to: the account, the role it acted
    with, and which door it came through (a key by its public id only)."""
    if actor is None:
        return { "method": "anon" }
    result = { "user_id": actor.user.id , "name": actor.user.display_name , "role": actor.role , "method": actor.method }
    if actor.api_key is not None:
        result[ "key_id" ] = actor.api_key.id
        result[ "key_name" ] = actor.api_key.name
    return result


def actor_fields( actor: dict[ str , Any ] ) -> dict[ str , Any ] | None:
    """Who acted, as an admin entry's detail and a webhook's actor carry it
    (portal contract v3): actor_user_id, actor_name, and for a key,
    actor_key_id and actor_key_name. None for nobody."""
    if not actor.get( "user_id" ):
        return None
    fields: dict[ str , Any ] = { "actor_user_id": actor[ "user_id" ] , "actor_name": actor.get( "name" , "" ) }
    if actor.get( "key_id" ):
        fields[ "actor_key_id" ] = actor[ "key_id" ]
        fields[ "actor_key_name" ] = actor.get( "key_name" , "" )
    return fields


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def check_csrf( request: Request , submitted: object ) -> bool:
    """Guards state-changing requests. SameSite=Strict already blocks the
    common cross-site POST, but it is a browser-side promise: older browsers,
    odd cross-scheme cases, and non-browser clients do not all honour it. A
    per-session token echoed back in the JSON body costs nothing and does not
    depend on the browser behaving.

    A request authenticated by an API key is exempt, and that is not a hole.
    CSRF exists because a cookie is *ambient* -- the browser attaches it to a
    request some other site caused. Nothing attaches an Authorization header
    on its own; a forged cross-site request from an attacker's page carries no
    key, so there is nothing to forge with. Requiring a token here would
    instead mean every script had to fetch one first, for no gain."""
    actor = actor_from( request )
    if actor is None:
        return False
    if actor.via_api_key:
        return True
    if actor.session is None or not isinstance( submitted , str ) or submitted == "":
        return False
    return encryption.constant_time_equal( actor.session.csrf_token , submitted )
