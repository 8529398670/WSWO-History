"""The owner's ProjectPortal card (portal contract v3): connect the portal
through a service account of its own, see its keys, and disconnect it. The
rules are in app/models/portal.py. Keys are never managed over MCP."""
from __future__ import annotations

from typing import Annotated , ClassVar

import msgspec
from msgspec import Meta
from starlette.requests import Request
from starlette.responses import Response

from app.apidocs import ADMIN , KEY_ONLY , OWNER , Reply , route
from app.apidocs import Request as RequestType
from app.core.error_codes import CODE_FORBIDDEN , CODE_OWNER_REQUIRED
from app.core.error_codes import CODE_TWO_FACTOR_NEEDED
from app.core.logs import KIND_ADMIN , KIND_AUTH
from app.core.security import Guard , actor_from , in_control
from app.models import api_keys , portal
from app.models import two_factor
from app.models import webhooks
from app.models.users import OwnerRequiredError
from app.routes.admin import LoginLinkReply , OkReply , link_reply
from app.routes.api_keys import APIKey , NewAPIKey , api_key_row
from app.routes.helpers import Refused , act_on_refusals , get_config , get_store , not_found
from app.routes.helpers import two_factor_off_hint
from app.routes.instance_limits import account_room
from app.routes.logs import audit
from app.routes.logs import webhook_actor


class RequirePortal( Guard ):
    """Makes every portal route answer 404 while auth.portal is off, exactly
    what an unregistered route would say. Per request, because the switch can
    change while the server runs. The portal's keys are refused in
    app/core/security.py, so this only closes the routes."""

    statuses = ( 404 , )

    def refuse( self , request: Request ) -> Response | None:
        return None if get_config( request ).portal_on else not_found( "not found" )


class PortalAccount( Reply ):
    api_name: ClassVar[ str ] = "PortalAccount"
    id: int
    display_name: str
    keys: Annotated[ list[ APIKey ] , Meta( description="Its live keys, newest first." ) ]
    signs_in_owner: Annotated[ bool , Meta( description="Whether it may sign you, the owner, in (owner_sign_in)." ) ]


class PortalReply( Reply ):
    accounts: Annotated[ list[ PortalAccount ] , Meta( description="Every service account, oldest first." ) ]


@route(
    "GET /api/owner/portal" , summary="ProjectPortal's accounts" ,
    tag="Owner" , role=OWNER , feature="api_keys" , use=[ RequirePortal ] ,
    description="The service accounts ProjectPortal works through, each with its live keys and when they expire." ,
)
def get_portal( request: Request ) -> PortalReply:
    """The card's status: the service accounts and their live keys."""
    return PortalReply( accounts=[
        PortalAccount( id=account.user.id , display_name=account.user.display_name , keys=[ api_key_row( key , account.user.display_name ) for key in account.keys ] , signs_in_owner=account.user.signs_in_owner )
        for account in portal.portal_accounts( get_store( request ) )
    ] )


class PortalConnect( RequestType ):
    days: Annotated[ int , Meta( ge=1 , le=365 , description="How long the key lasts, in days." , extra={ "error": "days must be 1-365" } ) ]
    name: Annotated[ str , Meta( min_length=1 , max_length=80 , description="The service account's name. Left out: ProjectPortal." , extra={ "error": "name must be 1-80 characters" } ) ] = portal.DEFAULT_PORTAL_NAME
    owner_sign_in: Annotated[ bool | None , Meta( description="true lets the account sign you, the owner, in (owner_sign_in); false stops it. Left out: unchanged." ) ] = None


@route(
    "POST /api/owner/portal/connect" , summary="Connect ProjectPortal" ,
    tag="Owner" , role=OWNER , feature="api_keys" , use=[ RequirePortal ] , status=201 , errors=( 403 , 409 ) ,
    description="Makes the service account named name (ProjectPortal when left out) if there is none, and one admin "
    "key for it, lasting days (1-365), that may make keys for other accounts and never makes sign-in links for other admins. owner_sign_in "
    "true also lets it sign you, the owner, in. Answers with the key and its credential, shown only now: paste it into ProjectPortal as this app's admin key." ,
)
def connect_portal( request: Request , body: PortalConnect ) -> NewAPIKey:
    """Make the service account if there is none by that name, and one more
    admin key for it that may make keys and never sign-in links."""
    actor = actor_from( request ).user
    # A key in control lists and creates instances (spec INST-33), so making
    # one waits for the owner's two-factor, as a second instance does (INST-23).
    if in_control( request ) and get_config( request ).instances.owner_two_factor_required and not two_factor.is_on( actor ):
        raise Refused( 403 , "turn two-factor sign-in on for your account before connecting ProjectPortal to the whole server" + two_factor_off_hint( request ) , code=CODE_TWO_FACTOR_NEEDED )
    account_room( request )
    try:
        credential , key , user = portal.connect_portal( get_store( request ) , actor.id , body.name , body.days * 24 * 60 * 60 )
    except portal.BadPortalNameError as refusal:
        raise Refused( 400 , str( refusal ) ) from None
    except api_keys.APIKeyLimitError:
        raise Refused( 400 , "that account already has the maximum number of live API keys" ) from None
    except OwnerRequiredError:
        raise Refused( 403 , "only the owner connects ProjectPortal" , code=CODE_OWNER_REQUIRED ) from None
    if body.owner_sign_in is not None:
        try:
            portal.set_signs_in_owner( get_store( request ) , actor.id , user.id , body.owner_sign_in )
        except OwnerRequiredError:
            raise Refused( 403 , "only the owner connects ProjectPortal" , code=CODE_OWNER_REQUIRED ) from None
        audit( request , KIND_ADMIN , "portal owner sign-in set" , { "user_id": user.id , "on": body.owner_sign_in } )
    audit( request , KIND_ADMIN , "portal connected" , { "user_id": user.id , "key_id": key.id , "expires_at": key.expires_at.isoformat() if key.expires_at else None } )
    request.app.state.webhooks.emit( get_store( request ) , webhooks.EVENT_API_KEY_CREATED , { "key_id": key.id , "user_id": key.user_id , "name": key.name , "role": key.role , "created_by": actor.id } , actor=webhook_actor( request ) )
    return NewAPIKey( **msgspec.structs.asdict( api_key_row( key , user.display_name ) ) , credential=credential )


