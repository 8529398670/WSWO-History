"""A person's own sessions: which devices are signed in, and signing them out
(app/models/sessions.py). An API key may do it too; it has no device of its
own, so nothing is current and revoke-others ends them all. Every id is checked against the account asking: someone else's session and one
that does not exist get the same 404. Ending the session in use is what signing
out is for.
"""
from __future__ import annotations

from typing import Annotated , ClassVar

from msgspec import UNSET , Meta , UnsetType
from starlette.requests import Request

from app.apidocs import ADMIN , PATH , Reply , route
from app.apidocs import Request as RequestType
from app.core.db import Store
from app.core.logs import KIND_ADMIN , KIND_AUTH
from app.core.security import actor_from
from app.models import sessions , to_iso , users
from app.models import ip_names
from app.routes.admin import DateTime , OkReply , UserIDPath
from app.routes.helpers import PAGE_DEFAULT , Limit , Offset , Page , Paged , Refused , act_on_refusals , cut_page , get_store
from app.routes.logs import audit


class Session( Reply , kw_only=True ):
    """A signed-in device, as its account (or an admin) sees it."""

    api_name: ClassVar[ str ] = "Session"
    id: str
    current: bool
    created_at: DateTime
    expires_at: DateTime
    last_seen_at: DateTime | UnsetType = UNSET
    ip: str | UnsetType = UNSET
    user_agent: str | UnsetType = UNSET
    label: Annotated[ str , Meta( description="The name you gave this device." ) ] | UnsetType = UNSET
    ip_name: Annotated[ str , Meta( description="What the owner calls this address on the Logs screen. The owner's own list only." , extra_json_schema={ "x-feature": "logs" } ) ] | UnsetType = UNSET


class SessionIDPath( RequestType ):
    """The device a route under .../sessions/{session_id} acts on."""

    session_id: Annotated[ str , PATH , Meta( description="The device's id, from GET /api/account/sessions or GET /api/admin/users/{user_id}/sessions (list_my_sessions or admin_list_user_sessions over MCP)." ) ]


class SessionsReply( Paged ):
    sessions: list[ Session ]


def session_row( session: sessions.Session , current_id: str ) -> Session:
    """Field by field on purpose: secret_hash and csrf_token must not reach a
    response because something later adds a loop over the record."""
    row = Session(
        id=session.id ,
        current=session.id == current_id ,
        created_at=to_iso( session.created_at ) ,
        expires_at=to_iso( session.expires_at ) ,
    )
    if session.last_seen_at is not None:
        row.last_seen_at = to_iso( session.last_seen_at )
    if session.ip:
        row.ip = session.ip
    if session.user_agent:
        row.user_agent = session.user_agent
    if session.label:
        row.label = session.label
    return row


def current_session_id( request: Request ) -> str:
    """The session this request came with, or "" through an API key, which has
    none: nothing in a list is then "current", and nothing is refused as "this
    device"."""
    session = actor_from( request ).session
    return session.id if session is not None else ""


@route(
    "GET /api/account/sessions" , summary="Your signed-in devices" ,
    tag="Account" , feature="sessions" , errors=( 403 , ) ,
    description="Where your account is signed in, a page at a time: id, when it started and was last seen, "
    "the browser, and the name you gave it. Through an API key no device is current. next is the offset of "
    "the following page, or null on the last one." ,
    mcp="list_my_sessions" , read_only=True ,
)
def list_my_sessions( request: Request , body: Page ) -> SessionsReply:
    """Where the caller is signed in, over HTTP and as the MCP
    list_my_sessions tool."""
    store , actor = get_store( request ) , actor_from( request )
    rows = [ session_row( session , current_session_id( request ) ) for session in sessions.list_sessions( store , actor.user.id ) ]
    if actor.user.id == users.get_owner_id( store ):
        _name_rows( store , rows )
    page = cut_page( rows , body )
    return SessionsReply( sessions=page.pop( "rows" ) , **page )


