"""The files part of a mirror (app/models/mirrors.py). A new file is copied as
user_data_files.copy_files copies one: a new id, a key of its own, the bytes
sealed again under it. After that only its name and its deleted mark travel:
a file's bytes never change once it is finished. A file whose bytes are
missing is skipped and tried again next sync; a delete removes the copy's
bytes once the sync is kept. Go's twin is server/models/mirror_files.go.
"""
from __future__ import annotations

import os
from typing import Callable

from app.core import config_secret , encryption
from app.core.db import BUCKET_FILES , Record , Transaction
from app.models import files , from_iso , to_iso , utc_now
from app.models.mirrors import MirrorFields , MirrorSkip , MirrorSync
from app.models.user_data import suffixed_name
from app.models.user_data_files import _copy_bytes , _remove_bytes
from app.models.users import User


class FilesMirror:
    def fields( self ) -> MirrorFields:
        def rename( name: str , source_name: str , taken: Callable[ [ str ] , bool ] ) -> str:
            base , extension = os.path.splitext( name )
            return suffixed_name( base , extension , source_name , lambda text: len( text.encode() ) <= files.NAME_MAX , taken )

        return MirrorFields( rename=rename )

    def list( self , tx: Transaction , user: User ) -> dict[ str , Record ]:
        found: dict[ str , Record ] = {}
        for _ , record in tx.all( BUCKET_FILES ):
            file = files.File.from_record( record )
            if file.user_id == user.id and file.state == files.READY:
                found[ file.id ] = file_mirror_record( file )
        return found

    def write( self , tx: Transaction , user: User , record_id: str , record: Record , sync: MirrorSync ) -> tuple[ str , Record ]:
        store = tx.store
        deleted = from_iso( record.get( "deleted_at" ) )
        if record_id:
            existing = tx.get( BUCKET_FILES , record_id )
            if existing is None:
                raise LookupError( f"file {record_id} not found" )
            file = files.File.from_record( existing )
        else:
            found = tx.get( BUCKET_FILES , record[ "id" ] )
            if found is None:
                raise LookupError( f"file {record['id']} not found" )
            source = files.File.from_record( found )
            file = files.File(
                id=encryption.url_token( 12 ) ,
                user_id=user.id ,
                name=record[ "name" ] ,
                type=source.type ,
                size=source.size ,
                chunks=source.chunks ,
                received=source.chunks ,
                state=files.READY ,
                key=encryption.xchacha_encrypt_string( encryption.subkey( store.root , encryption.PURPOSE_FILES ) , config_secret.generate_secret() ) ,
                created_at=source.created_at ,
                updated_at=utc_now() ,
            )
            try:
                _copy_bytes( store , source , file )
            except files.FileMissingError:
                raise MirrorSkip() from None
            made = file.id
            sync.undo( lambda: _remove_bytes( store , made ) )
        file.name = record[ "name" ]
        file.deleted_at = deleted
        file.deleted_by = user.id if deleted is not None else None
        tx.put( BUCKET_FILES , file.id , file.to_record() )
        return file.id , file_mirror_record( file )

    def delete( self , tx: Transaction , user: User , record: Record , sync: MirrorSync ) -> None:
        store = tx.store
        file_id = record[ "id" ]
        tx.delete( BUCKET_FILES , file_id )
        sync.after( lambda: _remove_bytes( store , file_id ) )


def file_mirror_record( file: files.File ) -> Record:
    """What of a file may travel, and nothing that is this side's own (its
    key)."""
    return {
        "id": file.id ,
        "user_id": file.user_id ,
        "name": file.name ,
        "type": file.type ,
        "size": file.size ,
        "created_at": to_iso( file.created_at ) ,
        "deleted_at": to_iso( file.deleted_at ) ,
    }
