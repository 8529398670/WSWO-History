"""Self-service endpoints for any signed-in caller: who am I, rename myself,
a login link for another device, log out. The account screen itself is static/js/app.js, calling these."""
from __future__ import annotations

from dataclasses import replace
from typing import Annotated , ClassVar , Literal

from msgspec import UNSET , Meta , UnsetType
from starlette.requests import Request

from app.apidocs import SESSION_ONLY , Reply , route
from app.apidocs import Request as RequestType
from app.apidocs.route import reply_response
from app.core.config import Config
from app.core.config import repo_file
from app.core.logs import KIND_AUTH
from app.core import security
from app.core.security import actor_from , clear_session_cookie , instance_of , manager_from , scope_from
from app.models import login_tokens , users , view_links
from app.models import to_iso
from app.models import api_keys
from app.models import passwords
from app.models import pins
from app.models import themes
from app.models import two_factor
from app.routes.api_docs_md import api_doc_url
from app.routes.api_docs_md import mcp_doc_url
from app.routes.admin import CancelLoginLinkReply , DisplayName , ExpiresInMinutes , LoginLink , LoginLinkReply , MaxUses , OkReply , RenameUserReply , link_options , link_reply
from app.routes.admin import key_login_link_options
from app.routes.helpers import refuse_key_born
from app.routes.helpers import Refused , get_config , get_store , run
from app.routes.helpers import DateTime
from app.routes.logs import audit
from app.routes.themes import Theme , theme_list
from app.routes.mcp_tools_accounts import with_login_url


class MeKey( Reply , kw_only=True ):
    """What /api/me says about the calling key, so an outside tool knows
    before it clicks whether the key can make keys, and when it stops
    working."""

    api_name: ClassVar[ str ] = "MeKey"
    id: str
    name: str
    role: Annotated[ Literal[ "admin" , "user" , "viewer" ] , Meta( description="The key's own role. The role it acts with is the lower of this and the account's." ) ]
    may_mint_keys: Annotated[ bool , Meta( description="Whether this key may make keys for other accounts." ) ]
    may_sign_in: Annotated[ bool , Meta( description="Whether this key may make a login link for its own account." ) ]
    expires_at: Annotated[ DateTime , Meta( description="When the key stops working. Absent when it never does." ) ] | UnsetType = UNSET


class MeInstance( Reply , kw_only=True ):
    """The instance a credential belongs to."""

    id: str
    name: Annotated[ str , Meta( description="The owner's name for it: for the owner only." ) ] | UnsetType = UNSET


class MeViewing( Reply ):
    """The view link a session came through."""

    link_id: str
    # Sent only when the link shows its banner (AUTH-77): the label is the link maker's
    # note, not the visitor's.
    label: str
    show_banner: bool


