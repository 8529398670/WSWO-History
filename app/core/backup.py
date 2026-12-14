"""One file that holds a whole deployment's data, made while the server runs,
and putting one back. server/backup/backup.go is the same thing for the Go
template.

A backup is a .tar.gz holding (format 2, spec INST-36):

    manifest.json                 when it was made, which key reads it, and the instance ids
    control.db                    the owner and the instance registry
    instances/<iid>/app.db        each instance's database, a consistent copy (VACUUM INTO)
    instances/<iid>/storage/      each instance's files
    config.yaml                   this deployment's settings
    secret.key                    only with --include-key

Each database is copied on its own, so each is consistent; two instances are
not copied at the same instant, which nothing needs, since no record refers
across them.

A format 1 backup, from before instances, holds app.db and storage/ at the
top. Restoring one puts them back where a server from before instances kept
them, and the next start moves them into an instance (INST-40).

The activity log is left out: it can be far larger than everything else, and
losing it loses history rather than data.

secret.key stays out by default, so that a leaked backup cannot be read. The
manifest carries the key's fingerprint instead, which is what lets a restore
say "this needs a different key" before it touches anything. Keeping a copy of
the key is the operator's job, and every backup says so.

Restoring a backup made under another key -- from before a rotation, or from
another machine -- moves the restored data onto the key in use now, so
secret.key itself is never rewritten here. That matters in the container,
where it is mounted read-only.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import posixpath
import shutil
import sqlite3
import tarfile
import tempfile
import time
from dataclasses import asdict , dataclass , field
from datetime import datetime , timedelta , timezone
from pathlib import Path
from typing import IO , Any , Callable

from app.core import config , config_secret , db , encryption , instances , server_lock
from app.models import sealed

# Goes up when an older restore could no longer read a backup correctly.
FORMAT_VERSION = 2

MANIFEST_NAME = "manifest.json"
DATABASE_NAME = config.DATABASE_FILE_NAME
CONTROL_NAME = instances.CONTROL_FILE_NAME
INSTANCES_NAME = instances.DIR_NAME
CONFIG_NAME = config.CONFIG_FILE_NAME
KEY_NAME = config.SECRET_FILE_NAME
STORAGE_NAME = config.STORAGE_DIR_NAME

# Scheduled backups are the only ones prune may delete, and the prefix is how
# it tells: one made by hand stays until someone removes it.
AUTO_PREFIX = "auto-"
MANUAL_PREFIX = "backup-"
SUFFIX = ".tar.gz"
STAMP_FORMAT = "%Y%m%d-%H%M%S"

# A scheduled backup is due this much before its interval is up, so the hourly
# job's drift cannot push a daily backup back by a whole hour.
DUE_SLACK = timedelta( minutes=5 )

# How old a temporary file has to be before it counts as left behind by a
# crash, rather than belonging to a backup still running.
STALE_AFTER_SECONDS = 24 * 60 * 60

# Here so a test can make two backups with different names.
now: Callable[ [] , datetime ] = lambda: datetime.now( timezone.utc )


class BackupError( Exception ):
    """A backup that cannot be made or restored. The message says why."""


class ServerRunningError( BackupError ):
    def __init__( self ) -> None:
        super().__init__( "the server is running -- stop it first, restore replaces the database under it" )


@dataclass
class Manifest:
    format: int
    app: str
    created_at: str
    encrypt_at_rest: bool
    key_fingerprint: str
    contains_key: bool
    schema_version: int = 0
    # Every instance id in the backup (format 2).
    instances: list[ str ] = field( default_factory=list )

    def to_record( self ) -> dict[ str , Any ]:
        """The manifest as written: Go leaves "instances" out when empty."""
        record = asdict( self )
        if not record[ "instances" ]:
            del record[ "instances" ]
        return record


@dataclass
class Result:
    path: Path
    size: int
    manifest: Manifest


@dataclass
class RestoreResult:
    manifest: Manifest
    rekeyed: bool = False
    saved_database: Path | None = None
    saved_storage: Path | None = None
    saved_config: Path | None = None
    # Where the instances folder that was there went (format 2).
    saved_instances: Path | None = None


def create( manager: instances.Manager , cfg: config.Config , out: str = "" , include_key: bool = False , auto: bool = False ) -> Result:
    """Write a backup. out is a file to write or an existing folder to write
    into; empty means the backups folder. Nothing appears at the final path
    until the whole file is written and on disk, so a backup that fails half
    way leaves nothing that looks like a backup."""
    created = now()
    target = _target_path( cfg , out , auto , created )
    directory = target.parent
    directory.mkdir( mode=0o700 , parents=True , exist_ok=True )
    if target.exists():
        raise BackupError( f"{target} already exists" )

    token = encryption.random_hex( 12 )
    snapshot = directory / f".snapshot-{token}"
    partial = directory / f".backup-{token}"
    snapshot.mkdir( mode=0o700 )
    try:
        # manage may have changed the registry since this manager read it.
        manager.reload()
        try:
            manager.control.snapshot( snapshot / CONTROL_NAME )
        except sqlite3.Error as error:
            raise BackupError( f"could not copy control.db: {error}" ) from None
        ids: list[ str ] = []
        for instance in manager.list():
            if instance.status == instances.STATUS_PURGED:
                continue
            copy = snapshot / instance.iid / DATABASE_NAME
            copy.parent.mkdir( mode=0o700 )
            try:
                manager.snapshot( instance.iid , copy )
            except ( sqlite3.Error , OSError , RuntimeError , instances.InstanceError ) as error:
                raise BackupError( f"could not copy instance {instance.iid}: {error}" ) from None
            ids.append( instance.iid )
        manifest = Manifest(
            format=FORMAT_VERSION ,
            app=cfg.project_name ,
            created_at=created.isoformat() ,
            encrypt_at_rest=cfg.encrypt_at_rest ,
            key_fingerprint=encryption.key_fingerprint( cfg.secret_key ) ,
            contains_key=include_key ,
            schema_version=manager.control.schema_version() ,
            instances=ids ,
        )
        _write_archive( partial , snapshot , cfg , manifest )
        os.replace( partial , target )
    finally:
        shutil.rmtree( snapshot , ignore_errors=True )
        partial.unlink( missing_ok=True )
    return Result( path=target , size=target.stat().st_size , manifest=manifest )


def _target_path( cfg: config.Config , out: str , auto: bool , created: datetime ) -> Path:
    name = f"{AUTO_PREFIX if auto else MANUAL_PREFIX}{created.strftime(STAMP_FORMAT)}{SUFFIX}"
    if not out:
        return cfg.backups.dir / name
    target = Path( out ).absolute()
    return target / name if target.is_dir() else target


def _write_archive( destination: Path , snapshot: Path , cfg: config.Config , manifest: Manifest ) -> None:
    descriptor = os.open( destination , os.O_WRONLY | os.O_CREAT | os.O_EXCL , 0o600 )
    with os.fdopen( descriptor , "wb" ) as output:
        with gzip.GzipFile( fileobj=output , mode="wb" , compresslevel=1 ) as zipped:
            with tarfile.open( fileobj=zipped , mode="w" ) as archive:
                _add_bytes( archive , MANIFEST_NAME , json.dumps( manifest.to_record() , indent=2 ).encode( "utf-8" ) )
                _add_file( archive , CONTROL_NAME , snapshot / CONTROL_NAME )
                for iid in manifest.instances:
                    member = f"{INSTANCES_NAME}/{iid}"
                    _add_file( archive , f"{member}/{DATABASE_NAME}" , snapshot / iid / DATABASE_NAME )
                    _add_storage( archive , instances.storage_dir( cfg.app_dir , iid ) , f"{member}/{STORAGE_NAME}" )
                _add_bytes( archive , CONFIG_NAME , Path( cfg.config_file ).read_bytes() )
                if manifest.contains_key:
                    _add_bytes( archive , KEY_NAME , ( cfg.secret_key + "\n" ).encode( "utf-8" ) )
        output.flush()
        os.fsync( output.fileno() )


def _member( name: str , size: int = 0 , mtime: float | None = None , directory: bool = False ) -> tarfile.TarInfo:
    info = tarfile.TarInfo( name )
    info.size = size
    info.mtime = time.time() if mtime is None else mtime
    info.mode = 0o700 if directory else 0o600
    info.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
    return info


def _add_bytes( archive: tarfile.TarFile , name: str , body: bytes ) -> None:
    archive.addfile( _member( name , len( body ) ) , io.BytesIO( body ) )


def _add_file( archive: tarfile.TarFile , name: str , source: Path ) -> None:
    """Copy a file into the archive at the size it had when opened. A file
    that shrinks while it is read fails the backup rather than ending up in it
    cut short, and one that grows is taken as far as that size."""
    with open( source , "rb" ) as handle:
        info = os.fstat( handle.fileno() )
        try:
            archive.addfile( _member( name , info.st_size , info.st_mtime ) , handle )
        except OSError as error:
            raise BackupError( f"{source} changed while it was being read: {error}" ) from None


def _add_storage( archive: tarfile.TarFile , root: Path , prefix: str = STORAGE_NAME ) -> None:
    """Walk an instance's files into the archive under prefix. Only files and
    folders go in: a symlink could point anywhere, and following one would put
    something in the backup nobody asked for. Storage is copied as it stands,
    not at the database's moment, so a file written during a backup may or may
    not be in it."""
    if not root.is_dir():
        return
    archive.addfile( _member( prefix , directory=True ) )
    for folder , folders , files in os.walk( root ):
        relative = Path( folder ).relative_to( root )
        for name in sorted( folders ):
            if not ( Path( folder ) / name ).is_symlink():
                archive.addfile( _member( ( Path( prefix ) / relative / name ).as_posix() , directory=True ) )
        for name in sorted( files ):
            source = Path( folder ) / name
            if source.is_symlink() or not source.is_file():
                continue
            if name.endswith(SQLITE_SIDE_FILES):
                continue  # Folded into the .db's snapshot below.
            member = (Path(prefix) / relative / name).as_posix()
            try:
                if name.endswith(".db"):
                    _add_sqlite(archive, member, source, root.parent)
                else:
                    _add_file(archive, member, source)
            except FileNotFoundError:
                pass  # Deleted during the walk: simply not in this backup.


# A SQLite database in storage (the play history) may be mid-write, with part
# of it in its -wal file. Copying the files would catch it half done, so it is
# copied with SQLite's own backup API into one consistent file instead.
SQLITE_SIDE_FILES = (".db-wal", ".db-shm", ".db-journal")


def _add_sqlite(archive: tarfile.TarFile, name: str, source: Path, scratch_dir: Path | None = None) -> None:
    # The snapshot is made on the data disk (scratch_dir, outside the storage
    # being walked): the container's /tmp is a small tmpfs the play history
    # does not fit in.
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=scratch_dir) as scratch:
        copy = Path(scratch) / "snapshot.db"
        reader = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=15)
        try:
            writer = sqlite3.connect(copy)
            try:
                reader.backup(writer)
            finally:
                writer.close()
        finally:
            reader.close()
        _add_file(archive, name, copy)


# ---------------------------------------------------------------------------
# scheduled backups
# ---------------------------------------------------------------------------


def run_scheduled( manager: instances.Manager , cfg: config.Config ) -> tuple[ Result | None , int ]:
    """The hourly job's part: make a backup if one is on and due, then drop
    the oldest beyond backups.keep. The first value is None when nothing was
    due."""
    if not cfg.backups.enabled or not _due( cfg.backups , now() ):
        return None , 0
    made = create( manager , cfg , auto=True )
    return made , prune( cfg.backups )


def _auto_backups( directory: Path ) -> list[ str ]:
    """Scheduled backups, newest first. The stamp in the name sorts by time,
    and survives being copied, which a file's mtime does not."""
    try:
        names = os.listdir( directory )
    except OSError:
        return []
    return sorted( ( name for name in names if name.startswith( AUTO_PREFIX ) and name.endswith( SUFFIX ) ) , reverse=True )