class PortalDisconnect( RequestType ):
    user_id: Annotated[ int , Meta( description="The service account." ) ]


class PortalDisconnectReply( Reply ):
    ok: bool
    revoked: Annotated[ int , Meta( description="Its keys revoked. The keys and links they made went with them." ) ]


@route(
    "POST /api/owner/portal/disconnect" , summary="Disconnect ProjectPortal" ,
    tag="Owner" , role=OWNER , feature="api_keys" , use=[ RequirePortal ] , errors=( 404 , ) ,
    description="Revokes every key of the service account user_id, and with them every key and link those keys "
    "made. The account stays, with no way in, until Connect gives it a key again." ,
)
def disconnect_portal( request: Request , body: PortalDisconnect ) -> PortalDisconnectReply:
    """Revoke every key of a service account."""
    try:
        with act_on_refusals( "disconnect" ):
            revoked = portal.disconnect_portal( get_store( request ) , actor_from( request ).user.id , body.user_id )
    except portal.NotServiceError:
        revoked = None
    if revoked is None:
        raise Refused( 404 , "no such service account" )
    audit( request , KIND_ADMIN , "portal disconnected" , { "user_id": body.user_id , "revoked": revoked } )
    return PortalDisconnectReply( ok=True , revoked=revoked )


class PortalOwnerSignIn( RequestType ):
    user_id: Annotated[ int , Meta( ge=1 , description="The service account." , extra={ "error": "invalid user id" } ) ]
    on: Annotated[ bool , Meta( description="true lets it make one-time login links for you; false stops it." ) ]


@route(
    "POST /api/owner/portal/owner-sign-in" , summary="Let ProjectPortal sign you in" ,
    tag="Owner" , role=OWNER , feature="api_keys" , use=[ RequirePortal ] , errors=( 404 , ) ,
    description="on true lets the service account user_id make one-time, 15-minute login links for you, the owner, "
    "so Join and Open in ProjectPortal sign you in as yourself. on false stops it. Links it already made still work "
    "until used or expired; Disconnect voids them." ,
)
def set_portal_owner_sign_in( request: Request , body: PortalOwnerSignIn ) -> OkReply:
    """The owner's switch for owner_sign_in: whether ProjectPortal's account
    may sign the owner in here."""
    try:
        found = portal.set_signs_in_owner( get_store( request ) , actor_from( request ).user.id , body.user_id , body.on )
    except portal.NotServiceError:
        found = False
    except OwnerRequiredError:
        raise Refused( 403 , "only the owner does this" , code=CODE_OWNER_REQUIRED ) from None
    if not found:
        raise Refused( 404 , "no such service account" )
    audit( request , KIND_ADMIN , "portal owner sign-in set" , { "user_id": body.user_id , "on": body.on } )
    return OkReply( ok=True )


class OwnerLoginLink( LoginLinkReply ):
    user_id: Annotated[ int , Meta( description="The owner's account id here." ) ]


@route(
    "POST /api/portal/owner-login-link" , summary="A login link for the owner, for ProjectPortal" ,
    tag="Owner" , access=KEY_ONLY , role=ADMIN , feature="api_keys" , use=[ RequirePortal ] ,
    description="Only a service account's key, and only once the owner switched on \"Sign me in from ProjectPortal\" "
    "for that account (403 otherwise). Answers a login link for the owner that works once, for 15 minutes, and "
    "user_id, the owner's id here. Two-factor sign-in still asks for a code." ,
    mcp_http="ProjectPortal's own call: a way in as the owner is never an agent's tool." ,
)
def portal_owner_login_link( request: Request ) -> OwnerLoginLink:
    """owner_sign_in: ProjectPortal's service account asking for a login link
    for the owner, which the owner allowed. Its key made it, so revoking the
    key voids it."""
    actor = actor_from( request )
    if not actor.user.is_service:
        raise Refused( 403 , "only ProjectPortal's service account may ask for this" , code=CODE_FORBIDDEN )
    try:
        credential , info , owner_id = portal.issue_owner_link( get_store( request ) , actor.user.id , actor.lineage_key )
    except ( portal.OwnerSignInOffError , portal.NotServiceError ) as refusal:
        raise Refused( 403 , str( refusal ) , code=CODE_FORBIDDEN ) from None
    audit( request , KIND_AUTH , "owner login link made for the portal" , { "service_id": actor.user.id , "expires_at": info[ "expires_at" ] } )
    return OwnerLoginLink( **link_reply( credential , info ) , user_id=owner_id )
