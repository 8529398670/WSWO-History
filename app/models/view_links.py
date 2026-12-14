"""View links (portal contract capability view_links, spec AUTH-62..68): a link
that opens one account read-only, for whoever holds it -- "look at what Alice
sees", with no account and no sign-in of the visitor's own. Go's twin is
server/models/view_link.go.

Redeeming one makes an ordinary browser session for the account, marked with
the link (Session.view_link_id). Loading that session caps its role at viewer
(security.resolve_session), so the one view-only guard that already refuses
every viewer write covers it, and it keeps the account's sign-in settings
(sessions, keys, links, password, PIN, two-factor) out of sight. Revoking the
link, or its expiry, ends every session it made: load_session asks the link
each time (view_link_session_dead).

Unlike a login link, an account may hold many view links at once, each with a
label, so one can be revoked without the others. The secret is random, so it
is stored as a sha256 (AUTH-3): redeeming costs one lookup, not a bcrypt.

Two choices per link (AUTH-77, AUTH-78): show_banner, whether the page says it
is a view (off by default: the view is read-only either way), and auto_open,
whether the page opens the view without the visitor pressing a button.
auto_open needs unlimited uses: the button exists so a link preview cannot
spend a visit, and a link with no limit has none to spend.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime , timedelta
from typing import Any

from app.core import encryption
from app.core.db import BUCKET_SESSIONS , BUCKET_USERS , BUCKET_VIEW_LINKS , Record , Store , Transaction
from app.models import from_iso , to_iso , utc_now
from app.models.sessions import join_credential , new_session , split_credential
from app.models.sign_in import SignIn
from app.models.users import OwnerSeatError , ServiceAccountError , User , may_act_on_id_tx , may_act_on_tx

LABEL_MAX = 80
MAX_USES = 1000
MAX_DAYS = 365
# How long a link lasts when no expiry is given.
DEFAULT_TTL = timedelta( days=7 )
# How long a revoked, expired or used-up link is kept, so the account's list
# can still show what happened to it.
RETENTION = timedelta( days=30 )

BAD_VIEW_LINK = "label must be at most 80 characters, max_uses 0 (unlimited) or 1-1000, expires_in_minutes 0 (never) or 1-525600"


class ViewLinkInvalidError( Exception ):
    """Malformed, unknown, wrong secret, revoked, expired, used up, or its
    account is gone, disabled or a service account: one error for all of them
    (AUTH-5)."""

    def __init__( self ) -> None:
        super().__init__( "invalid view link" )


class BadViewLinkError( ValueError ):
    def __init__( self ) -> None:
        super().__init__( BAD_VIEW_LINK )


class AutoOpenNeedsUnlimitedError( ValueError ):
    """auto_open on a link with a use limit."""

    def __init__( self ) -> None:
        super().__init__( "auto_open needs unlimited uses: max_uses 0" )


class ViewLinkNeedsConfirmError( Exception ):
    """An automatic open of a link that does not allow one. Nothing is spent;
    the page asks the visitor instead."""

    def __init__( self ) -> None:
        super().__init__( "this view link opens only when the visitor confirms" )


class ViewLinkNotFoundError( LookupError ):
    def __init__( self ) -> None:
        super().__init__( "view link not found" )


class NoSuchUserError( LookupError ):
    def __init__( self ) -> None:
        super().__init__( "no such user" )


@dataclass
class ViewLink:
    """One link. id is the record's key and the credential's id part."""

    id: str
    user_id: int
    label: str
    secret_hash: str
    max_uses: int
    created_by: int
    created_at: datetime
    show_banner: bool = False
    auto_open: bool = False
    # None: never expires.
    expires_at: datetime | None = None
    uses: int = 0
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    def expired( self , now: datetime ) -> bool:
        return self.expires_at is not None and now > self.expires_at

    def used_up( self ) -> bool:
        return self.max_uses > 0 and self.uses >= self.max_uses

    def live( self , now: datetime | None = None ) -> bool:
        """Whether the link still opens its account. A used-up link no longer
        opens it, but the sessions it already made stay until it is revoked or
        expires (live_for_sessions)."""
        now = now or utc_now()
        return self.revoked_at is None and not self.expired( now ) and not self.used_up()

    def live_for_sessions( self , now: datetime ) -> bool:
        return self.revoked_at is None and not self.expired( now )

    def info( self ) -> dict[ str , Any ]:
        """The link as a list shows it: never the secret."""
        return {
            "id": self.id ,
            "user_id": self.user_id ,
            "label": self.label ,
            "max_uses": self.max_uses ,
            "uses": self.uses ,
            "show_banner": self.show_banner ,
            "auto_open": self.auto_open ,
            "created_by": self.created_by ,
            "created_at": to_iso( self.created_at ) ,
            "expires_at": to_iso( self.expires_at ) ,
            "last_used_at": to_iso( self.last_used_at ) ,
            "revoked_at": to_iso( self.revoked_at ) ,
            "live": self.live() ,
        }

    def to_record( self ) -> Record:
        return {
            "id": self.id ,
            "user_id": self.user_id ,
            "label": self.label ,
            "secret_hash": self.secret_hash ,
            "max_uses": self.max_uses ,
            "uses": self.uses ,
            "show_banner": self.show_banner ,
            "auto_open": self.auto_open ,
            "created_by": self.created_by ,
            "created_at": to_iso( self.created_at ) ,
            "expires_at": to_iso( self.expires_at ) ,
            "last_used_at": to_iso( self.last_used_at ) ,
            "revoked_at": to_iso( self.revoked_at ) ,
        }

    @classmethod
    def from_record( cls , record: Record ) -> "ViewLink":
        return cls(
            id=record[ "id" ] ,
            user_id=record[ "user_id" ] ,
            label=record.get( "label" , "" ) ,
            secret_hash=record[ "secret_hash" ] ,
            max_uses=record.get( "max_uses" , 0 ) ,
            uses=record.get( "uses" , 0 ) ,
            show_banner=record.get( "show_banner" , False ) ,
            auto_open=record.get( "auto_open" , False ) ,
            created_by=record.get( "created_by" ) or 0 ,
            created_at=from_iso( record[ "created_at" ] ) ,
            expires_at=from_iso( record.get( "expires_at" ) ) ,
            last_used_at=from_iso( record.get( "last_used_at" ) ) ,
            revoked_at=from_iso( record.get( "revoked_at" ) ) ,
        )


def issue_view_link(
    store: Store , user_id: int , actor_id: int | None , label: str = "" , max_uses: int | None = None , expires_in_minutes: int | None = None ,
    show_banner: bool = False , auto_open: bool = False ,
) -> tuple[ str , dict[ str , Any ] ]:
    """Makes a link to user_id's account and returns (credential, info), the
    credential shown once. actor_id is who asks: the account itself, an admin
    held to may_act_on_tx, or None for the operator. The owner seat and
    service accounts get none: there is nothing a person would look at in
    either. max_uses None or 0 is unlimited; expires_in_minutes None is
    DEFAULT_TTL, 0 never. auto_open with a use limit is
    AutoOpenNeedsUnlimitedError. Raises BadViewLinkError, NoSuchUserError, and
    may_act_on_tx's refusals."""
    label = label.strip()
    ttl = DEFAULT_TTL if expires_in_minutes is None else timedelta( minutes=expires_in_minutes )
    uses = max_uses or 0
    if len( label ) > LABEL_MAX or uses < 0 or uses > MAX_USES or ttl < timedelta( 0 ) or ttl > timedelta( days=MAX_DAYS ):
        raise BadViewLinkError()
    if auto_open and uses != 0:
        raise AutoOpenNeedsUnlimitedError()
    secret = encryption.url_token( 32 )
    now = utc_now()
    link = ViewLink(
        id=encryption.url_token( 12 ) ,
        user_id=user_id ,
        label=label ,
        secret_hash=encryption.sha256_hex( secret ) ,
        max_uses=uses ,
        show_banner=show_banner ,
        auto_open=auto_open ,
        created_by=actor_id or 0 ,
        created_at=now ,
        expires_at=now + ttl if ttl > timedelta( 0 ) else None ,
    )
    with store.transaction() as tx:
        record = tx.get( BUCKET_USERS , user_id )
        if record is None:
            raise NoSuchUserError()
        target = User.from_record( record )
        may_act_on_tx( tx , actor_id , target )
        if target.is_service:
            raise ServiceAccountError()
        if target.is_seat:
            raise OwnerSeatError()
        tx.put( BUCKET_VIEW_LINKS , link.id , link.to_record() )
    return join_credential( store , link.id , secret ) , link.info()


