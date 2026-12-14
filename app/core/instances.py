"""The one place that knows a server can host several instances of the app,
each a closed world with its own accounts and data that cannot tell any other
exists (spec 14-instances.md). Go twin: server/instances/instances.go.

The isolation is the layout, not a rule every query has to keep. Each
instance is its own database file, under its own root key, with its own
storage beside it:

    <app dir>/control.db               the owner, the registry, control keys
    <app dir>/instances/<iid>/app.db   one instance: today's database, unchanged
    <app dir>/instances/<iid>/storage  its files

A request is bound to exactly one of these, chosen by its credential
(app/core/security.py), and the handler only ever holds that one database. A
forgotten filter cannot leak, because nothing else is in the file; a database
handle mixed up with another fails to decrypt, because every instance seals
under its own root key (root).

Manager holds control.db, the registry, and a pool of instance databases.
Code borrows an instance's database with acquire and gives it back with the
release function, so an archived one is let go once nothing holds it and a
restore can wait for every borrower to leave.

Everything here is synchronous. Call it from a thread, never directly from an
async handler.
"""
from __future__ import annotations

import fcntl
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import asdict , dataclass , field , replace
from datetime import datetime , timedelta , timezone
from pathlib import Path
from typing import Any , Callable , Iterator
from contextlib import contextmanager

from app.core import config , db , encryption

log = logging.getLogger( __name__ )

# ControlScope names control.db in a credential: "c.<id>.<secret>".
CONTROL_SCOPE = "c"
CONTROL_FILE_NAME = "control.db"
DIR_NAME = "instances"

STATUS_ACTIVE = "active"
STATUS_ARCHIVED = "archived"
STATUS_OFFLINE = "offline"
# An archived instance whose files are gone. Its row stays, so its id is
# never reused and a restore answers instance_purged.
STATUS_PURGED = "purged"

# The randomness in an instance id: 9 bytes, 12 base64url characters, 72
# bits. Never sequential and never derived from a name, so one instance's id
# says nothing about any other (spec INST-4).
IID_BYTES = 9
IID_LENGTH = 12
NAME_MAX = 80

# Beside each instance's app.db. Every borrow holds it shared; a restore
# holds it exclusive. That is how a restore in another process (manage, which
# opens the files directly: this template has no control socket) waits for
# the server's requests inside the instance to finish, and how the server
# stops lending the database while the restore runs.
LOCK_FILE_NAME = "instance.lock"

META_LEGACY_INSTANCE = "legacy_instance"
META_LEGACY_CREDENTIALS = "legacy_credentials"
# When each two-part credential was last used, by day: "session:<id>",
# "key:<id>" or "link:<id>" -> "YYYY-MM-DD" (UTC).
META_LEGACY_USES = "legacy_uses"

# How far back the Instances screen counts legacy use (spec INST-16).
LEGACY_WINDOW_DAYS = 30
_LEGACY_DAY = "%Y-%m-%d"


def _legacy_clock() -> datetime:
    """The current time; tests swap this module attribute."""
    return datetime.now( timezone.utc )

_IID_SHAPE = re.compile( r"[A-Za-z0-9_-]{12}" )


class InstanceError( Exception ):
    """Base of the errors below; str() is the same text as Go's."""


class Unknown( InstanceError ):
    """An instance id that is not in the registry, or not active. Credential
    lookups turn it into the same answer as a wrong secret (spec INST-15);
    only the owner's own routes tell them apart."""

    def __init__( self ) -> None:
        super().__init__( "instances: no such instance" )


class Offline( InstanceError ):
    """An instance being restored (spec INST-38)."""

    def __init__( self ) -> None:
        super().__init__( "instances: this instance is being restored" )


class Purged( InstanceError ):
    def __init__( self ) -> None:
        super().__init__( "instances: this instance was deleted for good" )


class BadName( InstanceError ):
    def __init__( self ) -> None:
        super().__init__( "instances: a name is 1-80 characters" )


class NotArchived( InstanceError ):
    def __init__( self ) -> None:
        super().__init__( "instances: this instance is not archived" )