def _due( settings: config.BackupsConfig , at: datetime ) -> bool:
    names = _auto_backups( settings.dir )
    if not names:
        return True
    stamp = names[ 0 ].removeprefix( AUTO_PREFIX ).removesuffix( SUFFIX )
    try:
        newest = datetime.strptime( stamp , STAMP_FORMAT ).replace( tzinfo=timezone.utc )
    except ValueError:
        return True
    return at - newest >= timedelta( hours=settings.interval_hours ) - DUE_SLACK


def prune( settings: config.BackupsConfig ) -> int:
    """Remove scheduled backups beyond keep, oldest first, and any temporary
    file a crash left behind. Backups made by hand are never touched."""
    doomed = _auto_backups( settings.dir )[ settings.keep: ]
    for name in doomed:
        ( settings.dir / name ).unlink()
    try:
        entries = list( os.scandir( settings.dir ) )
    except OSError:
        return len( doomed )
    for entry in entries:
        if entry.name.startswith( ( ".backup-" , ".snapshot-" ) ) and now().timestamp() - entry.stat().st_mtime > STALE_AFTER_SECONDS:
            if entry.is_dir( follow_symlinks=False ):
                shutil.rmtree( entry.path , ignore_errors=True )
            else:
                os.unlink( entry.path )
    return len( doomed )


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------