class Me( Reply , kw_only=True ):
    """Who is asking, and what the page needs to know before it draws."""

    api_name: ClassVar[ str ] = "Me"
    authenticated: bool
    contract: Annotated[ int , Meta( description="Which version of the portal contract this app speaks: the Portal contract section of the webserver skills' SKILL.md." ) ]
    capabilities: Annotated[ list[ str ] , Meta( description="The optional parts of that contract this app has on now: viewer_role, account_expiry, key_minting, invite_links, key_sign_in, service_accounts, key_grants, error_codes, key_rotation, admin_sessions, owner_sign_in, user_theme, instances, instance_admin_sign_in, user_data_copy, view_links, user_data_mirror, account_transfer, account_move." ) ]
    id: int
    display_name: str
    role: Annotated[ Literal[ "instance_admin" , "admin" , "user" , "viewer" ] , Meta( description="The effective role: never higher than an API key's own. A viewer may read, and change nothing." ) ]
    account_role: Literal[ "instance_admin" , "admin" , "user" , "viewer" ]
    scope: Annotated[ str , Meta( description="c for the owner's control session, else the id of the instance this credential belongs to." ) ]
    instance: Annotated[ MeInstance | None , Meta( description="The instance this credential belongs to. Absent in control." ) ] | UnsetType = UNSET
    is_owner: bool
    owner: Annotated[ bool , Meta( description="Whether this is the owner's account: the same as is_owner, under portal contract v3's name." ) ]
    kind: Annotated[ Literal[ "person" , "service" , "owner" ] , Meta( description="person, or service for an account that only has API keys and is never signed into (ProjectPortal's own)." ) ]
    login_link: Annotated[ LoginLink | None , Meta( description="Your own live login link, or null." ) ]
    maintenance: Annotated[ Literal[ "none" , "read_only" , "full" ] , Meta( extra_json_schema={ "x-feature": "maintenance" } ) ]
    version: Annotated[ str , Meta( description="The running build. dev when none was stamped." ) ]
    skill: Annotated[ str , Meta( description="The webserver skill this app was scaffolded from (go-webserver or python-webserver), from its .skill-origin.yaml. Absent when that is not known." ) ] | UnsetType = UNSET
    skill_commit: Annotated[ str , Meta( description="The skill's commit this app was scaffolded from or last upgraded to, from its .skill-origin.yaml. Absent when that is not known." ) ] | UnsetType = UNSET
    announcement: Annotated[ str , Meta( description="server.announcement. Empty when there is none." ) ]
    repo: Annotated[ str , Meta( description="app.repo without a trailing / or .git: where the source lives. Empty when it is not set." ) ]
    description: Annotated[ str , Meta( description="app.description. Empty when there is none." ) ]
    show_about: Annotated[ bool , Meta( description="app.show_about: whether the menu has About." , extra_json_schema={ "x-feature": "about" } ) ]
    openapi_url: Annotated[ str , Meta( description="Where to read this API's reference: config/api.json in app.repo, or /api/api.json when there is no repo." , extra_json_schema={ "x-feature": "openapi" } ) ]
    mcp_url: Annotated[ str , Meta( description="Where to read the MCP reference: config/mcp.json in app.repo, or /api/mcp.json when there is no repo. Only with server.mcp on." , extra_json_schema={ "x-feature": "mcp" } ) ]
    api_doc_url: Annotated[ str , Meta( description="Where to read the API reference as a page for people: config/api.md in app.repo, or /docs/api when there is no repo." , extra_json_schema={ "x-feature": "openapi" } ) ]
    mcp_doc_url: Annotated[ str , Meta( description="Where to read the MCP tools as a page for people: config/mcp.md in app.repo, or /docs/mcp when there is no repo." , extra_json_schema={ "x-feature": "mcp" } ) ]
    shortcuts: Annotated[ dict[ str , str ] , Meta( description="The keyboard shortcuts you changed, by action. Mod is Cmd on a Mac and Ctrl elsewhere." , extra_json_schema={ "x-feature": "shortcuts" } ) ]
    themes: Annotated[ list[ Theme ] | None , Meta( description="Your themes (see the Theme schema): your own list, else the app's defaults, else null for the built-in ones." , extra_json_schema={ "x-feature": "appearance" } ) ]
    themes_custom: Annotated[ bool , Meta( description="Whether you have your own list rather than following the defaults." , extra_json_schema={ "x-feature": "appearance" } ) ]
    themes_builtins: Annotated[ int , Meta( description="Which built-in themes that list has seen (see builtins on POST /api/account/themes)." , extra_json_schema={ "x-feature": "appearance" } ) ]
    theme_id: Annotated[ str , Meta( description="The theme you use. Empty: the first." , extra_json_schema={ "x-feature": "appearance" } ) ]
    has_pin: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "invite_links" } ) ]
    username: Annotated[ str , Meta( extra_json_schema={ "x-feature": "passwords" } ) ]
    has_password: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "passwords" } ) ]
    password_blocked: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "passwords" } ) ]
    two_factor: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "two_factor" } ) ]
    passwords_enabled: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "passwords" } ) ]
    two_factor_enabled: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "two_factor" } ) ]
    auth: str
    api_keys_enabled: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "api_keys" } ) ]
    mcp_enabled: Annotated[ bool , Meta( description="server.mcp: whether POST /mcp answers." , extra_json_schema={ "x-feature": "mcp" } ) ]
    files_enabled: Annotated[ bool , Meta( description="files.enabled: whether the Files screen and routes are on." , extra_json_schema={ "x-feature": "files" } ) ]
    invite_links_enabled: Annotated[ bool , Meta( description="Whether invite links are on." , extra_json_schema={ "x-feature": "invite_links" } ) ]
    webhooks_enabled: Annotated[ bool , Meta( description="webhooks.enabled: whether webhooks are sent." , extra_json_schema={ "x-feature": "webhooks" } ) ]
    logs_enabled: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "logs" } ) ]
    logs_ui_clicks: Annotated[ bool , Meta( extra_json_schema={ "x-feature": "logs" } ) ]
    csrf_token: Annotated[ str , Meta( description="Browser sessions only." ) ] | UnsetType = UNSET
    viewing: Annotated[ MeViewing | None , Meta( description="Only for a browser opened through a view link: this account is being shown read-only to whoever holds the link." ) ] | UnsetType = UNSET
    api_key_id: Annotated[ str , Meta( description="API keys only." , extra_json_schema={ "x-feature": "api_keys" } ) ] | UnsetType = UNSET
    api_key_name: Annotated[ str , Meta( description="API keys only." , extra_json_schema={ "x-feature": "api_keys" } ) ] | UnsetType = UNSET
    may_mint_keys: Annotated[ bool , Meta( description="API keys only: whether this key may make keys for other accounts." , extra_json_schema={ "x-feature": "api_keys" } ) ] | UnsetType = UNSET
    key: Annotated[ MeKey , Meta( description="API keys only: what this key may do." , extra_json_schema={ "x-feature": "api_keys" } ) ] | UnsetType = UNSET