class NotActive( InstanceError ):
    def __init__( self ) -> None:
        super().__init__( "instances: this instance is not active" )


class Busy( InstanceError ):
    """An instance whose database is still borrowed when a restore stops
    waiting for it."""

    def __init__( self ) -> None:
        super().__init__( "instances: this instance is still busy; try again" )


@dataclass( frozen=True )
class Limits:
    """One instance's own caps. Zero means the server's default (config.yaml
    instances.default_*), which zero in turn means no limit."""

    max_accounts: int = 0
    storage_bytes: int = 0
    requests_per_minute: int = 0


@dataclass( frozen=True )
class AuthOverrides:
    """Tighten config.yaml for one instance and never loosen it (spec
    INST-32): each one only switches something off."""

    passwords_off: bool = False
    invite_links_off: bool = False
    api_keys_off: bool = False

    def to_record( self ) -> dict[ str , bool ]:
        # Go marshals these with omitempty: only the ones switched on.
        return { name: True for name , on in asdict( self ).items() if on }


@dataclass( frozen=True )
class Instance:
    """One registry row."""

    iid: str
    name: str
    status: str
    created_at: datetime
    archived_at: datetime | None = None
    limits: Limits = field( default_factory=Limits )
    auth_overrides: AuthOverrides = field( default_factory=AuthOverrides )

    @property
    def active( self ) -> bool:
        return self.status == STATUS_ACTIVE

    def effective( self , defaults: Any ) -> Limits:
        """The instance's limits with each zero filled from the container's
        defaults (config instances.default_*). Zero there too is no limit."""
        return Limits(
            max_accounts=self.limits.max_accounts or defaults.default_max_accounts ,
            storage_bytes=self.limits.storage_bytes or defaults.default_storage_bytes ,
            requests_per_minute=self.limits.requests_per_minute or defaults.default_requests_per_minute ,
        )

    def to_record( self ) -> dict[ str , Any ]:
        """The row as stored and as the owner routes answer it, field for
        field as Go's json tags."""
        return {
            "iid": self.iid ,
            "name": self.name ,
            "status": self.status ,
            "created_at": _stamp( self.created_at ) ,
            "archived_at": _stamp( self.archived_at ) if self.archived_at else None ,
            "limits": asdict( self.limits ) ,
            "auth_overrides": self.auth_overrides.to_record() ,
        }

    @classmethod
    def from_record( cls , record: dict[ str , Any ] ) -> "Instance":
        limits = record.get( "limits" ) or {}
        overrides = record.get( "auth_overrides" ) or {}
        return cls(
            iid=record[ "iid" ] ,
            name=record.get( "name" , "" ) ,
            status=record.get( "status" , STATUS_ACTIVE ) ,
            created_at=_parse( record.get( "created_at" ) ) or datetime.now( timezone.utc ) ,
            archived_at=_parse( record.get( "archived_at" ) ) ,
            limits=Limits(
                max_accounts=int( limits.get( "max_accounts" , 0 ) ) ,
                storage_bytes=int( limits.get( "storage_bytes" , 0 ) ) ,
                requests_per_minute=int( limits.get( "requests_per_minute" , 0 ) ) ,
            ) ,
            auth_overrides=AuthOverrides(
                passwords_off=bool( overrides.get( "passwords_off" , False ) ) ,
                invite_links_off=bool( overrides.get( "invite_links_off" , False ) ) ,
                api_keys_off=bool( overrides.get( "api_keys_off" , False ) ) ,
            ) ,
        )


def _stamp( moment: datetime ) -> str:
    """RFC 3339 in UTC, as Go's time.Time marshals."""
    return moment.astimezone( timezone.utc ).isoformat().replace( "+00:00" , "Z" )


def _parse( value: Any ) -> datetime | None:
    if not value:
        return None
    text = str( value )
    if text.endswith( "Z" ):
        text = text[ :-1 ] + "+00:00"
    return datetime.fromisoformat( text )


def root( secret_key: str , iid: str ) -> str:
    """An instance's root key: a subkey of secret.key that is itself a key,
    from which everything the instance seals derives (spec INST-11)."""
    return encryption.subkey( secret_key , "instance:" + iid )