def restore( cfg: config.Config , source: str , key_file: str = "" ) -> RestoreResult:
    """Replace the databases and storage with a backup's. It needs the server
    stopped, and does everything that can fail in a staging folder first: the
    backup is unpacked, its key found, and every record decoded before
    anything in place is touched. What was there is kept beside it, so a
    restore can itself be undone by hand.

    config.yaml is not replaced. Settings belong to the deployment, and the
    container's copy is a mounted file; the backup's copy is left beside the
    database to compare. key_file is a key that reads the backup, for one made
    under a key this deployment no longer uses.

    A backup from an older schema needs nothing here: the next start migrates
    it like any other older database. One from a newer schema is refused."""
    _ensure_stopped( cfg )
    staging = Path( tempfile.mkdtemp( prefix=".restore-" , dir=cfg.app_dir ) )
    try:
        _unpack( Path( source ) , staging )
        manifest = _read_manifest( staging )
        result = RestoreResult( manifest=manifest )
        if manifest.encrypt_at_rest != cfg.encrypt_at_rest:
            raise BackupError(
                f"this backup has encrypt_at_rest {manifest.encrypt_at_rest} and config.yaml says "
                f"{cfg.encrypt_at_rest} -- set server.encrypt_at_rest to match it first"
            )
        source_key = _find_key( manifest , staging , cfg , key_file )
        try:
            if manifest.format >= 2:
                _rekey_instances( cfg , manifest , staging , source_key , result )
            else:
                _rekey_legacy( cfg , staging , source_key , result )
        except ( db.DecodeError , encryption.CipherTextError , sqlite3.Error ) as error:
            raise BackupError( f"this backup does not read back, nothing was changed: {error}" ) from None
        # Again, because unpacking a big backup takes long enough for a
        # server to have been started in the meantime.
        _ensure_stopped( cfg )
        stamp = now().strftime( STAMP_FORMAT )
        if manifest.format >= 2:
            _swap_in_instances( cfg , staging , stamp , result )
        else:
            _swap_in( cfg , staging , stamp , result )
        _keep_config( cfg , staging , stamp , result )
        return result
    finally:
        shutil.rmtree( staging , ignore_errors=True )