@route(
    "GET /api/me" , summary="Who am I" ,
    tag="Account" ,
    description="The account this API key belongs to, the role it acts with (role -- never higher than the "
    "key's own scope), and the account's own role." ,
    mcp="whoami" , read_only=True ,
)
def me( request: Request ) -> Me:
    """The frontend's first call on every page load: it answers "who am I,
    what may I do, and what CSRF token do I echo back". Handing the token out
    here means no page needs a hidden form field or a template variable. The
    MCP whoami tool answers the same, so the two cannot describe the same
    caller differently.

    "role" is the *effective* role, not the account's: a request made with a
    user-scoped API key belonging to an admin reports "user", because that is
    what it may actually do. account_role reports the account itself, for the
    rare caller that needs to tell the two apart. Reporting the account's role
    as "role" would have a client believe it has permissions the server will
    refuse to act on."""
    store , cfg , actor = get_store( request ) , get_config( request ) , actor_from( request )
    # is_owner tells the UI which account-management buttons to offer; the
    # server checks ownership again on every request that depends on it.
    owner_id = users.get_owner_id( store )
    my_themes , themes_custom , themes_builtins = themes.mine( store , actor.user.themes , actor.user.themes_builtins )
    link = login_tokens.live_login_link( store , actor.user.id )
    reply = Me(
        authenticated=True ,
        contract=PORTAL_CONTRACT ,
        capabilities=capabilities( cfg ) ,
        id=actor.user.id ,
        display_name=actor.user.display_name ,
        role=actor.role ,  # type: ignore[arg-type]
        account_role=actor.user.role ,  # type: ignore[arg-type]
        scope=scope_from( request ) or "" ,
        is_owner=actor.user.id == owner_id ,
        owner=actor.user.id == owner_id ,
        kind=actor.user.kind ,  # type: ignore[arg-type]
        login_link=LoginLink( **link ) if link is not None else None ,
        maintenance=cfg.maintenance ,
        version=request.app.state.version ,
        announcement=cfg.announcement ,
        repo=cfg.repo ,
        description=cfg.description ,
        show_about=cfg.show_about ,
        openapi_url=open_api_url( cfg ) ,
        mcp_url=mcp_url( cfg ) ,
        api_doc_url=api_doc_url( cfg ) ,
        mcp_doc_url=mcp_doc_url( cfg ) ,
        shortcuts=actor.user.shortcuts ,
        themes=theme_list( my_themes ) ,
        themes_custom=themes_custom ,
        themes_builtins=themes_builtins ,
        theme_id=actor.user.theme_id ,
        has_pin=pins.has_pin( actor.user ) ,
        username=actor.user.username ,
        has_password=passwords.has_password( actor.user ) ,
        password_blocked=actor.user.password_blocked ,
        two_factor=two_factor.is_on( actor.user ) ,
        passwords_enabled=cfg.passwords_enabled ,
        two_factor_enabled=cfg.two_factor_enabled ,
        auth=actor.method ,
        api_keys_enabled=cfg.api_keys_enabled ,
        mcp_enabled=cfg.mcp_enabled ,
        files_enabled=cfg.files.enabled ,
        invite_links_enabled=cfg.invite_links_enabled ,
        webhooks_enabled=cfg.webhooks.enabled ,
        # Whether track.js sends anything, and whether it sends clicks.
        logs_enabled=cfg.logs.enabled ,
        logs_ui_clicks=cfg.logs.enabled and cfg.logs.ui_clicks ,
    )
    # Only a session has a CSRF token. A key-authenticated request has no
    # ambient credential to protect, so there is nothing to hand back -- see
    # check_csrf.
    if actor.session is not None:
        reply.csrf_token = actor.session.csrf_token
    # A view shows what the person sees, not how they sign in.
    if actor.viewing:
        reply.login_link = None
        viewed = view_links.get_view_link( store , actor.session.view_link_id )
        banner = viewed is not None and viewed.show_banner
        reply.viewing = MeViewing( link_id=actor.session.view_link_id , label=viewed.label if banner else "" , show_banner=banner )
    # The instance's name is the owner's label for it: only the owner sees it
    # (spec INST-31).
    instance = instance_of( request )
    if instance is not None:
        reply.instance = MeInstance( id=instance.iid )
        if actor.user.id == owner_id:
            reply.instance.name = instance.name
    skill , skill_commit = getattr( request.app.state , "skill" , "" ) , getattr( request.app.state , "skill_commit" , "" )
    if skill:
        reply.skill = skill
    if skill_commit:
        reply.skill_commit = skill_commit
    if actor.api_key is not None:
        reply.api_key_id = actor.api_key.id
        reply.api_key_name = actor.api_key.name
        reply.may_mint_keys = actor.api_key.may_mint_keys
        reply.key = MeKey(
            id=actor.api_key.id , name=actor.api_key.name , role=actor.api_key.role ,  # type: ignore[arg-type]
            may_mint_keys=actor.api_key.may_mint_keys , may_sign_in=actor.api_key.may_sign_in ,
        )
        if actor.api_key.expires_at is not None:
            reply.key.expires_at = to_iso( actor.api_key.expires_at )
    return reply


