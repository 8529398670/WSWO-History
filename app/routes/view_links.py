"""View links (portal contract capability view_links, spec AUTH-62..68): a
link that opens one account read-only, with no sign-in. See
app/models/view_links.py. Go's twin is server/routes/view_links.go.

GET /view/<credential> serves the app's page, as GET /login/<credential>
does (StaticServer.serve_login_page): the page asks the person to confirm,
and POST /api/view spends the link. A link made with auto_open (AUTH-78) skips
the question: the page's script opens it (POST /api/view with auto), unless
someone is signed in to their own account here. The GET itself still spends
nothing.
"""
from __future__ import annotations

from typing import Annotated , Any , ClassVar

import msgspec
from msgspec import Meta
from starlette.requests import Request

from app.apidocs import ADMIN , PATH , PUBLIC , SESSION_ONLY , Reply , route
from app.apidocs import Request as RequestType
from app.core import instances
from app.core.logs import KIND_AUTH , LEVEL_INFO , LEVEL_WARN , anonymous
from app.core.middleware import client_ip , trusted_for
from app.core.security import actor_from , bind
from app.models import users , view_links
from app.routes.admin import UserIDPath
from app.routes.auth import SameOriginLogin , SignedIn , sign_in_response
from app.routes.helpers import DateTime , Refused , act_on_refusals , bad_request , get_config , get_store , run
from app.routes.logs import audit , audit_as , user_actor
from app.routes.mcp_tools_accounts import with_view_url

BAD_LINK = view_links.BAD_VIEW_LINK
Label = Annotated[ str , Meta( max_length=view_links.LABEL_MAX , description="What the link is for, shown in the list of links. At most 80 characters." , extra={ "error": BAD_LINK } ) ]
MaxUses = Annotated[ int , Meta( ge=0 , le=view_links.MAX_USES , description="Visits the link allows: 1-1000, or 0 (the default) for unlimited." , extra={ "error": BAD_LINK } ) ]
ExpiresInMinutes = Annotated[ int , Meta( ge=0 , le=view_links.MAX_DAYS * 24 * 60 , description="0 never expires. Default 10080 (7 days)." , extra={ "error": BAD_LINK } ) ]
ShowBanner = Annotated[ bool , Meta( description="Show the visitor a banner saying whose account this is, read-only, with a Stop viewing button. Default false: the view is read-only either way, with nothing saying so." ) ]
AutoOpen = Annotated[ bool , Meta( description="Open the view as soon as the link is visited, without the visitor pressing Open view. Needs max_uses 0 (unlimited). Default false." ) ]
LinkID = Annotated[ str , PATH , Meta( min_length=1 , max_length=64 , description="The link's id, from the list of the account's view links." , extra={ "error": "invalid link id" } ) ]


class ViewLink( Reply ):
    api_name: ClassVar[ str ] = "ViewLink"
    api_doc: ClassVar[ str ] = "A link that opens one account read-only, with no sign-in. The secret is shown once, when it is made."
    id: str
    user_id: int
    label: str
    max_uses: Annotated[ int , Meta( description="Visits it allows. 0 when unlimited." ) ]
    uses: Annotated[ int , Meta( description="Visits so far." ) ]
    show_banner: Annotated[ bool , Meta( description="Whether the visitor sees a banner saying this is a read-only view." ) ]
    auto_open: Annotated[ bool , Meta( description="Whether the view opens without the visitor pressing Open view." ) ]
    created_by: Annotated[ int , Meta( description="Who made it: the account itself, or an admin." ) ]
    created_at: DateTime
    expires_at: Annotated[ DateTime | None , Meta( description="null when it never expires." ) ]
    last_used_at: DateTime | None
    revoked_at: DateTime | None
    live: Annotated[ bool , Meta( description="Whether it still opens the account: not revoked, expired or used up." ) ]


class CreateViewLink( RequestType ):
    label: Label = ""
    max_uses: MaxUses | None = None
    expires_in_minutes: ExpiresInMinutes | None = None
    show_banner: ShowBanner = False
    auto_open: AutoOpen = False


