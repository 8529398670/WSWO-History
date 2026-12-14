"""The files part of moving an account (app/models/transfer.py, spec FILE-33):
how a file leaves one instance and enters another. Go's twin is
server/models/transfer_files.go.

The export opens each of the account's ready files piece by piece and writes
the plaintext into the bundle as files/<file id>. A piece that does not open
fails the export rather than sending what it holds (FILE-15); a file whose
bytes are missing is left out, and the import skips its record, as a copy
does. The files part's lines are the file records without their key.

The import seals each file as it arrives, before any record is written: a new
id and a new file key, piece by piece, into uploads/<new id> (stage), so the
database's writer is not held while the bytes come in. The files part's
import then gives each a record of the account's, keeping the source's name
(the clash rule's), type, size and created_at. After the commit the bytes
move into storage/files/ (keep_staged); a failure, or a dry run, removes them
(remove_staged), and a crash leaves only strays for sweep_files. A dry run
reads the bytes and stages nothing.

The account's file quota does not apply, as for a copy; the instance's
storage_bytes does (Room).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from app.core import config_secret , encryption
from app.core.config import FILE_CHUNK_BYTES as CHUNK
from app.core.db import BUCKET_FILES , Store , Transaction
from app.core.error_codes import CODE_INSTANCE_QUOTA , Coded
from app.models import files , from_iso , utc_now
from app.models.user_data import CLASH_SKIP , CopyOptions , IDMap , PartReport , name_key , suffixed_name
from app.models.users import User


def account_files( tx: Transaction , user: User ) -> list[ files.File ]:
    """The files that move: user's ready ones that are not deleted."""
    found = []
    for _ , record in tx.all( BUCKET_FILES ):
        file = files.File.from_record( record )
        if file.user_id == user.id and file.state == files.READY and not file.deleted:
            found.append( file )
    return found


def export_files( tx: Transaction , user: User , out: Any ) -> None:
    """The files part's lines: each file's record, without its key."""
    for file in account_files( tx , user ):
        record = file.to_record()
        record.pop( "key" , None )
        out.write( record )


def write_file( store: Store , file: files.File , out: Any ) -> bool:
    """files/<id> into the bundle (transfer.BundleWriter), opened piece by
    piece. False, and nothing written, when its bytes are missing; a piece that
    does not open raises."""
    try:
        reader = files.FileReader( store , file )
    except files.FileMissingError:
        print( f"[transfer] file {file.id} has a record but not the right data on disk: left out of the export" , flush=True )
        return False
    out.begin( f"files/{file.id}" , file.size )
    for piece in reader:
        out.write( piece )
    out.end()
    return True


class Room:
    """The instance's storage_bytes, which staged files count against (spec
    INST-32): 0 is no limit."""

    def __init__( self , store: Store , limit: int ) -> None:
        self.limit = limit
        self.used = files.storage_used( store ) if limit else 0

    def take( self , size: int ) -> None:
        if self.limit and self.used + size > self.limit:
            raise Coded( 413 , CODE_INSTANCE_QUOTA , "this instance has no room left for these files" )
        self.used += size


@dataclass
class Staged:
    """One file of the bundle, sealed (or, in a dry run, only read) under a
    new id and key. used is set once a record takes it."""

    source_id: str
    size: int
    file: files.File
    written: bool = False
    used: bool = False


def stage( store: Store , source_id: str , size: int , stream: Any , options: Any , room: Room ) -> Staged:
    """Seals files/<source_id>'s size bytes from stream into uploads/ under a
    new id and a new key, as they arrive, and adds it to options.staged. In a
    dry run the bytes are read and nothing is written."""
    room.take( size )
    sub_key = encryption.subkey( store.root , encryption.PURPOSE_FILES )
    plain_key = config_secret.generate_secret()
    now = utc_now()
    made = files.File(
        id=encryption.url_token( 12 ) ,
        user_id=0 ,
        name="" ,
        type="" ,
        size=size ,
        chunks=files.chunk_count( size ) ,
        received=files.chunk_count( size ) ,
        state=files.READY ,
        key=encryption.xchacha_encrypt_string( sub_key , plain_key ) ,
        created_at=now ,
        updated_at=now ,
    )
    staged = Staged( source_id , size , made )
    options.staged[ source_id ] = staged
    if options.dry_run:
        for index in range( made.chunks ):
            _read_exactly( stream , made.chunk_length( index ) , source_id )
        return staged
    for directory in ( store.files_dir , store.uploads_dir ):
        directory.mkdir( mode=0o700 , parents=True , exist_ok=True )
    path = files.upload_path( store , made.id )
    staged.written = True
    with path.open( "xb" ) as written:
        os.chmod( path , 0o600 )
        for index in range( made.chunks ):
            plain = _read_exactly( stream , made.chunk_length( index ) , source_id )
            written.write( encryption.xchacha_encrypt_bound( plain_key , plain , made.bound( index ) ) )
        written.flush()
        os.fsync( written.fileno() )
    return staged