def new_iid() -> str:
    return encryption.url_token( IID_BYTES )


def valid_iid( value: object ) -> bool:
    """True for something shaped like an instance id. It says nothing about
    whether that instance exists."""
    return isinstance( value , str ) and _IID_SHAPE.fullmatch( value ) is not None


def instance_dir( app_dir: Path , iid: str ) -> Path:
    return Path( app_dir ) / DIR_NAME / iid


def database_path( app_dir: Path , iid: str ) -> Path:
    return instance_dir( app_dir , iid ) / config.DATABASE_FILE_NAME


def storage_dir( app_dir: Path , iid: str ) -> Path:
    return instance_dir( app_dir , iid ) / config.STORAGE_DIR_NAME


def control_path( app_dir: Path ) -> Path:
    return Path( app_dir ) / CONTROL_FILE_NAME


def _exists( path: Path ) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _clean_name( name: object ) -> str:
    cleaned = name.strip() if isinstance( name , str ) else ""
    if cleaned == "" or len( cleaned ) > NAME_MAX:
        raise BadName()
    return cleaned


def _scoped( store: db.Store , scope: str , legacy: bool = False ) -> db.Store:
    store.scope = scope
    store.legacy = legacy
    return store


def _lock_path( app_dir: Path , iid: str ) -> Path:
    return instance_dir( app_dir , iid ) / LOCK_FILE_NAME


def _lock_shared( app_dir: Path , iid: str ) -> int:
    """The shared lock one borrow holds, as an open file descriptor. A restore
    holding it exclusive means the instance is offline."""
    fd = os.open( _lock_path( app_dir , iid ) , os.O_RDWR | os.O_CREAT , 0o600 )
    try:
        fcntl.flock( fd , fcntl.LOCK_SH | fcntl.LOCK_NB )
    except BlockingIOError:
        os.close( fd )
        raise Offline() from None
    except BaseException:
        os.close( fd )
        raise
    return fd


class _Open:
    __slots__ = ( "store" , "refs" , "used" )

    def __init__( self , store: db.Store ) -> None:
        self.store = store
        self.refs = 0
        self.used = time.monotonic()


