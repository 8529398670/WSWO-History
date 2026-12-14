"""Solves the chicken-and-egg problem this auth model creates: only an admin
can mint a login link, and on a fresh database there is no admin to do it.

So on first boot -- and only when no enabled admin exists -- the server
creates one and prints a login link (one-time) to its own logs. Whoever can read
the container logs is already trusted with the deployment, so this grants
nothing they did not already have, and it means a fresh deploy is usable
without a separate setup command.

Every path that reveals a credential prints through this module, so they all
have one shape and one warning.
"""
from __future__ import annotations

from app.core import instances
from app.core.config import Config
from app.models import login_tokens , users

RULE = "-" * 72


def ensure_first_admin( manager: instances.Manager , cfg: Config , display_name: str = "Owner" ) -> None:
    """A no-op once the owner exists, so restarting the container does not
    keep minting new accounts.

    The owner lives in control.db (spec INST-20). On a fresh server it is
    made here, with a login link (scope c) printed for it, and so is the
    first instance, "Default", so the app is usable at once: the owner enters
    it from the Instances screen. A server moved from before instances
    already has both (instances_migrate.move_legacy).

    It also adopts an owner for a control.db written before the owner marker
    existed (see users.ensure_owner)."""
    control = manager.control
    users.ensure_owner( control )
    if not manager.list():
        manager.create( DEFAULT_INSTANCE_NAME )
    if users.any_admin_exists( control ):
        return
    user = users.create_user( control , display_name , users.ROLE_ADMIN )
    credential , info = login_tokens.issue_login_link( control , user.id , login_tokens.once( cfg.login_token_ttl_seconds ) )
    print_login_link( cfg , f"first-run owner {display_name!r}" , credential , info )


# The first instance's name on a fresh server.
DEFAULT_INSTANCE_NAME = "Default"


def print_login_link( cfg: Config , label: str , credential: str , info: dict ) -> None:
    """The one moment a login credential is ever visible, as one full URL you
    can click. The address is server.public_url when set; without it the
    server only knows its own listen address, which the note under it says
    rather than leaving a confidently wrong host unexplained.

    The header says LOGIN LINK whatever the link allows; scripts/login.sh and
    docker/run.sh find the link by it."""
    lines = [
        RULE ,
        f"  LOGIN LINK -- {label}" ,
        RULE ,
        f"  {cfg.url}/login/{credential}" ,
        RULE ,
        f"  {login_tokens.describe_link(info)}" ,
        _link_note( cfg ) ,
        "  It is not stored anywhere and cannot be shown again -- if you lose" ,
        "  it, mint another with scripts/login.sh (or: python -m app manage" ,
        "  reissue-login --user-id <id>)." ,
        RULE ,
    ]
    print( "\n".join( lines ) , flush=True )


def print_invite_link( cfg: Config , label: str , credential: str , expires: str ) -> None:
    """Show a new invite link once. Like a login link it is stored only as a
    hash, so this is the only time it can be copied."""
    lines = [
        RULE ,
        f"  INVITE LINK -- {label}" ,
        RULE ,
        f"  {cfg.url}/join/{credential}" ,
        RULE ,
        f"  Works until {expires}." ,
        _link_note( cfg ) ,
        "  Anyone holding it can join, so share it only where you mean to." ,
        "  It cannot be shown again; switch it off in the admin panel." ,
        RULE ,
    ]
    print( "\n".join( lines ) , flush=True )


def print_api_key( cfg: Config , label: str , credential: str , expires: str ) -> None:
    """The one moment an API key is ever visible. Unlike a login link this is
    a complete credential, not a URL; the example request uses the same
    address the links do."""
    lines = [
        RULE ,
        f"  API KEY -- {label}" ,
        RULE ,
        f"  {credential}" ,
        RULE ,
        f"  Expires: {expires}" ,
        "  Send it as a header:" ,
        f'    curl -H "Authorization: Bearer {credential}" {cfg.url}/api/me' ,
        _link_note( cfg ) ,
        "  It is not stored anywhere and cannot be shown again. If it leaks," ,
        "  revoke it: python -m app manage revoke-key --key-id <id>" ,
        RULE ,
    ]
    print( "\n".join( lines ) , flush=True )


def _link_note( cfg: Config ) -> str:
    """Where the address in a printed link came from, so a link built from
    127.0.0.1 is not mistaken for one other people can open."""
    return f"  Address from {cfg.url_source}."