def _rekey_legacy( cfg: config.Config , staging: Path , source_key: str , result: RestoreResult ) -> None:
    """Bring a format 1 backup's app.db onto the key in use."""
    staged_database = staging / DATABASE_NAME
    # A backup from before records were bound to their place goes through
    # rekey too, even on the same key: that brings it up to date.
    if source_key != cfg.secret_key or db.sealed_the_old_way( staged_database ):
        rewrite = sealed.rekey_record( source_key , cfg.secret_key )
        db.rekey( staged_database , source_key , cfg.secret_key , cfg.encrypt_at_rest , rewrite )
        result.rekeyed = True
    db.check_file( staged_database , cfg.secret_key , cfg.encrypt_at_rest )


def _rekey_instances( cfg: config.Config , manifest: Manifest , staging: Path , source_key: str , result: RestoreResult ) -> None:
    """Bring a format 2 backup's control.db and every instance database onto
    the key in use. Each instance is sealed under its own root
    (instances.root), which comes from the key, so each moves from the old root
    to the new one."""
    databases = [ ( staging / CONTROL_NAME , source_key , cfg.secret_key ) ]
    for iid in manifest.instances:
        databases.append( (
            staging / INSTANCES_NAME / iid / DATABASE_NAME ,
            instances.root( source_key , iid ) ,
            instances.root( cfg.secret_key , iid ) ,
        ) )
    for path , old_root , new_root in databases:
        if old_root != new_root or db.sealed_the_old_way( path ):
            db.rekey( path , old_root , new_root , cfg.encrypt_at_rest , sealed.rekey_record( old_root , new_root ) )
            result.rekeyed = result.rekeyed or old_root != new_root
        db.check_file( path , new_root , cfg.encrypt_at_rest )


