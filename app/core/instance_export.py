"""One instance on its own, as a file (spec INST-37). server/backup/export.go is
the same thing for the Go template; app/core/restore_instance.py puts one back.

An instance export is a .tar.gz holding:

    manifest.json     as a backup's, with "instance" set and no instances list
    instance.json     its registry row: name, status, limits, overrides
    app.db            a consistent copy of its database
    storage/          its files
    instance.key      only when asked for: the instance's own root key

Everything in it is sealed under the instance's root, which comes from this
container's secret.key, so only this container reads it. With the key asked
for, the file carries that root and nothing more: never secret.key, which
would open every other instance too.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from app.core import backup , config , db , encryption , instances

ROW_NAME = "instance.json"
KEY_NAME = "instance.key"


@dataclass
class ExportManifest( backup.Manifest ):
    """An instance export's manifest: a backup's, plus which instance it is."""

    instance: str = ""

    def to_record( self ) -> dict:
        record = super().to_record()
        record[ "instance" ] = self.instance
        return record


def write(
    manager: instances.Manager ,
    cfg: config.Config ,
    iid: str ,
    out: IO[ bytes ] ,
    include_key: bool = False ,
    scratch: Path | None = None ,
) -> ExportManifest:
    """Write instance iid to out, a binary file object. The archive is written
    as a stream, so out can be a socket or a pipe as well as a file. scratch is
    a directory to make a temporary copy of the database in (default: the app
    dir); the copy is gone when this returns.

    A purged or unknown instance raises instances.Purged or instances.Unknown
    before anything is written. The call is synchronous: from an async handler
    run it in a thread."""
    instance = manager.refresh( iid )
    if instance is None:
        raise instances.Unknown()
    if instance.status == instances.STATUS_PURGED:
        raise instances.Purged()
    folder = Path( tempfile.mkdtemp( prefix=".export-" , dir=scratch or cfg.app_dir ) )
    try:
        copied = folder / backup.DATABASE_NAME
        manager.snapshot( iid , copied )
        manifest = ExportManifest(
            format=backup.FORMAT_VERSION ,
            app=cfg.project_name ,
            created_at=backup.now().isoformat() ,
            encrypt_at_rest=cfg.encrypt_at_rest ,
            key_fingerprint=encryption.key_fingerprint( cfg.secret_key ) ,
            contains_key=include_key ,
            schema_version=_schema_version( cfg , iid ) ,
            instance=iid ,
        )
        # "w|gz" is tarfile's streaming mode: it never seeks, so a socket works.
        with tarfile.open( fileobj=out , mode="w|gz" , compresslevel=1 ) as archive:
            backup._add_bytes( archive , backup.MANIFEST_NAME , json.dumps( manifest.to_record() , indent=2 ).encode( "utf-8" ) )
            backup._add_bytes( archive , ROW_NAME , json.dumps( instance.to_record() , indent=2 ).encode( "utf-8" ) )
            backup._add_file( archive , backup.DATABASE_NAME , copied )
            backup._add_storage( archive , instances.storage_dir( cfg.app_dir , iid ) )
            if include_key:
                backup._add_bytes( archive , KEY_NAME , ( instances.root( cfg.secret_key , iid ) + "\n" ).encode( "utf-8" ) )
        return manifest
    finally:
        shutil.rmtree( folder , ignore_errors=True )


def _schema_version( cfg: config.Config , iid: str ) -> int:
    """The schema version the instance's database file is at, read straight
    from the file so it works whether the instance is active or being held."""
    try:
        return db.Store( instances.database_path( cfg.app_dir , iid ) , instances.root( cfg.secret_key , iid ) , cfg.encrypt_at_rest ).schema_version()
    except sqlite3.Error:
        return 0


def write_file( manager: instances.Manager , cfg: config.Config , iid: str , path: Path , include_key: bool = False ) -> ExportManifest:
    """write into a new file at path (mode 0600; it must not exist)."""
    descriptor = os.open( path , os.O_WRONLY | os.O_CREAT | os.O_EXCL , 0o600 )
    with os.fdopen( descriptor , "wb" ) as output:
        manifest = write( manager , cfg , iid , output , include_key , scratch=Path( path ).parent )
        output.flush()
        os.fsync( output.fileno() )
    return manifest