# The portal contract version this template speaks (the "Portal contract"
# section of the python-webserver skill's SKILL.md, which ProjectPortal's
# CROSS_PROJECT.md points at). The portal turns a part of its Manage screen on
# only when capabilities lists it. The webserver-upgrade skill's status reads it.
PORTAL_CONTRACT = 4


def capabilities( cfg: Config ) -> list[ str ]:
    """The parts of the portal contract this app answers right now. Features
    switched off while the server runs drop out of the list with them."""
    found = [ "viewer_role" , "account_expiry" ]
    if cfg.api_keys_enabled:
        found.append( "key_minting" )
    if cfg.invite_links_enabled:
        found.append( "invite_links" )
    if cfg.api_keys_enabled:
        found.append( "key_sign_in" )
        if cfg.portal_enabled:
            found.append( "service_accounts" )
        found.append( "key_grants" )
    found.append( "error_codes" )
    if cfg.api_keys_enabled:
        found.append( "key_rotation" )
    found.append( "admin_sessions" )
    if cfg.portal_on:
        found.append( "owner_sign_in" )
    found.append( "user_theme" )
    found.append( "instances" )
    if cfg.portal_on:
        found.append( "instance_admin_sign_in" )
    found.append( "user_data_copy" )
    found.append( "view_links" )
    found.append( "user_data_mirror" )
    found.append( "account_transfer" )
    found.append( "account_move" )
    return found