def _ensure_stopped( cfg: config.Config ) -> None:
    if server_lock.held( cfg.app_dir / config.SERVER_LOCK_NAME ):
        raise ServerRunningError()


class _Moves:
    """A series of renames that puts back what it moved if one fails."""

    def __init__( self ) -> None:
        self.done: list[ tuple[ Path , Path ] ] = []

    def move( self , source: Path , target: Path ) -> None:
        os.replace( source , target )
        self.done.append( ( source , target ) )

    def undo( self ) -> None:
        for source , target in reversed( self.done ):
            try:
                os.replace( target , source )
            except OSError:
                pass
        self.done.clear()


def _aside_database( moves: _Moves , database: Path , stamp: str ) -> Path | None:
    """Move a database out of the way under a name nothing opens. The -wal and
    -shm files belong to the database they sit beside, so they move with it.
    Returns where the database went, or None when there was none."""
    saved = database.with_name( f"{database.name}.before-restore-{stamp}" )
    found = False
    for extension in ( "" , "-wal" , "-shm" ):
        current = database.with_name( database.name + extension )
        if current.exists():
            moves.move( current , saved.with_name( saved.name + extension ) )
            found = found or extension == ""
    return saved if found else None


def _set_aside( cfg: config.Config , moves: _Moves , stamp: str , result: RestoreResult ) -> None:
    """Move control.db and the instances folder out of the way."""
    saved = _aside_database( moves , instances.control_path( cfg.app_dir ) , stamp )
    if saved is not None:
        result.saved_database = saved
    folder = Path( cfg.app_dir ) / INSTANCES_NAME
    if folder.exists():
        kept = folder.with_name( f"{folder.name}.before-restore-{stamp}" )
        moves.move( folder , kept )
        result.saved_instances = kept


def _swap_in( cfg: config.Config , staging: Path , stamp: str , result: RestoreResult ) -> None:
    """A format 1 backup: the only step that changes anything in place.
    Everything it does is a rename, and a failure half way puts back what it
    moved."""
    moves = _Moves()
    try:
        database = Path( cfg.database_path )
        saved = _aside_database( moves , database , stamp )
        if saved is not None:
            result.saved_database = saved
        moves.move( staging / DATABASE_NAME , database )

        storage = Path( cfg.storage_dir )
        if storage.exists():
            kept_storage = storage.with_name( f"{storage.name}.before-restore-{stamp}" )
            moves.move( storage , kept_storage )
            result.saved_storage = kept_storage
        if ( staging / STORAGE_NAME ).exists():
            moves.move( staging / STORAGE_NAME , storage )
        else:
            storage.mkdir( mode=0o700 , parents=True , exist_ok=True )
        # What a later server made -- control.db and the instances -- steps
        # aside, so the next start moves this app.db into an instance of its own.
        aside = RestoreResult( manifest=result.manifest )
        _set_aside( cfg , moves , stamp , aside )
        result.saved_instances = aside.saved_instances
        result.saved_database = result.saved_database or aside.saved_database
    except BaseException:
        moves.undo()
        result.saved_database = result.saved_storage = result.saved_instances = None
        raise