def _name_rows( store: Store , rows: list[ Session ] ) -> None:
    """Adds what the owner calls each address. Names are the owner's own notes
    about people, so they go to the owner and nobody else."""
    namer = ip_names.load_namer( store )
    for row in rows:
        name = namer( row.ip or "" )
        if name:
            row.ip_name = name


def _target_of( store: Store , caller: users.User , user_id: int ) -> tuple[ bool , bool ]:
    """Whether the owner is asking about an account's sessions, and whether the
    caller sees addresses, raising Refused when the account may not be reached.
    The ladder every account route follows (users.may_act_on): nobody reaches
    the owner's, only the owner reaches another admin's (a service account
    counts as one), and any admin reaches an ordinary or viewer account's, or
    their own. Addresses go to the owner, and to the owner's service account
    (ProjectPortal), which matches people across apps by them."""
    if users.get_user( store , user_id ) is None:
        raise Refused( 404 , "no such user" )
    with act_on_refusals( "see the sessions of" ):
        users.may_act_on( store , caller.id , user_id )
    by_owner = caller.id == users.get_owner_id( store )
    return by_owner , by_owner or caller.is_service


class ListUserSessions( UserIDPath ):
    limit: Limit = PAGE_DEFAULT
    offset: Offset = 0


@route(
    "GET /api/admin/users/{user_id}/sessions" , summary="An account's signed-in devices" ,
    tag="Admin" , role=ADMIN , feature="sessions" , errors=( 404 , ) ,
    description="Where an account is signed in: every session, with when it started and was last seen. "
    "Addresses are shown to the owner and service accounts only. Nobody sees the owner's, and only the "
    "owner sees another admin's." ,
    mcp="admin_list_user_sessions" , read_only=True ,
)
def list_user_sessions( request: Request , body: ListUserSessions ) -> SessionsReply:
    """Where an account is signed in, for ending one device rather than
    everything with revoke-access, and for ProjectPortal to tell who is who
    across apps (portal contract v3, admin_sessions), over HTTP and as the MCP
    admin_list_user_sessions tool. Addresses are for the owner and the owner's
    service account only: the activity log keeps them from other admins too.
    What the owner calls an address stays the owner's."""
    store = get_store( request )
    by_owner , shows_ip = _target_of( store , actor_from( request ).user , body.user_id )
    rows = [ session_row( session , current_session_id( request ) ) for session in sessions.list_sessions( store , body.user_id ) ]
    if not shows_ip:
        for row in rows:
            row.ip = UNSET
    if by_owner:
        _name_rows( store , rows )
    page = cut_page( rows , body )
    return SessionsReply( sessions=page.pop( "rows" ) , **page )


class RevokeUserSession( UserIDPath ):
    session_id: Annotated[ str , PATH , Meta( description="The device's id, from GET /api/account/sessions or GET /api/admin/users/{user_id}/sessions (list_my_sessions or admin_list_user_sessions over MCP)." ) ]


@route(
    "POST /api/admin/users/{user_id}/sessions/{session_id}/revoke" , summary="Sign out one of an account's devices" ,
    bulk=True ,
    tag="Admin" , role=ADMIN , feature="sessions" , errors=( 404 , ) ,
    mcp_note="End one of an account's sessions, rather than all of them with admin_revoke_access." ,
    mcp="admin_revoke_user_session" , destructive=True ,
)
def revoke_user_session( request: Request , body: RevokeUserSession ) -> OkReply:
    """Sign one of an account's devices out, and only that: over HTTP or the
    MCP admin_revoke_user_session tool."""
    store = get_store( request )
    _target_of( store , actor_from( request ).user , body.user_id )
    if body.session_id and body.session_id == current_session_id( request ):
        raise Refused( 400 , "use sign out for this device" )
    with act_on_refusals( "end a session of" ):
        found = sessions.revoke_session( store , body.user_id , body.session_id , actor_id=actor_from( request ).user.id )
    if not found:
        raise Refused( 404 , "not found" )
    audit( request , KIND_ADMIN , "session revoked" , { "user_id": body.user_id } )
    return OkReply( ok=True )


