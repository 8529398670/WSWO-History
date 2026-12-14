"""Restoring one instance (spec INST-38) puts an instance export (INST-37,
app/core/instance_export.py) back into the instance it came from, while the
server keeps serving every other instance. server/backup/restore_instance.go is
the same thing for the Go template.

Everything that can fail runs first, in a staging folder: the file is
unpacked, its key found, its database moved onto this container's key and read
back whole. Only then is the instance taken offline, its database and files
swapped by renames, and brought back.

This template has no control socket, so this runs in whichever process asks --
manage, or the server's own route -- and works on the files directly either
way. What makes that safe beside a live server is Manager.take_offline: it
marks the instance offline in control.db, which the server re-reads on every
borrow, and takes an exclusive lock on instances/<iid>/instance.lock, which
every borrow holds shared. It waits for requests already inside the instance to
finish, and gives up with instances.Busy -- leaving the instance as it was --
when they do not.

The instance keeps its registry row as it is now: its name, limits and sign-in
overrides are the owner's current choices, not the export's. Its activity log
stays too, as what happened is still what happened.

What was there is kept beside it, as instances/<iid>.before-restore-<time>, so
a restore can be undone by hand. Nothing reads that folder: it is not shaped
like an instance id.
"""
from __future__ import annotations

import gzip
import json
import os
import posixpath
import shutil
import sqlite3
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.core import backup , config , config_secret , db , encryption , instance_export , instances
from app.models import sealed

# How long a restore waits for requests already inside the instance to finish
# before it gives up and leaves it as it was. Here so a test can shorten it.
OFFLINE_WAIT_SECONDS = 30.0


class RestoreError( backup.BackupError ):
    """An export that cannot be restored. Nothing was changed."""


@dataclass
class Result:
    manifest: instance_export.ExportManifest
    rekeyed: bool = False
    # Where the database and files from before went.
    saved: Path | None = None


def restore( manager: instances.Manager , cfg: config.Config , source: str , iid: str = "" , key_file: str = "" ) -> Result:
    """Put the export at source back into its instance. iid, when set, must
    name the instance the export holds: it is the caller saying which instance
    it means to replace. key_file is the secret.key the export was made under,
    for one made before a key rotation.

    Raises RestoreError for a file or state that cannot be restored, and
    instances.Busy (still borrowed after the wait), instances.Offline (another
    restore of it is running) or instances.Purged / NotActive from the swap.
    Synchronous: from an async handler run it in a thread."""
    app_dir = Path( manager.app_dir )
    staging = Path( tempfile.mkdtemp( prefix=".restore-instance-" , dir=app_dir ) )
    try:
        _unpack( Path( source ) , staging )
        manifest = _read_manifest( staging )
        result = Result( manifest=manifest )
        found = manifest.instance
        if iid and iid != found:
            raise RestoreError( f"this file holds instance {found}, not {iid}" )
        if manifest.encrypt_at_rest != cfg.encrypt_at_rest:
            raise RestoreError(
                f"this export has encrypt_at_rest {manifest.encrypt_at_rest} and config.yaml says "
                f"{cfg.encrypt_at_rest} -- set server.encrypt_at_rest to match it first"
            )
        # The registry row is read again: manage may have changed it since.
        row = manager.refresh( found )
        if row is None:
            raise RestoreError( f"this container has no instance {found}" )
        if row.status == instances.STATUS_PURGED:
            raise instances.Purged()
        if row.status == instances.STATUS_ARCHIVED:
            raise RestoreError( f"instance {found} is archived: bring it back first" )
        if row.status != instances.STATUS_ACTIVE:
            raise RestoreError( f"instance {found} is {row.status}" )

        old_root = _export_root( manifest , staging , cfg , key_file )
        new_root = instances.root( cfg.secret_key , found )
        staged_database = staging / backup.DATABASE_NAME
        try:
            if old_root != new_root or db.sealed_the_old_way( staged_database ):
                db.rekey( staged_database , old_root , new_root , cfg.encrypt_at_rest , sealed.rekey_record( old_root , new_root ) )
                result.rekeyed = old_root != new_root
        except ( db.DecodeError , encryption.CipherTextError , sqlite3.Error ) as error:
            raise RestoreError( f"could not move this export onto the current key, nothing was changed: {error}" ) from None
        try:
            db.check_file( staged_database , new_root , cfg.encrypt_at_rest )
        except ( db.DecodeError , encryption.CipherTextError , sqlite3.Error ) as error:
            raise RestoreError( f"this export does not read back, nothing was changed: {error}" ) from None

        back = manager.take_offline( found , OFFLINE_WAIT_SECONDS )
        try:
            result.saved = _swap_instance( instances.instance_dir( app_dir , found ) , staging , backup.now().strftime( backup.STAMP_FORMAT ) )
        finally:
            back()
        return result
    finally:
        shutil.rmtree( staging , ignore_errors=True )