def _read_exactly( stream: Any , size: int , source_id: str ) -> bytes:
    from app.models.transfer import BadBundleError

    data = bytearray()
    while len( data ) < size:
        piece = stream.read( min( size - len( data ) , CHUNK ) )
        if not piece:
            raise BadBundleError( f"files/{source_id} ends early" )
        data += piece
    return bytes( data )


def import_files( tx: Transaction , user: User , reader: Any , ids: IDMap , options: CopyOptions ) -> PartReport:
    """Each file record of the bundle made a file of user's from its staged
    bytes. A record whose bytes are not in the bundle is skipped, as a copy
    skips missing bytes; a name user already has is the clash rule's (merge
    is suffix, the suffix before the extension)."""
    from app.models.transfer import BadBundleError

    report = PartReport()
    staged_files: dict[ str , Staged ] = getattr( options , "staged" , {} )
    existing: set[ str ] = set()
    for _ , record in tx.all( BUCKET_FILES ):
        file = files.File.from_record( record )
        if file.user_id == user.id and file.state == files.READY and not file.deleted:
            existing.add( name_key( file.name ) )
    taken = set( existing )
    for line in reader:
        source_id , name , kind , created = line.get( "id" ) , line.get( "name" ) , line.get( "type" , "" ) , line.get( "created_at" )
        if not isinstance( source_id , str ) or not isinstance( name , str ) or not isinstance( kind , str ) or not isinstance( created , str ):
            raise BadBundleError( "parts/files.jsonl: a file record needs an id, a name, a type and a created_at" )
        try:
            created_at = from_iso( created )
        except ValueError:
            raise BadBundleError( f"parts/files.jsonl: {created!r} is not a date and time" ) from None
        if line.get( "state" , files.READY ) != files.READY or line.get( "deleted_at" ) is not None:
            report.skipped += 1
            continue
        staged = staged_files.get( source_id )
        if staged is None:
            report.skipped += 1
            continue
        if line.get( "size" ) != staged.size:
            raise BadBundleError( f"files/{source_id} is {staged.size} bytes, its record says {line.get('size')!r}" )
        name = files.clean_name( name )
        if not name or len( name.encode() ) > files.NAME_MAX:
            raise BadBundleError( "parts/files.jsonl: a file name must be 1-255 bytes" )
        if name_key( name ) in existing:
            report.clash( name )
            if options.on_name_clash == CLASH_SKIP:
                report.skipped += 1
                continue
            base , extension = os.path.splitext( name )
            name = suffixed_name( base , extension , options.from_name , lambda text: len( text.encode() ) <= files.NAME_MAX , lambda candidate: name_key( candidate ) in taken )
        taken.add( name_key( name ) )
        made = staged.file
        made.user_id , made.name , made.type = user.id , name , kind[ :files.TYPE_MAX ]
        made.created_at = created_at or made.created_at
        tx.put( BUCKET_FILES , made.id , made.to_record() )
        ids.set( "files" , source_id , made.id )
        staged.used = True
        report.copied += 1
    return report


def left_files( tx: Transaction , user: User ) -> None:
    """Every file of the account's goes when it is deleted after moving away
    (AUTH-89), uploads and the deleted included: the records now, inside the
    delete, and their bytes once it has committed, as the sweep removes
    them."""
    doomed: list[ str ] = []

    def theirs( key: object , record: dict[ str , Any ] ) -> bool:
        if record.get( "user_id" ) != user.id:
            return False
        doomed.append( str( key ) )
        return True

    tx.delete_where( BUCKET_FILES , theirs )
    store = tx.store

    def remove_bytes() -> None:
        for file_id in doomed:
            files.upload_path( store , file_id ).unlink( missing_ok=True )
            files.finished_path( store , file_id ).unlink( missing_ok=True )

    tx.after_commit( remove_bytes )


def keep_staged( store: Store , staged: dict[ str , Staged ] ) -> None:
    """After the commit: each file a record took moves into storage; the rest
    (a clash skipped) are removed."""
    for one in staged.values():
        if not one.written:
            continue
        source = files.upload_path( store , one.file.id )
        try:
            if one.used:
                os.replace( source , files.finished_path( store , one.file.id ) )
            else:
                source.unlink( missing_ok=True )
        except OSError as fault:
            print( f"[transfer] could not move the imported file {one.file.id} into place: {fault}" , flush=True )


def remove_staged( store: Store , staged: dict[ str , Staged ] ) -> None:
    """An import that is not kept leaves no bytes."""
    for one in staged.values():
        if one.written:
            files.upload_path( store , one.file.id ).unlink( missing_ok=True )
            files.finished_path( store , one.file.id ).unlink( missing_ok=True )