def open_api_url( cfg: Config ) -> str:
    """Where the API reference is read: config/api.json in app.repo when
    that is set, so it opens as a page there, else this server's own copy,
    which needs the same sign-in."""
    return repo_file( cfg , "config/api.json" ) or "/api/api.json"


def mcp_url( cfg: Config ) -> str:
    """Where the MCP reference is read: config/mcp.json in app.repo when that
    is set, else this server's own copy, which needs the same sign-in."""
    return repo_file( cfg , "config/mcp.json" ) or "/api/mcp.json"


class Rename( RequestType ):
    display_name: DisplayName
    expect: str | None = None


@route(
    "POST /api/account/rename" , summary="Rename your account" ,
    tag="Account" , errors=( 409 , ) ,
    description="Change your own display name (1-80 characters). expect, when given, is the name you think "
    "it has now; if someone changed it meanwhile the rename is refused with the current name, so nothing is "
    "overwritten unseen." ,
    mcp="rename_account" ,
)
def rename( request: Request , body: Rename ) -> RenameUserReply:
    """Rename yourself, over HTTP or the MCP rename_account tool. expect is
    the name the caller expects to replace: the frontend always sends it, so
    its undo cannot overwrite a rename made elsewhere."""
    if not users.valid_display_name( body.display_name ):
        raise Refused( 400 , "display name must be 1-80 characters" )
    try:
        renamed = users.rename_user( get_store( request ) , actor_from( request ).user.id , body.display_name , body.expect )
    except users.RenameConflictError as refusal:
        raise Refused( 409 , str( refusal ) , display_name=refusal.current ) from None
    if not renamed:
        raise Refused.internal( "rename: the signed-in account has no record" )
    name = body.display_name.strip()
    audit( request , KIND_AUTH , "renamed own account" , { "name": name } )
    return RenameUserReply( ok=True , display_name=name )


class SetPIN( RequestType ):
    pin: Annotated[ str , Meta( extra={ "error": "bad_pin" } ) ]


class SetPINReply( Reply ):
    ok: bool
    has_pin: bool


@route(
    "POST /api/account/pin" , summary="Set or clear your PIN" ,
    tag="Account" , access=SESSION_ONLY , feature="invite_links" ,
)
def set_pin( request: Request , body: SetPIN ) -> SetPINReply:
    """Set, or with an empty pin clear, the PIN asked for when this account
    signs back in through an invite link (see app/models/pins.py)."""
    refuse_key_born( request )
    try:
        if not pins.set_user_pin( get_store( request ) , actor_from( request ).user.id , body.pin ):
            raise Refused.internal( "set pin: the signed-in account has no record" )
    except pins.BadPinError:
        raise Refused( 400 , "bad_pin" ) from None
    audit( request , KIND_AUTH , "pin changed" , { "has_pin": body.pin != "" } )
    return SetPINReply( ok=True , has_pin=body.pin != "" )


class MyLoginLink( RequestType ):
    max_uses: MaxUses | None = None
    expires_in_minutes: ExpiresInMinutes | None = None


