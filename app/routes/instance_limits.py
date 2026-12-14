"""What the owner set for the request's instance (spec INST-32): its limits,
with the container's defaults filling the gaps, and its sign-in overrides. A
request in control, or bound to nothing, has neither. The route modules that
make an account, take an upload or offer a sign-in feature ask here first. Go
twin: server/routes/instance_limits.go.

The requests-per-minute budget is not here: it is per request rather than per
route, so security.LoadActor counts it (the 429 in INST-32).

Everything here reads SQLite or the registry: call it from a worker thread,
like any other model call.
"""
from __future__ import annotations

from starlette.requests import Request

from app.core import instances
from app.core.error_codes import CODE_INSTANCE_FULL , CODE_NOT_FOUND
from app.core.error_codes import CODE_INSTANCE_QUOTA
from app.core.security import instance_of
from app.models import files
from app.models import users
from app.routes.helpers import Refused , get_config , get_store


def instance_rules( request: Request ) -> tuple[ instances.Limits , instances.AuthOverrides ]:
    """The limits the request's instance runs under, each zero filled from
    config.yaml's instances.default_*, and its sign-in overrides."""
    instance = instance_of( request )
    if instance is None:
        return instances.Limits() , instances.AuthOverrides()
    return instance.effective( get_config( request ).instances ) , instance.auth_overrides


def account_room( request: Request ) -> None:
    """Refuse a new account in an instance at its max_accounts. The seat is
    not counted: it is the owner's, not the instance's."""
    limits , _ = instance_rules( request )
    if limits.max_accounts == 0:
        return
    count = sum( 1 for user in users.list_users( get_store( request ) ) if not user.is_seat )
    if count >= limits.max_accounts:
        raise Refused( 409 , "this instance has as many accounts as it may" , code=CODE_INSTANCE_FULL )


def storage_room( request: Request , size: int ) -> None:
    """Refuse an upload that would take the instance past its storage_bytes."""
    limits , _ = instance_rules( request )
    if limits.storage_bytes == 0:
        return
    used = files.storage_used( get_store( request ) )
    if used + size > limits.storage_bytes:
        raise Refused( 413 , "this instance has no room left for that file" , code=CODE_INSTANCE_QUOTA )


def passwords_off( request: Request ) -> bool:
    """True when the owner switched passwords off for the request's instance."""
    return instance_rules( request )[ 1 ].passwords_off


def invite_links_off( request: Request ) -> bool:
    """True when the owner switched invite links off for the request's
    instance."""
    return instance_rules( request )[ 1 ].invite_links_off


def override_refusal() -> Refused:
    """The answer to a sign-in feature the owner switched off for this
    instance: what the same feature switched off in config.yaml gets."""
    return Refused( 404 , "not found" , code=CODE_NOT_FOUND )