class Manager:
    """control.db, the registry, and the borrowed instance databases."""

    def __init__( self , app_dir: Path , secret_key: str , encrypt_at_rest: bool , max_open: int , control: db.Store ) -> None:
        self.app_dir = Path( app_dir )
        self._secret_key = secret_key
        self._encrypt = encrypt_at_rest
        self._max_open = max( max_open , 1 )
        self.control = _scoped( control , CONTROL_SCOPE )
        self._lock = threading.Lock()
        self._registry: dict[ str , Instance ] = {}
        self._open: dict[ str , _Open ] = {}
        self._legacy_iid = ""
        self._legacy_on = False
        # META_LEGACY_USES in memory. _uses_lock keeps its writes to control.db
        # in order, so an older copy never lands over a newer one.
        self._legacy_uses: dict[ str , str ] = {}
        self._uses_lock = threading.Lock()
        self._closed = False
        self._load()

    # -- opening -------------------------------------------------------------

    @classmethod
    def open( cls , cfg: config.Config , server_lock_path: Path | None = None ) -> "Manager":
        """Open control.db and load the registry. A server from before
        instances -- an app.db and no control.db -- is moved first
        (app/core/instances_migrate.py). A server with neither starts empty:
        bootstrap makes the owner and the first instance.

        server_lock_path is for a caller that is not the server (manage): as
        with db.open_store, it stops that caller moving or migrating a
        database under a running server."""
        path = control_path( cfg.app_dir )
        if not _exists( path ) and _exists( cfg.database_path ):
            from app.core import instances_migrate

            instances_migrate.move_legacy( cfg , dry_run=False , server_lock_path=server_lock_path )
        control = db.open_store( path , cfg.secret_key , cfg.encrypt_at_rest , server_lock_path , migrations=db.CONTROL_MIGRATIONS )
        return cls( cfg.app_dir , cfg.secret_key , cfg.encrypt_at_rest , cfg.instances.max_open , control )

    def _load( self ) -> None:
        for _key , record in self.control.all( db.BUCKET_INSTANCES ):
            instance = Instance.from_record( record )
            self._registry[ instance.iid ] = instance
        legacy = self.control.get( db.BUCKET_META , META_LEGACY_INSTANCE ) or {}
        legacy_on = self.control.get( db.BUCKET_META , META_LEGACY_CREDENTIALS ) or {}
        self._legacy_iid = str( legacy.get( "value" , "" ) )
        self._legacy_on = bool( legacy_on.get( "value" , False ) ) and self._legacy_iid != ""
        uses = ( self.control.get( db.BUCKET_META , META_LEGACY_USES ) or {} ).get( "value" ) or {}
        if self._legacy_on:
            self._legacy_uses = { str( key ): str( day ) for key , day in uses.items() }

    # -- reading the registry -----------------------------------------------

    def get( self , iid: str ) -> Instance | None:
        """One registry row, of any status."""
        with self._lock:
            return self._registry.get( iid )

    def list( self ) -> list[ Instance ]:
        """Every registry row, oldest first."""
        with self._lock:
            rows = list( self._registry.values() )
        return sorted( rows , key=lambda row: ( row.created_at , row.iid ) )

    def active( self ) -> list[ Instance ]:
        return [ row for row in self.list() if row.active ]

    def only( self ) -> str | None:
        """The one active instance when there is exactly one, for the places a
        server with a single instance behaves as it did before instances."""
        rows = self.active()
        return rows[ 0 ].iid if len( rows ) == 1 else None

    def legacy( self ) -> tuple[ str , bool ]:
        """The instance two-part credentials resolve in, and whether they
        still do (spec INST-16)."""
        with self._lock:
            return self._legacy_iid , self._legacy_on

    def end_legacy( self ) -> None:
        """Stop two-part credentials resolving, for good."""
        self.control.put( db.BUCKET_META , META_LEGACY_CREDENTIALS , { "value": False } )
        with self._lock:
            self._legacy_on = False
            self._legacy_uses = {}
            held = self._open.get( self._legacy_iid )
            if held is not None:
                held.store.legacy = False
        self.control.delete( db.BUCKET_META , META_LEGACY_USES )

    def note_legacy_use( self , kind: str , id: str ) -> None:
        """Record that a two-part credential just resolved: kind is "session",
        "key" or "link", id its record id. control.db is written at most once
        per credential per day, and drops days past the window as it goes. A
        failed write only loses the count, never the request, so it is not
        raised."""
        today = _legacy_clock().strftime( _LEGACY_DAY )
        key = f"{kind}:{id}"
        with self._lock:
            if not self._legacy_on or self._legacy_uses.get( key ) == today:
                return
            self._legacy_uses[ key ] = today
        with self._uses_lock:
            cutoff = ( _legacy_clock() - timedelta( days=LEGACY_WINDOW_DAYS ) ).strftime( _LEGACY_DAY )
            with self._lock:
                self._legacy_uses = { use_key: day for use_key , day in self._legacy_uses.items() if day >= cutoff }
                snapshot = dict( self._legacy_uses )
                on = self._legacy_on
            if not on:
                return
            try:
                self.control.put( db.BUCKET_META , META_LEGACY_USES , { "value": snapshot } )
            except Exception:  # noqa: BLE001 -- see above
                log.warning( "could not save the legacy credential use count" , exc_info=True )

    def legacy_used( self ) -> int:
        """How many two-part credentials were used in the last
        LEGACY_WINDOW_DAYS days (spec INST-16)."""
        cutoff = ( _legacy_clock() - timedelta( days=LEGACY_WINDOW_DAYS ) ).strftime( _LEGACY_DAY )
        with self._lock:
            return sum( 1 for day in self._legacy_uses.values() if day >= cutoff )

    # -- borrowing -------------------------------------------------------------

    def acquire( self , iid: str ) -> tuple[ db.Store , Callable[ [] , None ] ]:
        """Borrow an active instance's database. The release function gives it
        back; extra calls do nothing. An instance that is unknown or archived
        raises Unknown, one being restored Offline.

        The row is read again from control.db first: manage changes it from
        another process (archive, restore-instance), and the server must see
        that at once, not at its next start."""
        instance = self.refresh( iid )
        if self._closed or instance is None:
            raise Unknown()
        if instance.status == STATUS_OFFLINE:
            raise Offline()
        if not instance.active:
            raise Unknown()
        lock = _lock_shared( self.app_dir , iid )
        try:
            with self._lock:
                held = self._open.get( iid )
                if held is None:
                    self._evict_locked()
                    path = database_path( self.app_dir , iid )
                    if not _exists( path ):
                        # The registry says active but the file is gone:
                        # refuse, never create an empty database in its place.
                        raise RuntimeError( f"instances: the database of instance {iid} is missing at {path}" )
                    store = db.open_store( path , root( self._secret_key , iid ) , self._encrypt )
                    held = _Open( _scoped( store , iid , self._legacy_on and iid == self._legacy_iid ) )
                    self._open[ iid ] = held
                held.refs += 1
                held.used = time.monotonic()
                store = held.store
        except BaseException:
            os.close( lock )
            raise
        done = threading.Event()

        def release() -> None:
            if not done.is_set():
                done.set()
                os.close( lock )
                self._release( iid , held )

        return store , release

    def refresh( self , iid: str ) -> Instance | None:
        """One row, read from control.db and swapped into memory."""
        record = self.control.get( db.BUCKET_INSTANCES , iid )
        if record is None:
            with self._lock:
                self._registry.pop( iid , None )
            return None
        instance = Instance.from_record( record )
        self._swap( instance )
        return instance

    def reload( self ) -> None:
        """Read the whole registry again from control.db, for list screens
        after manage may have changed it."""
        fresh = { row.iid: row for row in ( Instance.from_record( record ) for _key , record in self.control.all( db.BUCKET_INSTANCES ) ) }
        with self._lock:
            self._registry = fresh

    @contextmanager
    def borrow( self , iid: str ) -> Iterator[ db.Store ]:
        """acquire as a with block."""
        store , release = self.acquire( iid )
        try:
            yield store
        finally:
            release()

    def _release( self , iid: str , held: _Open ) -> None:
        with self._lock:
            held.refs -= 1
            held.used = time.monotonic()
            instance = self._registry.get( iid )
            if held.refs == 0 and ( instance is None or not instance.active or self._closed ):
                self._drop_locked( iid )

    def _evict_locked( self ) -> None:
        """Let go of the longest-idle database nothing holds, when the pool is
        full. With every one in use it opens past the cap rather than wait: a
        request is never refused for it."""
        if len( self._open ) < self._max_open:
            return
        idle = [ ( held.used , iid ) for iid , held in self._open.items() if held.refs == 0 ]
        if idle:
            self._drop_locked( min( idle )[ 1 ] )

    def _drop_locked( self , iid: str ) -> None:
        # The Python Store opens a connection per operation, so there is
        # nothing to close: forgetting it is enough.
        self._open.pop( iid , None )

    # -- changing the registry -------------------------------------------------

    def create( self , name: str ) -> Instance:
        """Make an instance: its directory, its database with its owner seat,
        and its registry row, in that order, so a row never names an instance
        that is not there (spec INST-35). The caller hands out the first
        instance admin's way in."""
        from app.models import users

        cleaned = _clean_name( name )
        iid = ""
        while iid == "" or iid == CONTROL_SCOPE:
            candidate = new_iid()
            if self.get( candidate ) is None:
                iid = candidate
        path = database_path( self.app_dir , iid )
        try:
            path.parent.mkdir( mode=0o700 , parents=True , exist_ok=True )
            store = _scoped( db.open_store( path , root( self._secret_key , iid ) , self._encrypt ) , iid )
            users.ensure_seat( store )
            instance = Instance( iid=iid , name=cleaned , status=STATUS_ACTIVE , created_at=datetime.now( timezone.utc ) )
            self._put( instance )
        except BaseException:
            shutil.rmtree( instance_dir( self.app_dir , iid ) , ignore_errors=True )
            raise
        return instance

    def _put( self , instance: Instance ) -> None:
        """Write a registry row and then swap it into memory."""
        self.control.put( db.BUCKET_INSTANCES , instance.iid , instance.to_record() )
        self._swap( instance )

    def _swap( self , instance: Instance ) -> None:
        with self._lock:
            self._registry[ instance.iid ] = instance
            held = self._open.get( instance.iid )
            if held is not None and held.refs == 0 and not instance.active:
                self._drop_locked( instance.iid )

    def _change( self , iid: str , mutate: Callable[ [ Instance ] , Instance ] ) -> Instance:
        """Read a row, let mutate return its new form, and write it back in
        one control.db transaction. A missing row is Unknown."""
        result: list[ Instance ] = []

        def apply( record: dict[ str , Any ] ) -> None:
            changed = mutate( Instance.from_record( record ) )
            record.clear()
            record.update( changed.to_record() )
            result.append( changed )

        if self.control.update_value( db.BUCKET_INSTANCES , iid , apply ) is None:
            raise Unknown()
        self._swap( result[ 0 ] )
        return result[ 0 ]

    def rename( self , iid: str , name: str ) -> None:
        cleaned = _clean_name( name )

        def mutate( row: Instance ) -> Instance:
            if row.status == STATUS_PURGED:
                raise Purged()
            return replace( row , name=cleaned )

        self._change( iid , mutate )

    def archive( self , iid: str ) -> None:
        """Shut an instance: every credential in it stops at once, because the
        registry no longer calls it active, and its jobs stop. Its files stay
        until purge_archived."""

        def mutate( row: Instance ) -> Instance:
            if row.status == STATUS_PURGED:
                raise Purged()
            if row.status == STATUS_ARCHIVED:
                return row
            return replace( row , status=STATUS_ARCHIVED , archived_at=datetime.now( timezone.utc ) )

        self._change( iid , mutate )

    def restore( self , iid: str ) -> None:
        """Bring an archived instance back, unchanged."""

        def mutate( row: Instance ) -> Instance:
            if row.status == STATUS_PURGED:
                raise Purged()
            if row.status != STATUS_ARCHIVED:
                raise NotArchived()
            return replace( row , status=STATUS_ACTIVE , archived_at=None )

        self._change( iid , mutate )

    def set_offline( self , iid: str , offline: bool ) -> None:
        """Take an active instance offline for a restore, or bring it back
        (spec INST-38)."""

        def mutate( row: Instance ) -> Instance:
            if offline and row.status == STATUS_ACTIVE:
                return replace( row , status=STATUS_OFFLINE )
            if not offline and row.status == STATUS_OFFLINE:
                return replace( row , status=STATUS_ACTIVE )
            if row.status == STATUS_PURGED:
                raise Purged()
            return row

        self._change( iid , mutate )

    def take_offline( self , iid: str , wait_seconds: float ) -> Callable[ [] , None ]:
        """Take an active instance offline for a restore (spec INST-38) and
        wait, up to wait_seconds, for every borrowed copy of its database to be
        given back. From then on nothing opens it: acquire raises Offline. The
        returned function brings it online again; call it exactly once (extra
        calls do nothing). When the database is still borrowed at the end of
        the wait, the instance is brought back at once and Busy is raised."""

        def mutate( row: Instance ) -> Instance:
            if row.status == STATUS_ACTIVE:
                return replace( row , status=STATUS_OFFLINE )
            if row.status == STATUS_PURGED:
                raise Purged()
            if row.status == STATUS_OFFLINE:
                raise Offline()
            raise NotActive()

        self._change( iid , mutate )
        lock = os.open( _lock_path( self.app_dir , iid ) , os.O_RDWR | os.O_CREAT , 0o600 )
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock( lock , fcntl.LOCK_EX | fcntl.LOCK_NB )
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close( lock )
                    self.set_offline( iid , False )
                    raise Busy() from None
                time.sleep( 0.02 )
        with self._lock:
            self._drop_locked( iid )
        done = threading.Event()

        def back() -> None:
            if not done.is_set():
                done.set()
                try:
                    self.set_offline( iid , False )
                finally:
                    os.close( lock )

        return back

    def set_limits( self , iid: str , limits: Limits ) -> None:
        if limits.max_accounts < 0 or limits.storage_bytes < 0 or limits.requests_per_minute < 0:
            raise ValueError( "instances: limits are 0 or more" )
        self._change( iid , lambda row: replace( row , limits=limits ) )

    def set_auth_overrides( self , iid: str , overrides: AuthOverrides ) -> None:
        self._change( iid , lambda row: replace( row , auth_overrides=overrides ) )

    # -- every instance --------------------------------------------------------

    def each( self , visit: Callable[ [ Instance , db.Store ] , None ] ) -> dict[ str , BaseException ]:
        """Run visit once for every active instance, with its database,
        borrowing and returning each in turn (spec INST-9). An exception in
        one is caught and reported, and the others still run."""
        failures: dict[ str , BaseException ] = {}
        for instance in self.active():
            try:
                with self.borrow( instance.iid ) as store:
                    visit( instance , store )
            except Exception as error:  # noqa: BLE001 - one instance must not stop the others
                failures[ instance.iid ] = error
        return failures

    def each_scope( self , visit: Callable[ [ str , db.Store ] , None ] ) -> dict[ str , BaseException ]:
        """each with control.db first, as scope "c": for work every database
        needs, such as housekeeping and webhook delivery (spec INST-9).
        failures is keyed by scope."""
        failures: dict[ str , BaseException ] = {}
        try:
            visit( CONTROL_SCOPE , self.control )
        except Exception as error:  # noqa: BLE001
            failures[ CONTROL_SCOPE ] = error
        failures.update( self.each( lambda instance , store: visit( instance.iid , store ) ) )
        return failures

    def purge_archived( self , now: datetime , after_seconds: float ) -> list[ str ]:
        """Delete the files of every instance archived for longer than
        after_seconds, and mark it purged. Its row stays. Errors are raised
        together at the end, after the others were tried."""
        purged: list[ str ] = []
        errors: list[ BaseException ] = []
        for instance in self.list():
            if instance.status != STATUS_ARCHIVED or instance.archived_at is None:
                continue
            if ( now - instance.archived_at ).total_seconds() < after_seconds:
                continue
            with self._lock:
                held = self._open.get( instance.iid )
                if held is not None and held.refs > 0:
                    continue
                self._drop_locked( instance.iid )
            try:
                shutil.rmtree( instance_dir( self.app_dir , instance.iid ) )
            except FileNotFoundError:
                pass
            except OSError as error:
                errors.append( error )
                continue
            try:
                self._change( instance.iid , lambda row: replace( row , status=STATUS_PURGED ) )
            except Exception as error:  # noqa: BLE001
                errors.append( error )
                continue
            purged.append( instance.iid )
        if errors:
            raise ExceptionGroup( "instances: purging archived instances" , errors )
        return purged

    def snapshot( self , iid: str , path: Path ) -> None:
        """Write a consistent copy of an instance's database to path, for a
        backup. An instance that is not active is copied while the pool is
        held, so nothing opens it meanwhile. A purged one raises Purged."""
        instance = self.get( iid )
        if instance is None:
            raise Unknown()
        if instance.status == STATUS_PURGED:
            raise Purged()
        if instance.active:
            with self.borrow( iid ) as store:
                store.snapshot( path )
            return
        with self._lock:
            held = self._open.get( iid )
            if held is not None:
                held.store.snapshot( path )
            else:
                db.Store( database_path( self.app_dir , iid ) , root( self._secret_key , iid ) , self._encrypt ).snapshot( path )

    def close( self ) -> None:
        """Stop lending. Databases still borrowed are let go when given back."""
        with self._lock:
            self._closed = True
            for iid in [ iid for iid , held in self._open.items() if held.refs == 0 ]:
                self._drop_locked( iid )
