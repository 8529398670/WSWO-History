"""Signing in with a login link. Redeeming a valid link is the login; there
is nothing to phish out of a user beyond the link itself, which dies on first
use. An account with two-factor on goes on to give a code (see two_factor.py).

It takes two steps. GET /login/<credential> only serves the app's page
(StaticServer.serve_login_page), which asks the person to confirm; the page
then POSTs the credential here. Link previews in chat apps, mail scanners, and
browser prefetch all fetch a URL without anyone asking them to -- if the GET
were the login, they would spend the link before its owner ever clicked it.
And someone already signed in is told that continuing switches accounts,
rather than being silently signed in as whoever the link belongs to.
"""
from __future__ import annotations

from collections.abc import Awaitable , Callable
from typing import Annotated , Any

from msgspec import Meta
from starlette.requests import Request
from starlette.responses import Response

from app.apidocs import PUBLIC , Reply , one_of , route
from app.apidocs import Request as RequestType
from app.apidocs.route import reply_response
from app.core import instances
from app.core.config import Config
from app.core.logs import KIND_AUTH , LEVEL_INFO , LEVEL_WARN , anonymous
from app.core.middleware import client_ip , trusted_for
from app.core.security import Guard , bind , manager_from , note_legacy , set_hint , set_session_cookie
from app.core.static_files import StaticServer
from app.models import login_tokens , users
from app.models import sessions
from app.models.sign_in import SignIn , SignInRules
from app.routes.account import destroy_cookie_session
from app.routes.helpers import bad_request , forbidden , get_config , get_store , run
from app.routes.logs import audit_as , user_actor


class SignedIn( Reply ):
    ok: bool


class TwoFactorChallenge( Reply ):
    """A sign-in that waits for a code: the page asks for it and sends it
    with the challenge to /api/login/two-factor."""

    two_factor: bool
    challenge: str


# What every way of signing in answers.
SIGN_IN = one_of(
    "SignIn" , SignedIn , TwoFactorChallenge ,
    doc="Either the sign-in finished, or a two-factor code is needed: send it with the challenge to /api/login/two-factor." ,
)


def same_origin_json( request: Request ) -> bool:
    """True for a request with a JSON content type that, if it came from a
    browser, came from one of this site's own pages."""
    media_type = request.headers.get( "content-type" , "" ).split( ";" , 1 )[ 0 ].strip().lower()
    if media_type != "application/json":
        return False
    return request.headers.get( "sec-fetch-site" , "same-origin" ) == "same-origin"


class SameOriginLogin( Guard ):
    """Refuses a sign-in that is not JSON from one of this site's own pages,
    before its body is read. It goes in front of each public sign-in route."""

    statuses = ( 403 , )

    message = "login must be submitted from this site's own login page"

    def refuse( self , request: Request ) -> Response | None:
        return None if same_origin_json( request ) else forbidden( self.message )


class SameOriginJoin( SameOriginLogin ):
    """SameOriginLogin for the invite-link routes."""

    message = "invite links must be used from this site's own page"




def issuer( store: Any , admin_id: int ) -> tuple[ str , dict[ str , Any ] | None ]:
    """The name of the admin who reissued the link a sign-in came through
    (LoginToken.issued_by), for its log entry, and the detail that goes with
    it; "" and None when nobody else did. An admin can sign in as anyone below
    them that way, so the account's own log says so. Reads SQLite: call it
    through run()."""
    if not admin_id:
        return "" , None
    admin = users.get_user( store , admin_id )
    return ( admin.display_name if admin is not None else f"#{admin_id}" ) , { "issued_by": admin_id }


def sign_in_rules( cfg: Config ) -> SignInRules:
    return SignInRules( session_ttl_seconds=cfg.session_ttl_seconds , two_factor=cfg.two_factor_enabled )