def _swap_in_instances( cfg: config.Config , staging: Path , stamp: str , result: RestoreResult ) -> None:
    """A format 2 backup's control.db and instances folder put in place,
    keeping what was there beside them."""
    moves = _Moves()
    try:
        _set_aside( cfg , moves , stamp , result )
        moves.move( staging / CONTROL_NAME , instances.control_path( cfg.app_dir ) )
        staged = staging / INSTANCES_NAME
        if staged.exists():
            moves.move( staged , Path( cfg.app_dir ) / INSTANCES_NAME )
    except BaseException:
        moves.undo()
        result.saved_database = result.saved_instances = None
        raise
    _carry_logs( cfg , result.saved_instances )


def _carry_logs( cfg: config.Config , saved: Path | None ) -> None:
    """Move each instance's activity log from the folder set aside into the
    instance put back, as the control log stays where it is: a backup holds no
    logs, and what happened before the restore is still what happened. An
    instance the backup does not have keeps its log in the folder set aside."""
    if saved is None:
        return
    for entry in sorted( saved.iterdir() ):
        if not entry.is_dir() or not instances.valid_iid( entry.name ):
            continue
        home = instances.instance_dir( cfg.app_dir , entry.name )
        target = home / config.LOGS_DIR_NAME
        source = entry / config.LOGS_DIR_NAME
        if home.is_dir() and source.exists() and not target.exists():
            try:
                os.replace( source , target )
            except OSError:
                pass


def _keep_config( cfg: config.Config , staging: Path , stamp: str , result: RestoreResult ) -> None:
    """Leave the backup's config.yaml beside the deployment's own."""
    if ( staging / CONFIG_NAME ).exists():
        kept = Path( cfg.app_dir ) / f"{CONFIG_NAME}.from-backup-{stamp}"
        try:
            os.replace( staging / CONFIG_NAME , kept )
            result.saved_config = kept
        except OSError:
            pass


def member_path( name: str ) -> str | None:
    """Check one archive entry's name. A backup can come from anywhere by the
    time it is restored, so an entry only gets to be one of the names a backup
    contains: nothing absolute, nothing with a "..", nothing else."""
    trimmed = name.removesuffix( "/" )
    if not trimmed or "\\" in trimmed or trimmed.startswith( "/" ) or posixpath.normpath( trimmed ) != trimmed:
        return None
    if trimmed in ( MANIFEST_NAME , DATABASE_NAME , CONFIG_NAME , KEY_NAME , STORAGE_NAME , CONTROL_NAME , INSTANCES_NAME ):
        return trimmed
    if trimmed.startswith( STORAGE_NAME + "/" ):
        return trimmed
    # instances/<iid>, instances/<iid>/app.db, instances/<iid>/storage/...
    parts = trimmed.split( "/" , 3 )
    if parts[ 0 ] != INSTANCES_NAME or len( parts ) < 2 or not instances.valid_iid( parts[ 1 ] ):
        return None
    if len( parts ) == 2:
        return trimmed
    if len( parts ) == 3:
        return trimmed if parts[ 2 ] in ( DATABASE_NAME , STORAGE_NAME ) else None
    return trimmed if parts[ 2 ] == STORAGE_NAME else None


def _unpack( source: Path , staging: Path ) -> None:
    try:
        with tarfile.open( source , mode="r:gz" ) as archive:
            for member in archive:
                name = member_path( member.name )
                if name is None:
                    raise BackupError( f"{source} holds an entry a backup never contains: {member.name!r}" )
                destination = staging / name
                if member.isdir():
                    destination.mkdir( mode=0o700 , parents=True , exist_ok=True )
                elif member.isreg():
                    reader = archive.extractfile( member )
                    assert reader is not None
                    _extract( reader , destination )
                else:
                    raise BackupError( f"{source} holds {member.name!r}, which is neither a file nor a folder" )
    except ( tarfile.TarError , EOFError , gzip.BadGzipFile ) as error:
        raise BackupError( f"{source} is not a backup, or it is damaged: {error}" ) from None
    except OSError as error:
        raise BackupError( f"could not read {source}: {error.strerror}" ) from None