class LabelOne( SessionIDPath ):
    label: Annotated[ str , Meta( max_length=sessions.LABEL_MAX_CHARS , description="At most 80 characters." , extra={ "error": "a device name can be at most 80 characters" } ) ]
    expect: Annotated[ str | None , Meta( description="The name you think it has. Answers 409 if it has another." ) ] = None


class LabelOneReply( Reply ):
    ok: bool
    label: str


@route(
    "POST /api/account/sessions/{session_id}/label" , summary="Name one of your devices" ,
    tag="Account" , feature="sessions" , errors=( 404 , 409 ) ,
    description="Give one of your devices a name (at most 80 characters; empty clears it). expect, when "
    "given, is the name you think it has now." ,
    mcp="label_my_session" ,
)
def label_one( request: Request , body: LabelOne ) -> LabelOneReply:
    """Name one of your own devices, this one included, over HTTP or the MCP
    label_my_session tool. An empty label clears the name. Admins see a label
    but cannot set one: it is what the person calls their own device."""
    if not sessions.valid_session_label( body.label ):
        raise Refused( 400 , "a device name can be at most 80 characters" )
    try:
        found = sessions.label_session( get_store( request ) , actor_from( request ).user.id , body.session_id , body.label , body.expect )
    except users.RenameConflictError as stale:
        raise Refused( 409 , str( stale ) , label=stale.current ) from None
    if not found:
        raise Refused( 404 , "not found" )
    # Not the label: it is the person's own words about where they are.
    audit( request , KIND_AUTH , "session_labelled" , {} )
    return LabelOneReply( ok=True , label=body.label.strip() )


@route(
    "POST /api/account/sessions/{session_id}/revoke" , summary="Sign out one of your devices" ,
    bulk=True ,
    tag="Account" , feature="sessions" , errors=( 404 , ) ,
    description="End one of your signed-in sessions; that browser has to sign in again." ,
    mcp="revoke_my_session" , destructive=True ,
)
def revoke_one( request: Request , body: SessionIDPath ) -> OkReply:
    """Sign out one other device, over HTTP or the MCP revoke_my_session
    tool. This device is refused: ending it here would leave the browser
    holding a dead cookie, and signing out is what the sign-out button is for.
    Through an API key there is no "this device", so any of them may go."""
    if body.session_id and body.session_id == current_session_id( request ):
        raise Refused( 400 , "use sign out for this device" )
    if not sessions.revoke_session( get_store( request ) , actor_from( request ).user.id , body.session_id ):
        raise Refused( 404 , "not found" )
    audit( request , KIND_AUTH , "session_revoked" )
    return OkReply( ok=True )


class RevokeOthersReply( Reply ):
    ok: bool
    removed: int


@route(
    "POST /api/account/sessions/revoke-others" , summary="Sign out every other device" ,
    tag="Account" , feature="sessions" ,
    mcp_title="Sign out all your devices" ,
    mcp_description="End every session your account has: through an API key there is no current device to "
    "keep, so every browser signs in again. API keys keep working. Answers with how many were removed." ,
    mcp="revoke_my_other_sessions" , destructive=True ,
)
def revoke_others( request: Request ) -> RevokeOthersReply:
    """The button for a lost phone or a shared computer: everything but this
    device, over HTTP or the MCP revoke_my_other_sessions tool. Through an API
    key, which is no device, that is every session the account has."""
    removed = sessions.revoke_other_sessions( get_store( request ) , actor_from( request ).user.id , current_session_id( request ) )
    audit( request , KIND_AUTH , "sessions_revoked" , { "removed": removed } )
    return RevokeOthersReply( ok=True , removed=removed )