def redeem_view_link( store: Store , credential: str , session_ttl_seconds: int , auto: bool = False ) -> SignIn:
    """Spends one visit of a link and makes the session it grants, in one
    transaction: two visits racing for the last use cannot both get in, and a
    link revoked meanwhile is refused. Every failure is ViewLinkInvalidError
    (AUTH-5), except auto (the page opening the link by itself) on a link
    without auto_open: that is ViewLinkNeedsConfirmError, and spends nothing."""
    parts = split_credential( store , credential )
    if parts is None:
        raise ViewLinkInvalidError()
    link_id , secret = parts
    with store.transaction() as tx:
        record = tx.get( BUCKET_VIEW_LINKS , link_id )
        now = utc_now()
        link = None if record is None else ViewLink.from_record( record )
        if link is None or not encryption.constant_time_equal( link.secret_hash , encryption.sha256_hex( secret ) ) or not link.live( now ):
            raise ViewLinkInvalidError()
        owner_record = tx.get( BUCKET_USERS , link.user_id )
        owner = None if owner_record is None else User.from_record( owner_record )
        if owner is None or owner.disabled or owner.is_service:
            raise ViewLinkInvalidError()
        if auto and not link.auto_open:
            raise ViewLinkNeedsConfirmError()
        link.uses += 1
        link.last_used_at = now
        tx.put( BUCKET_VIEW_LINKS , link.id , link.to_record() )
        # A view never asks for a code: it is not a sign-in of the account,
        # and it can do nothing a code would protect.
        ttl = float( session_ttl_seconds )
        if link.expires_at is not None:
            ttl = min( ttl , ( link.expires_at - now ).total_seconds() )
        session_id , session_credential , session = new_session( store , owner.id , ttl )  # type: ignore[arg-type]
        session.view_link_id = link.id
        tx.put( BUCKET_SESSIONS , session_id , session.to_record() )
    return SignIn( user_id=owner.id , session_credential=session_credential )