def _extract( reader: IO[ bytes ] , destination: Path ) -> None:
    """Refuses to write over anything: a name that appears twice in an archive
    is not something a backup does."""
    destination.parent.mkdir( mode=0o700 , parents=True , exist_ok=True )
    descriptor = os.open( destination , os.O_WRONLY | os.O_CREAT | os.O_EXCL , 0o600 )
    with os.fdopen( descriptor , "wb" ) as output:
        shutil.copyfileobj( reader , output )


def _read_manifest( staging: Path ) -> Manifest:
    try:
        raw = json.loads( ( staging / MANIFEST_NAME ).read_text( encoding="utf-8" ) )
    except OSError:
        raise BackupError( "this file has no manifest.json, so it is not a backup" ) from None
    except ValueError as error:
        raise BackupError( f"this backup's manifest cannot be read: {error}" ) from None
    version = raw.get( "format" , 0 ) if isinstance( raw , dict ) else 0
    if not isinstance( version , int ) or version < 1 or version > FORMAT_VERSION:
        raise BackupError( f"this backup is format {version} and this app reads up to {FORMAT_VERSION} -- restore it with the version that made it" )
    if raw.get( "instance" ):
        raise BackupError( "this file is one instance's export, not a whole backup: use restore-instance" )
    optional = ( "schema_version" , "instances" )
    try:
        manifest = Manifest( **{ name: raw[ name ] for name in Manifest.__dataclass_fields__ if name not in optional or name in raw } )
    except KeyError as error:
        raise BackupError( f"this backup's manifest has no {error}" ) from None
    if not isinstance( manifest.instances , list ) or not all( instances.valid_iid( iid ) for iid in manifest.instances ):
        raise BackupError( "this backup names an instance that cannot be one" )
    if manifest.schema_version > db.latest_schema_version():
        raise BackupError(
            f"this backup is at schema version {manifest.schema_version} and this code only knows "
            f"{db.latest_schema_version()} -- it came from a newer version of this app; upgrade first"
        )
    needed = CONTROL_NAME if manifest.format >= 2 else DATABASE_NAME
    if not ( staging / needed ).is_file():
        raise BackupError( f"this backup has no {needed} in it" )
    for iid in manifest.instances:
        if not ( staging / INSTANCES_NAME / iid / DATABASE_NAME ).is_file():
            raise BackupError( f"this backup lists instance {iid} but does not hold its database" )
    return manifest


def _find_key( manifest: Manifest , staging: Path , cfg: config.Config , key_file: str ) -> str:
    """Work out which key reads the backup: one named on the command line, the
    one in use, or the one packed inside it. The fingerprint settles it, so a
    wrong key is refused by name rather than by a decryption failure."""
    if key_file:
        key = config_secret.read_secret( Path( key_file ) )
        if encryption.key_fingerprint( key ) != manifest.key_fingerprint:
            raise BackupError( f"{key_file} is not the key for this backup: it needs the key with fingerprint {manifest.key_fingerprint}" )
        return key
    if encryption.key_fingerprint( cfg.secret_key ) == manifest.key_fingerprint:
        return cfg.secret_key
    packed = staging / KEY_NAME
    if packed.is_file():
        try:
            key = config_secret.read_secret( packed )
        except config.ConfigError:
            key = ""
        if key and encryption.key_fingerprint( key ) == manifest.key_fingerprint:
            return key
    raise BackupError(
        f"this backup was made with a different key (fingerprint {manifest.key_fingerprint}) and secret.key is "
        f"{encryption.key_fingerprint(cfg.secret_key)}.\n  Pass the key it was made with: --key-file path/to/secret.key.retired-<date>"
    )
