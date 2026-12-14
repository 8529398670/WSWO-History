"""The files part of a copy (app/models/user_data.py): each of the source's
finished files becomes a new file of the target's, with a new id and a file
key of its own, its bytes read and sealed again under that key. The two
copies share nothing, so deleting one never touches the other. Go's twin is
server/models/user_data_files.go.

The bytes are written inside the copy's transaction, which holds the
database's one writer meanwhile: a copy is an admin's rare act, and the
alternative, writing them first, would leave bytes with no record when the
transaction fails. A copy that is not kept takes its bytes back
(CopyOptions.undo); one the process dies in the middle of leaves strays, which
sweep_files removes. A dry run writes no bytes.

A name the target already has is the clash rule's; merge is suffix here, and
the suffix goes before the extension ("notes (from Alice).txt"). A file whose
bytes are missing is skipped rather than failing the whole copy. The copy is
not held to the quota: an admin chose to make it.
"""
from __future__ import annotations

import os
from pathlib import Path

from app.core import config_secret , encryption
from app.core.db import BUCKET_FILES , Store , Transaction
from app.models import files , utc_now
from app.models.user_data import CLASH_SKIP , CopyOptions , IDMap , PartReport , name_key , suffixed_name
from app.models.users import User


def copy_files( tx: Transaction , from_user: User , to_user: User , ids: IDMap , options: CopyOptions ) -> PartReport:
    report = PartReport()
    store = tx.store
    theirs: list[ files.File ] = []
    existing: set[ str ] = set()
    for _ , record in tx.all( BUCKET_FILES ):
        file = files.File.from_record( record )
        if file.state != files.READY or file.deleted:
            continue
        if file.user_id == from_user.id:
            theirs.append( file )
        elif file.user_id == to_user.id:
            existing.add( name_key( file.name ) )
    taken = set( existing )
    sub_key = encryption.subkey( store.root , encryption.PURPOSE_FILES )
    for file in theirs:
        name = file.name
        if name_key( name ) in existing:
            report.clash( name )
            if options.on_name_clash == CLASH_SKIP:
                report.skipped += 1
                continue
            base , extension = os.path.splitext( name )
            name = suffixed_name( base , extension , options.from_name , lambda text: len( text.encode() ) <= files.NAME_MAX , lambda candidate: name_key( candidate ) in taken )
        now = utc_now()
        made = files.File(
            id=encryption.url_token( 12 ) ,
            user_id=to_user.id ,
            name=name ,
            type=file.type ,
            size=file.size ,
            chunks=file.chunks ,
            received=file.chunks ,
            state=files.READY ,
            key=encryption.xchacha_encrypt_string( sub_key , config_secret.generate_secret() ) ,
            created_at=file.created_at ,
            updated_at=now ,
        )
        if options.dry_run:
            try:
                intact = files.finished_path( store , file.id ).stat().st_size == file.sealed_size
            except FileNotFoundError:
                intact = False
            if not intact:
                report.skipped += 1
                continue
        else:
            try:
                _copy_bytes( store , file , made )
            except files.FileMissingError:
                report.skipped += 1
                continue
            options.undo( lambda made_id=made.id: _remove_bytes( store , made_id ) )
        taken.add( name_key( name ) )
        tx.put( BUCKET_FILES , made.id , made.to_record() )
        ids.set( "files" , file.id , made.id )
        report.copied += 1
    return report


def _copy_bytes( store: Store , source: files.File , target: files.File ) -> None:
    """Reads source's bytes and seals them again, piece by piece, as target's,
    in the uploads folder first and then moved into place, so a half-written
    copy is never where a finished file is looked for."""
    reader = files.FileReader( store , source )
    target_key = encryption.xchacha_decrypt_string( encryption.subkey( store.root , encryption.PURPOSE_FILES ) , target.key )
    for directory in ( store.files_dir , store.uploads_dir ):
        directory.mkdir( mode=0o700 , parents=True , exist_ok=True )
    staging = files.upload_path( store , target.id )
    try:
        with staging.open( "wb" ) as written:
            os.chmod( staging , 0o600 )
            for index , plain in enumerate( reader ):
                written.write( encryption.xchacha_encrypt_bound( target_key , plain , target.bound( index ) ) )
            written.flush()
            os.fsync( written.fileno() )
        staging.rename( files.finished_path( store , target.id ) )
    except BaseException:
        staging.unlink( missing_ok=True )
        raise
    finally:
        reader.close()


def _remove_bytes( store: Store , file_id: str ) -> None:
    for path in ( files.upload_path( store , file_id ) , files.finished_path( store , file_id ) ):
        Path( path ).unlink( missing_ok=True )