def _export_root( manifest: instance_export.ExportManifest , staging: Path , cfg: config.Config , key_file: str ) -> str:
    """The root the export's records are sealed under: from a secret.key named
    by the caller, from this container's own key, or from the instance key
    packed inside it. The first two are settled by the manifest's fingerprint;
    the packed one by reading the database back."""
    found = manifest.instance
    if key_file:
        try:
            key = config_secret.read_secret( Path( key_file ) )
        except ( OSError , config.ConfigError ) as error:
            raise RestoreError( f"could not read {key_file}: {error}" ) from None
        if encryption.key_fingerprint( key ) != manifest.key_fingerprint:
            raise RestoreError( f"{key_file} is not the key for this export: it needs the key with fingerprint {manifest.key_fingerprint}" )
        return instances.root( key , found )
    if encryption.key_fingerprint( cfg.secret_key ) == manifest.key_fingerprint:
        return instances.root( cfg.secret_key , found )
    packed = staging / instance_export.KEY_NAME
    if packed.is_file():
        candidate = packed.read_text( encoding="utf-8" ).strip()
        try:
            if candidate:
                db.check_file( staging / backup.DATABASE_NAME , candidate , cfg.encrypt_at_rest )
                return candidate
        except ( db.DecodeError , encryption.CipherTextError , sqlite3.Error ):
            pass
        raise RestoreError( "the instance key in this export does not open its database" )
    raise RestoreError(
        f"this export was made with a different key (fingerprint {manifest.key_fingerprint}) and secret.key is "
        f"{encryption.key_fingerprint(cfg.secret_key)}.\n  Pass the key it was made with: --key-file path/to/secret.key.retired-<date>"
    )


def _swap_instance( home: Path , staging: Path , stamp: str ) -> Path:
    """Move the instance's database and files aside and the staged ones in, by
    renames only. A failure half way puts back what it moved. The log folder is
    not touched. The database's -wal and -shm files belong to it, so they go
    with it."""
    saved = home.with_name( f"{home.name}.before-restore-{stamp}" )
    saved.mkdir( mode=0o700 )
    done: list[ tuple[ Path , Path ] ] = []

    def step( source: Path , target: Path ) -> None:
        os.replace( source , target )
        done.append( ( source , target ) )

    try:
        database = home / backup.DATABASE_NAME
        for name in ( backup.DATABASE_NAME , backup.DATABASE_NAME + "-wal" , backup.DATABASE_NAME + "-shm" , config.STORAGE_DIR_NAME ):
            if ( home / name ).exists():
                step( home / name , saved / name )
        step( staging / backup.DATABASE_NAME , database )
        staged_storage = staging / backup.STORAGE_NAME
        if staged_storage.exists():
            step( staged_storage , home / config.STORAGE_DIR_NAME )
        else:
            ( home / config.STORAGE_DIR_NAME ).mkdir( mode=0o700 , parents=True , exist_ok=True )
    except BaseException:
        for source , target in reversed( done ):
            try:
                os.replace( target , source )
            except OSError:
                pass
        try:
            saved.rmdir()
        except OSError:
            pass
        raise
    return saved


def _member( name: str ) -> str | None:
    """Check one archive entry's name against the names an export holds, as
    backup.member_path does for a backup."""
    trimmed = name.removesuffix( "/" )
    if not trimmed or "\\" in trimmed or trimmed.startswith( "/" ) or posixpath.normpath( trimmed ) != trimmed:
        return None
    if trimmed in ( backup.MANIFEST_NAME , instance_export.ROW_NAME , backup.DATABASE_NAME , instance_export.KEY_NAME , backup.STORAGE_NAME ):
        return trimmed
    return trimmed if trimmed.startswith( backup.STORAGE_NAME + "/" ) else None


def _unpack( source: Path , staging: Path ) -> None:
    try:
        with tarfile.open( source , mode="r:gz" ) as archive:
            for member in archive:
                name = _member( member.name )
                if name is None:
                    raise RestoreError( f"{source} holds an entry an instance export never contains: {member.name!r}" )
                destination = staging / name
                if member.isdir():
                    destination.mkdir( mode=0o700 , parents=True , exist_ok=True )
                elif member.isreg():
                    reader = archive.extractfile( member )
                    assert reader is not None
                    backup._extract( reader , destination )
                else:
                    raise RestoreError( f"{source} holds {member.name!r}, which is neither a file nor a folder" )
    except ( tarfile.TarError , EOFError , gzip.BadGzipFile ) as error:
        raise RestoreError( f"{source} is not an instance export, or it is damaged: {error}" ) from None
    except OSError as error:
        raise RestoreError( f"could not read {source}: {error.strerror}" ) from None


def _read_manifest( staging: Path ) -> instance_export.ExportManifest:
    try:
        raw = json.loads( ( staging / backup.MANIFEST_NAME ).read_text( encoding="utf-8" ) )
    except OSError:
        raise RestoreError( "this file has no manifest.json, so it is not an instance export" ) from None
    except ValueError as error:
        raise RestoreError( f"this export's manifest cannot be read: {error}" ) from None
    if not isinstance( raw , dict ):
        raise RestoreError( "this export's manifest cannot be read: it is not an object" )
    try:
        manifest = instance_export.ExportManifest(
            **{ name: raw[ name ] for name in backup.Manifest.__dataclass_fields__ if name in raw and name != "instances" } ,
            instance=raw.get( "instance" , "" ) ,
        )
    except TypeError as error:
        raise RestoreError( f"this export's manifest cannot be read: {error}" ) from None
    if not manifest.instance:
        raise RestoreError( "this file is a whole backup, not one instance: use restore" )
    if not instances.valid_iid( manifest.instance ):
        raise RestoreError( f"this export names an instance {manifest.instance!r} that cannot be one" )
    if not isinstance( manifest.format , int ) or not 2 <= manifest.format <= backup.FORMAT_VERSION:
        raise RestoreError( f"this export is format {manifest.format} and this app reads 2 to {backup.FORMAT_VERSION}" )
    if manifest.schema_version > db.latest_schema_version():
        raise RestoreError(
            f"this export is at schema version {manifest.schema_version} and this code only knows "
            f"{db.latest_schema_version()} -- it came from a newer version of this app; upgrade first"
        )
    if not ( staging / backup.DATABASE_NAME ).is_file():
        raise RestoreError( "this export has no app.db in it" )
    return manifest