def get_view_link( store: Store , link_id: str ) -> ViewLink | None:
    """One link, for the session's "viewing" note."""
    record = store.get( BUCKET_VIEW_LINKS , link_id )
    return None if record is None else ViewLink.from_record( record )


def list_view_links( store: Store , user_id: int ) -> list[ dict[ str , Any ] ]:
    """An account's links, newest first, revoked and expired ones included
    until purge drops them."""
    links = [ ViewLink.from_record( record ) for _ , record in store.all( BUCKET_VIEW_LINKS ) ]
    mine = sorted( ( link for link in links if link.user_id == user_id ) , key=lambda link: link.created_at , reverse=True )
    return [ link.info() for link in mine ]


def revoke_view_link( store: Store , user_id: int , link_id: str , actor_id: int | None ) -> tuple[ dict[ str , Any ] , int ]:
    """Stops one of user_id's links and ends every session it made; answers
    (info, sessions ended). actor_id is held to may_act_on_id_tx, as for
    issue_view_link. Someone else's link, or an unknown one, is
    ViewLinkNotFoundError."""
    with store.transaction() as tx:
        may_act_on_id_tx( tx , actor_id , user_id )
        record = tx.get( BUCKET_VIEW_LINKS , link_id )
        link = None if record is None else ViewLink.from_record( record )
        if link is None or link.user_id != user_id:
            raise ViewLinkNotFoundError()
        if link.revoked_at is None:
            link.revoked_at = utc_now()
            tx.put( BUCKET_VIEW_LINKS , link.id , link.to_record() )
        ended = tx.delete_where( BUCKET_SESSIONS , lambda _key , session: session.get( "view_link_id" ) == link_id )
        return link.info() , ended


def revoke_view_links_for_user_tx( tx: Transaction , user_id: int ) -> int:
    """Revokes every live link an account holds, inside revoke_all_credentials:
    a view link is a way in, if only to look. The sessions they made go with
    the account's other sessions there."""
    now = to_iso( utc_now() )
    revoked = 0
    for key , record in tx.all( BUCKET_VIEW_LINKS ):
        if record[ "user_id" ] == user_id and record.get( "revoked_at" ) is None:
            record[ "revoked_at" ] = now
            tx.put( BUCKET_VIEW_LINKS , key , record )
            revoked += 1
    return revoked


def delete_view_links_for_user_tx( tx: Transaction , user_id: int ) -> int:
    """Removes every link an account holds, inside delete_user."""
    return tx.delete_where( BUCKET_VIEW_LINKS , lambda _key , record: record[ "user_id" ] == user_id )


def view_link_session_dead( store: Store , link_id: str ) -> bool:
    """True for a session a view link made once the link is revoked, expired
    or gone. Revoking already deletes such sessions; this covers expiry,
    which nothing runs at."""
    record = store.get( BUCKET_VIEW_LINKS , link_id )
    return record is None or not ViewLink.from_record( record ).live_for_sessions( utc_now() )


def purge_view_links( store: Store ) -> int:
    """Drops links revoked or expired more than RETENTION ago, from the
    hourly purge."""
    now = utc_now()

    def gone( _key: Any , record: Record ) -> bool:
        link = ViewLink.from_record( record )
        if link.revoked_at is not None and now - link.revoked_at > RETENTION:
            return True
        return link.expired( now ) and link.expires_at is not None and now - link.expires_at > RETENTION

    return store.delete_where( BUCKET_VIEW_LINKS , gone )
