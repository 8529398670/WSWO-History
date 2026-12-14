"""The server side of a login.

The cookie never carries the user id or the role -- only an opaque reference
-- so revoking access is a matter of deleting this record, with no token
denylist to maintain.

The credential is shaped "<scope>.<id>.<secret>" (spec INST-12): the scope
names the database it lives in, the id is the record key, so lookup is a
single fetch, and only the secret's hash is stored. A stolen database
therefore contains nothing that can be replayed as a cookie. A credential
from before instances has no scope, "<id>.<secret>" (INST-16).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime , timedelta

from app.core import encryption
from app.core.db import BUCKET_SESSIONS , Record , Store , Transaction
from app.models import from_iso , to_iso , utc_now
from app.models.users import User , get_user , may_act_on_id_tx
from app.models.users import RenameConflictError

# How stale last_seen_at is allowed to get: the same trade as
# API_KEY_TOUCH_INTERVAL, a write on one request in a great many.
SESSION_TOUCH_INTERVAL = timedelta( minutes=15 )
USER_AGENT_MAX_CHARS = 256
LABEL_MAX_CHARS = 80


@dataclass
class Session:
    user_id: int
    secret_hash: str
    csrf_token: str
    created_at: datetime
    expires_at: datetime
    # What the Account screen lists, so a person can tell their devices apart.
    # A session from before these existed has none of them.
    ip: str = ""
    user_agent: str = ""
    last_seen_at: datetime | None = None
    # What the account's owner calls this device. It sits beside the browser
    # and system rather than replacing them, so a name cannot hide what a
    # device says it is.
    label: str = ""
    # The API key that made the login link this session came from, empty when
    # a person made it. Revoking or deleting that key ends the session too
    # (login_tokens.void_links_minted_by_key): a key that could sign a browser
    # in must not leave one signed in after it dies.
    minted_by_key: str = ""
    # The admin who reissued the login link this session came from, 0 when
    # nobody else did (see login_tokens.LoginToken.issued_by).
    issued_by: int = 0
    # The view link this session came from, empty for a session a person
    # signed in to. Such a session is the account seen read-only: its role is
    # capped at viewer, and it ends with the link (see view_links.py).
    view_link_id: str = ""
    # The record's key. Filled in on the way out of the store and never written
    # into the record.
    id: str = ""

    def to_record( self ) -> Record:
        record = {
            "user_id": self.user_id ,
            "secret_hash": self.secret_hash ,
            "csrf_token": self.csrf_token ,
            "created_at": to_iso( self.created_at ) ,
            "expires_at": to_iso( self.expires_at ) ,
        }
        if self.ip:
            record[ "ip" ] = self.ip
        if self.user_agent:
            record[ "user_agent" ] = self.user_agent
        if self.last_seen_at is not None:
            record[ "last_seen_at" ] = to_iso( self.last_seen_at )
        if self.label:
            record[ "label" ] = self.label
        if self.minted_by_key:
            record[ "minted_by_key" ] = self.minted_by_key
        if self.issued_by:
            record[ "issued_by" ] = self.issued_by
        if self.view_link_id:
            record[ "view_link_id" ] = self.view_link_id
        return record

    @classmethod
    def from_record( cls , record: Record ) -> "Session":
        return cls(
            user_id=record[ "user_id" ] ,
            secret_hash=record[ "secret_hash" ] ,
            csrf_token=record[ "csrf_token" ] ,
            created_at=from_iso( record[ "created_at" ] ) ,
            expires_at=from_iso( record[ "expires_at" ] ) ,
            ip=record.get( "ip" , "" ) ,
            user_agent=record.get( "user_agent" , "" ) ,
            last_seen_at=from_iso( record.get( "last_seen_at" ) ) ,
            label=record.get( "label" , "" ) ,
            minted_by_key=record.get( "minted_by_key" , "" ) ,
            issued_by=record.get( "issued_by" ) or 0 ,
            view_link_id=record.get( "view_link_id" , "" ) ,
        )


# Compared against when a sha256 credential names no record, so a lookup
# that finds nothing costs what one with a wrong secret costs (spec INST-15).
DUMMY_SHA256 = "0" * 64


def split_credential( store: Store , raw: object ) -> tuple[ str , str ] | None:
    """Take a credential apart for a lookup in store, as (id, secret), and
    refuse one that was not issued for it (INST-12, INST-16): None.

    - three parts, "<scope>.<id>.<secret>": the scope must be store's own;
    - two parts, "<id>.<secret>", from before instances: only where store
      still takes them (Store.legacy).

    This is the second wall between instances. The first is that a request
    only ever holds its own instance's database; this one means a credential
    from instance A presented to instance B's database fails even if the
    wrong database were bound. Shared by sessions, login tokens, invite links,
    sign-in challenges and API keys, which all use the shape."""
    if not isinstance( raw , str ):
        return None
    parts = raw.split( "." )
    if len( parts ) == 3 and store.scope != "" and parts[ 0 ] == store.scope:
        record_id , secret = parts[ 1 ] , parts[ 2 ]
    elif len( parts ) == 2 and store.legacy:
        record_id , secret = parts
    else:
        return None
    if not record_id or not secret:
        return None
    return record_id , secret


def split_any_scope( raw: object ) -> tuple[ str , str ] | None:
    """split_credential without the scope check, for reading the id out of a
    credential this server already resolved (the caller's own session). It
    never decides who someone is."""
    if not isinstance( raw , str ):
        return None
    parts = raw.split( "." )
    if len( parts ) == 3:
        record_id , secret = parts[ 1 ] , parts[ 2 ]
    elif len( parts ) == 2:
        record_id , secret = parts
    else:
        return None
    if not record_id or not secret:
        return None
    return record_id , secret


def join_credential( store: Store , record_id: str , secret: str ) -> str:
    """The one place a credential is spelled: scoped when the database has a
    scope, the two-part shape when it has none."""
    credential = f"{record_id}.{secret}"
    return f"{store.scope}.{credential}" if store.scope else credential


def new_session( store: Store , user_id: int , ttl_seconds: int ) -> tuple[ str , str , Session ]:
    """Returns (session_id, credential, session) without storing anything.
    Its callers -- sign_in.start_sign_in_tx, sign_in.finish_challenge,
    join_invite_link -- store the session in the same transaction that
    checks the link and the account are still good, so there is deliberately
    no create_session that writes one on its own. The credential is set on the cookie and never stored; only its
    secret's hash is."""
    session_id = encryption.url_token( 16 )
    secret = encryption.url_token( 32 )
    now = utc_now()
    session = Session(
        user_id=user_id ,
        secret_hash=encryption.sha256_hex( secret ) ,
        csrf_token=encryption.url_token( 24 ) ,
        created_at=now ,
        expires_at=now + timedelta( seconds=ttl_seconds ) ,
    )
    return session_id , join_credential( store , session_id , secret ) , session


def load_session( store: Store , credential: str ) -> tuple[ Session , User ] | None:
    """None for anything that is not a live session -- wrong shape, unknown
    id, bad secret, expired, or belonging to a disabled user. Callers only
    ever ask "am I logged in", and folding every failure into the same answer
    avoids leaking which check failed."""
    parts = split_credential( store , credential )
    if parts is None:
        return None
    session_id , secret = parts

    record = store.get( BUCKET_SESSIONS , session_id )
    if record is None:
        # The same hash work as a wrong secret (spec INST-15).
        encryption.constant_time_equal( DUMMY_SHA256 , encryption.sha256_hex( secret ) )
        return None
    session = Session.from_record( record )
    session.id = session_id

    if not encryption.constant_time_equal( session.secret_hash , encryption.sha256_hex( secret ) ):
        return None
    if utc_now() > session.expires_at:
        store.delete( BUCKET_SESSIONS , session_id )
        return None

    user = get_user( store , session.user_id )
    if user is None or user.disabled:
        return None
    # A session a key's login link opened ends with the key's expiry, as it
    # does with its revoking. Imported here: api_keys imports this module.
    from app.models.api_keys import key_born_session_dead
    if key_born_session_dead( store , session.minted_by_key ):
        return None
    # A view link's session ends with the link. Imported here: view_links
    # imports this module.
    if session.view_link_id:
        from app.models.view_links import view_link_session_dead
        if view_link_session_dead( store , session.view_link_id ):
            return None
    return session , user


def remember_client( store: Store , session_id: str , ip: str , user_agent: str ) -> None:
    """Note where a new session signed in from. Every way of signing in ends
    in auth.sign_in_response, which calls this, rather than each store of a
    session taking two more arguments."""

    def mutate( record: Record ) -> None:
        record[ "ip" ] = ip
        record[ "user_agent" ] = user_agent[ :USER_AGENT_MAX_CHARS ]
        record[ "last_seen_at" ] = to_iso( utc_now() )

    store.update_value( BUCKET_SESSIONS , session_id , mutate )


def session_expiry( session: Session , now: datetime , ttl_seconds: int , max_age_seconds: int ) -> datetime:
    """When a session used now should end: ttl from now, but never later than
    max_age after it was signed in, and never earlier than it already ends, so
    shortening the ttl does not cut off a session mid-use."""
    limit = session.created_at + timedelta( seconds=max_age_seconds )
    return max( min( now + timedelta( seconds=ttl_seconds ) , limit ) , session.expires_at )


def touch_session( store: Store , session: Session , ttl_seconds: int , max_age_seconds: int ) -> bool:
    """Record use at most once per SESSION_TOUCH_INTERVAL, and move the
    session's end out in the same write, so someone using the app every day is
    not signed out at a date set when they signed in. Without a password that
    would mean asking an admin for a new link. True means the end moved, which
    is the caller's cue to send the cookie again: it has its own expiry.

    Called when a request is resolved, not from load_session, so re-checking
    an open stream does not count as the person doing something. Failures are
    ignored on purpose, like api_keys._touch: a timestamp is not worth failing
    a request for."""
    now = utc_now()
    if session.last_seen_at is not None and now - session.last_seen_at < SESSION_TOUCH_INTERVAL:
        return False
    expires = session_expiry( session , now , ttl_seconds , max_age_seconds )

    def mutate( record: Record ) -> None:
        record[ "last_seen_at" ] = to_iso( now )
        record[ "expires_at" ] = to_iso( expires )

    try:
        store.update_value( BUCKET_SESSIONS , session.id , mutate )
    except Exception:  # noqa: BLE001 -- bookkeeping only, see above
        return False
    session.last_seen_at = now
    extended = expires > session.expires_at
    session.expires_at = expires
    return extended


def list_sessions( store: Store , user_id: int ) -> list[ Session ]:
    """One account's live sessions, newest first."""
    now = utc_now()
    found = []
    for key , record in store.all( BUCKET_SESSIONS ):
        if record[ "user_id" ] != user_id:
            continue
        session = Session.from_record( record )
        if now > session.expires_at:
            continue
        session.id = str( key )
        found.append( session )
    found.sort( key=lambda session: session.created_at , reverse=True )
    return found


def valid_session_label( label: object ) -> bool:
    """True for a label, or for nothing, which clears it."""
    return isinstance( label , str ) and len( label.strip() ) <= LABEL_MAX_CHARS


def label_session( store: Store , user_id: int , session_id: str , label: str , expect: str | None = None ) -> bool:
    """Name one of an account's own devices; an empty label clears the name.
    False when it has no such session, which covers another account's, as with
    revoke_session.

    expect, when given, is the label the caller believes is stored, as in
    users.rename_user: RenameConflictError if it is not."""
    found = False

    def mutate( record: Record ) -> None:
        nonlocal found
        if record[ "user_id" ] != user_id:
            return
        found = True
        current = record.get( "label" , "" )
        if expect is not None and current != expect.strip():
            raise RenameConflictError( current )
        if label.strip():
            record[ "label" ] = label.strip()
        else:
            record.pop( "label" , None )

    return store.update_value( BUCKET_SESSIONS , session_id , mutate ) is not None and found


def revoke_session( store: Store , user_id: int , session_id: str , actor_id: int | None = None ) -> bool:
    """End one of an account's sessions. False when it has no such session,
    which covers another account's: looking and deleting are one transaction,
    so nothing can change hands between them. actor_id, when given, is an
    admin ending someone else's session, held to users.may_act_on_tx: only the
    owner signs another admin out."""
    with store.transaction() as tx:
        may_act_on_id_tx( tx , actor_id , user_id )
        record = tx.get( BUCKET_SESSIONS , session_id )
        if record is None or record[ "user_id" ] != user_id:
            return False
        tx.delete( BUCKET_SESSIONS , session_id )
    return True


def revoke_other_sessions( store: Store , user_id: int , keep_id: str ) -> int:
    """End every live session an account has but one, and say how many. An
    expired one is left for the purge, so the count is what the person saw
    listed."""
    now = utc_now()

    def doomed( key: object , record: Record ) -> bool:
        return record[ "user_id" ] == user_id and key != keep_id and now <= from_iso( record[ "expires_at" ] )

    return store.delete_where( BUCKET_SESSIONS , doomed )


def destroy_session( store: Store , credential: str ) -> None:
    parts = split_credential( store , credential )
    if parts is not None:
        store.delete( BUCKET_SESSIONS , parts[ 0 ] )


def destroy_sessions_for_user( tx: Transaction , user_id: int ) -> int:
    """Delete every session an account holds, inside the caller's
    transaction. Deleting sessions is only ever half of a revocation, so this
    takes a transaction rather than opening one: set_user_disabled and
    revoke_all_credentials (app/models/credentials.py) run it together with
    the account change, and a login link redeemed at the same moment either
    lands before (and its session is deleted here) or after (and sees the
    change)."""
    return tx.delete_where( BUCKET_SESSIONS , lambda _key , record: record[ "user_id" ] == user_id )


def destroy_other_sessions_for_user( tx: Transaction , user_id: int , keep_id: str ) -> int:
    """destroy_sessions_for_user keeping one session: the one the account is
    using to make the change."""
    return tx.delete_where( BUCKET_SESSIONS , lambda key , record: record[ "user_id" ] == user_id and key != keep_id )


def purge_expired_sessions( store: Store ) -> int:
    """Part of the hourly purge job. Expired rows are already
    refused by load_session, so this is only housekeeping to stop the file
    growing without bound -- one transaction, for the same reason as above."""
    now = utc_now()
    return store.delete_where( BUCKET_SESSIONS , lambda _key , record: now > from_iso( record[ "expires_at" ] ) )