class AdminCreateViewLink( UserIDPath ):
    label: Label = ""
    max_uses: MaxUses | None = None
    expires_in_minutes: ExpiresInMinutes | None = None
    show_banner: ShowBanner = False
    auto_open: AutoOpen = False


class RevokeMyViewLink( RequestType ):
    link_id: LinkID


class RevokeUserViewLink( UserIDPath ):
    link_id: LinkID


class ViewLinkReply( Reply ):
    view_path: Annotated[ str , Meta( description="Path of the view link. Anyone holding it sees the account read-only: treat it like a password. Shown only now." ) ]
    link: ViewLink


class ViewLinksReply( Reply ):
    links: Annotated[ list[ ViewLink ] , Meta( description="Newest first, revoked and expired ones included for 30 days." ) ]


class RevokeViewLinkReply( Reply ):
    link: ViewLink
    ended: Annotated[ int , Meta( description="Views it had open, now ended." ) ]


class OpenViewLink( RequestType ):
    credential: str
    # The page opening the link by itself, with no button pressed.
    auto: bool = False


@route(
    "POST /api/view" , summary="Open a view link" , tag="Sign-in" , access=PUBLIC , use=[ SameOriginLogin ] ,
    description="Opens the account a view link shows, read-only, in this browser. Any session the browser "
    "held ends first. A view never asks for a two-factor code: it can change nothing. "
    "With auto, a link made without auto_open answers 409 and spends nothing." ,
    errors=( 409 , ) ,
)
async def open_view_link( request: Request , body: OpenViewLink ) -> SignedIn:
    """Opens the account a view link shows, in this browser, as a read-only
    session. Guarded like POST /api/login (SameOriginLogin), for the same
    reason: no session exists yet to hold a CSRF token."""
    credential = body.credential.strip().strip( "/" )
    cfg = get_config( request )
    signed = None
    store = None
    if credential:
        try:
            store = await run( bind , request , credential )
        except instances.InstanceError:
            pass
        else:
            try:
                signed = await run( view_links.redeem_view_link , store , credential , cfg.session_ttl_seconds , body.auto )
            except view_links.ViewLinkNeedsConfirmError as refusal:
                raise Refused( 409 , str( refusal ) ) from None
            except view_links.ViewLinkInvalidError:
                pass
    if signed is None:
        audit_as( request , anonymous() , KIND_AUTH , LEVEL_WARN , "view link refused" )
        return bad_request( "invalid view link" )  # type: ignore[return-value]
    ip = client_ip( request.scope , cfg , trusted_for( cfg ) )
    audit_as( request , await run( user_actor , store , signed.user_id , "session" ) , KIND_AUTH , LEVEL_INFO , "view link used" , { "ip": ip } )
    return await sign_in_response( request , signed , SignedIn( ok=True ) , 200 )  # type: ignore[return-value]


@route(
    "GET /api/account/view-links" , summary="Your view links" , tag="Account" , access=SESSION_ONLY ,
)
def list_my_view_links( request: Request ) -> ViewLinksReply:
    """The caller's own view links."""
    return _links_reply( get_store( request ) , actor_from( request ).user.id )


@route(
    "POST /api/account/view-links" , summary="Make a view link to your account" , tag="Account" , access=SESSION_ONLY ,
    description="A link that shows your account to whoever opens it, read-only, with no sign-in. It lasts 7 "
    "days and any number of visits unless you say otherwise. The path is shown only now." ,
)
def create_my_view_link( request: Request , body: CreateViewLink ) -> ViewLinkReply:
    """Makes a view link to the caller's own account."""
    return _issue( request , actor_from( request ).user.id , body )


@route(
    "POST /api/account/view-links/{link_id}/revoke" , summary="Stop one of your view links" , tag="Account" ,
    access=SESSION_ONLY , errors=( 404 , ) ,
    description="The link stops working, and every view it has open ends." ,
)
def revoke_my_view_link( request: Request , body: RevokeMyViewLink ) -> RevokeViewLinkReply:
    """Stops one of the caller's own view links."""
    return _revoke( request , actor_from( request ).user.id , body.link_id )