@route(
    "POST /api/account/login-link" , summary="A login link for yourself" ,
    tag="Account" ,
    description="A link that signs your own account in on a browser or another device. An API key may ask "
    "only if your account let it, from a browser session (POST /api/keys/{key_id}/sign-in); its link works "
    "once, for at most 15 minutes." ,
    mcp_note="Only works if this key was allowed to make sign-in links, on the API keys card. Answers with "
    "login_url (open it to sign in; it works once, for at most 15 minutes), expires_at and max_uses. Any "
    "older link the account could still use stops working; its signed-in devices stay signed in. Revoking "
    "or deleting this API key voids the link while it is unused, and signs out every device it signed in." ,
    mcp="create_my_login_link" , call=with_login_url ,
)
def create_my_login_link( request: Request , body: MyLoginLink ) -> LoginLinkReply:
    """Mint a login link for the caller's own account: the way to sign in on
    another device without asking an admin. Once by default, or reusable,
    like admin.reissue_login -- it is reissue_login pointed at yourself, so it
    has the same effect: any link the account could still use stops working,
    and existing sessions stay signed in.

    A browser session may always ask. An API key may only when its account
    turned that on for it, from a session (POST /api/keys/{key_id}/sign-in):
    the link becomes an ordinary browser session, which opens everything kept
    from keys (the API keys card, the owner's screens, minting keys) to
    whoever holds the key. A key's link works once and for at most 15
    minutes, whatever it asked for, and revoking the key voids it while it is
    unused."""
    actor = actor_from( request )
    options = link_options( request , body )
    options = key_login_link_options( request , options )
    credential , info = login_tokens.issue_login_link( get_store( request ) , actor.user.id , options )
    audit( request , KIND_AUTH , "own login link created" , { "max_uses": info[ "max_uses" ] , "expires_at": info[ "expires_at" ] } )
    return LoginLinkReply( **link_reply( credential , info ) )


@route(
    "POST /api/account/login-link/cancel" , summary="Stop your own login link working" ,
    tag="Account" ,
    description="Void your account's live login link without making a new one. Devices it already signed in "
    "stay signed in. Answers with removed: 0 or 1." ,
    mcp="cancel_my_login_link" , destructive=True ,
)
def cancel_my_login_link( request: Request ) -> CancelLoginLinkReply:
    """Stop the caller's own live login link working."""
    removed = login_tokens.cancel_login_link( get_store( request ) , actor_from( request ).user.id )
    audit( request , KIND_AUTH , "own login link cancelled" , { "removed": removed } )
    return CancelLoginLinkReply( ok=True , removed=removed )


@route(
    "POST /api/logout" , summary="Sign out" ,
    tag="Account" ,
    mcp_http="Ends a browser session; a key has none to end." ,
)
async def logout( request: Request ) -> OkReply:
    """Deletes the session server-side as well as clearing the cookie, so a
    copy of the cookie captured earlier is dead too.

    It is held to the CSRF token like every other state change. SameSite=
    Strict already stops another site from sending the cookie here, but not a
    page on a sibling subdomain, and being signed out by someone else's page
    is the first step of tricking a person into signing in to the wrong
    account.

    Called with an API key it does nothing and says so by succeeding: there is
    no session to destroy. A key is ended by revoking it, not by logging out."""
    audit( request , KIND_AUTH , "signed out" )
    await destroy_cookie_session( request )
    response = reply_response( OkReply( ok=True ) )
    clear_session_cookie( response , get_config( request ) )
    return response  # type: ignore[return-value]


async def destroy_cookie_session( request: Request ) -> None:
    """Delete the session named by this request's cookie, if any. Deleting
    the record rather than only the cookie is what matters: a copy of the
    cookie taken earlier is then dead too."""
    cfg = get_config( request )
    raw = request.cookies.get( cfg.session_cookie_name , "" )
    if not raw:
        return
    # The session lives in the scope its cookie names, which is not the
    # request's own when a sign-in moves this browser to another instance.
    await run( security.destroy_cookie_session , manager_from( request ) , cfg , raw )