async def sign_in_response( request: Request , signed: SignIn , payload: Any , status: int ) -> Response:
    """How every way of signing in ends. A challenge goes back to the page,
    which asks for the code, and nothing changes in this browser yet.
    Otherwise this browser switches to the new session: the one it had is
    ended server-side, not merely replaced in the cookie jar."""
    if signed.challenge:
        return reply_response( TwoFactorChallenge( two_factor=True , challenge=signed.challenge ) )
    await destroy_cookie_session( request )
    response = reply_response( payload , status )
    set_session_cookie( response , get_config( request ) , signed.session_credential )
    await _remember_client( request , signed.session_credential )
    return response


async def _remember_client( request: Request , credential: str ) -> None:
    """Best effort: the person is signed in by now, and a sign-in is not worth
    failing over what the Account screen will show about it."""
    cfg = get_config( request )
    parts = sessions.split_any_scope( credential )
    if parts is None:
        return
    ip = client_ip( request.scope , cfg , trusted_for( cfg ) )
    try:
        await run( sessions.remember_client , get_store( request ) , parts[ 0 ] , ip , request.headers.get( "user-agent" , "" ) )
    except Exception as error:  # noqa: BLE001 -- see above
        print( f"[sessions] could not note where a sign-in came from: {error}" , flush=True )


class RedeemLoginLink( RequestType ):
    credential: Annotated[ str , Meta( extra={ "error": "invalid login link" } ) ]


@route( "POST /api/login" , summary="Redeem a login link" , tag="Sign-in" , access=PUBLIC , use=[ SameOriginLogin ] )
async def redeem_login_link( request: Request , body: RedeemLoginLink ) -> SIGN_IN:
    """The one state-changing route with no CSRF token -- there is no session
    yet to hold one -- so it is guarded differently. A forged login signs a
    victim's browser in to the *attacker's* account, after which anything the
    victim does lands where the attacker can read it. Requiring a JSON body is
    what blocks that: an HTML form cannot send one, and a cross-origin fetch
    that tries needs a CORS preflight this server never approves.
    Sec-Fetch-Site, which every current browser sends, refuses the rest
    outright."""
    credential = body.credential.strip().strip( "/" )

    cfg = get_config( request )
    # The link names its instance (spec INST-14). One that names none that is
    # live gets the same answer as a wrong secret, after the same bcrypt
    # (INST-15). Expired, already spent, never existed, wrong secret, or a
    # disabled account all get the same answer too. Telling them apart would
    # let someone probe which links are real.
    signed = None
    if credential:
        try:
            store = await run( bind , request , credential )
        except instances.InstanceError:
            await run( login_tokens.dummy_compare )
        else:
            signed = await run( login_tokens.redeem_login_token , store , credential , sign_in_rules( cfg ) )
    if signed is None:
        audit_as( request , anonymous() , KIND_AUTH , LEVEL_WARN , "login link refused" )
        return bad_request( "invalid login link" )
    await run( note_legacy , manager_from( request ) , "link" , credential )
    name , detail = await run( issuer , store , signed.issued_by )
    message = f"signed in with a link issued by {name}" if name else "signed in with a login link"
    if signed.challenge:
        message = "login link accepted, waiting for a code"
    audit_as( request , await run( user_actor , store , signed.user_id , "session" ) , KIND_AUTH , LEVEL_INFO , message , detail )
    return await sign_in_response( request , signed , SignedIn( ok=True ) , 200 )


def instance_sign_in_page( static_server: StaticServer ) -> Callable[ [ Request ] , Awaitable[ Response ] ]:
    """/i/{scope}: an instance's sign-in address, the ordinary sign-in page
    with the password form set to that scope (spec INST-18). It answers the
    same whether or not the scope exists, so the address says nothing about
    which instances there are."""

    async def show( request: Request ) -> Response:
        response = await static_server.serve_login_page( request )
        set_hint( response , get_config( request ) , request.path_params.get( "scope" , "" ) )
        return response

    return show