@route(
    "GET /api/admin/users/{user_id}/view-links" , summary="An account's view links" , tag="Admin" , role=ADMIN ,
    errors=( 404 , ) ,
    description="The account's view links, newest first, with what each allows and whether it still opens "
    "the account. Revoked and expired ones stay listed for 30 days." ,
    mcp="admin_list_view_links" ,
)
def list_user_view_links( request: Request , body: UserIDPath ) -> ViewLinksReply:
    """An account's view links, for an admin."""
    store = get_store( request )
    if users.get_user( store , body.user_id ) is None:
        raise Refused( 404 , "no such user" )
    return _links_reply( store , body.user_id )


@route(
    "POST /api/admin/users/{user_id}/view-links" , summary="Make a view link to an account" , tag="Admin" ,
    role=ADMIN , errors=( 404 , 409 ) ,
    description="A link that shows the account to whoever opens it, read-only, with no sign-in: what the "
    "person sees, minus their sign-in settings. It lasts 7 days and any number of visits unless you say "
    "otherwise. The owner rule applies; an owner seat and a service account have none. The path is shown "
    "only now." ,
    mcp="admin_create_view_link" , call=with_view_url ,
)
def create_user_view_link( request: Request , body: AdminCreateViewLink ) -> ViewLinkReply:
    """Makes a view link to someone's account, for an admin."""
    return _issue( request , body.user_id , body )


@route(
    "POST /api/admin/users/{user_id}/view-links/{link_id}/revoke" , summary="Stop an account's view link" ,
    tag="Admin" , role=ADMIN , errors=( 404 , ) ,
    description="The link stops working, and every view it has open ends. The owner rule applies." ,
    mcp="admin_revoke_view_link" , destructive=True ,
)
def revoke_user_view_link( request: Request , body: RevokeUserViewLink ) -> RevokeViewLinkReply:
    """Stops one of an account's view links, for an admin."""
    return _revoke( request , body.user_id , body.link_id )


def _links_reply( store: Any , user_id: int ) -> ViewLinksReply:
    return ViewLinksReply( links=[ msgspec.convert( info , ViewLink ) for info in view_links.list_view_links( store , user_id ) ] )


def _issue( request: Request , user_id: int , body: Any ) -> ViewLinkReply:
    try:
        with act_on_refusals( "make a view link to" ):
            credential , info = view_links.issue_view_link(
                get_store( request ) , user_id , actor_from( request ).user.id , body.label , body.max_uses , body.expires_in_minutes ,
                body.show_banner , body.auto_open ,
            )
    except ( view_links.BadViewLinkError , view_links.AutoOpenNeedsUnlimitedError ) as refusal:
        raise Refused( 400 , str( refusal ) ) from None
    except view_links.NoSuchUserError:
        raise Refused( 404 , "no such user" ) from None
    audit( request , KIND_AUTH , "view link created" , {
        "user_id": user_id , "link_id": info[ "id" ] , "label": info[ "label" ] , "max_uses": info[ "max_uses" ] , "expires_at": info[ "expires_at" ] ,
        "show_banner": info[ "show_banner" ] , "auto_open": info[ "auto_open" ] ,
    } )
    return ViewLinkReply( view_path=f"/view/{credential}" , link=msgspec.convert( info , ViewLink ) )


def _revoke( request: Request , user_id: int , link_id: str ) -> RevokeViewLinkReply:
    try:
        with act_on_refusals( "revoke a view link of" ):
            info , ended = view_links.revoke_view_link( get_store( request ) , user_id , link_id , actor_from( request ).user.id )
    except view_links.ViewLinkNotFoundError:
        raise Refused( 404 , "view link not found" ) from None
    audit( request , KIND_AUTH , "view link revoked" , { "user_id": user_id , "link_id": link_id , "ended": ended } )
    return RevokeViewLinkReply( link=msgspec.convert( info , ViewLink ) , ended=ended )
