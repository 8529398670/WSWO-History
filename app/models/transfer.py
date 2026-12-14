"""Moving one account to another instance (portal contract capability
account_transfer, spec AUTH-79..88): what ProjectPortal's "Move to another
instance" calls, through POST /api/admin/users/{user_id}/export on the source
and POST /api/admin/users/{user_id}/import on the target. The portal relays
the one to the other unchanged, so the two instances never talk. Go's twin is
server/models/transfer.go.

A copy (user_data.py) cannot do this: the two databases have different root
keys and nothing refers across them. So the export writes the account's data
out in the clear as a bundle, a gzip'd tar:

    manifest.json           what is in it (format 1, read_manifest)
    files/<file id>         the plaintext of each of the account's files
    parts/<part>.jsonl      one JSON object per line, one file per part

and the import reads it into an existing account of the other instance as new
records, through the same parts, IDMap and clash rule as a copy. Each part
says how it leaves and enters (UserData.export and import_); a part without
them stays behind and is named under not_transferred.

The export is written as it is read, from one read transaction (Store.reading),
and is never held whole in memory or on disk: each part is read twice in that
snapshot, once to count its lines and bytes for the manifest and the tar
header, then to write them. The import reads the request body as it arrives.
The manifest is checked before anything else is read; each file's bytes are
sealed under a new id and key into uploads/ as they arrive (transfer_files.py);
only then does one write transaction take the records, so the database's one
writer is held for those alone. After the commit the files move into
storage. A failure anywhere takes every staged file back, and a dry run stages
nothing and keeps nothing.

Nothing read from the tar ever names a path on disk: an entry's name is
matched against the two shapes above and used only to look things up, and
files are written under new random ids. Links, directories and anything else
are refused, never followed.
"""
from __future__ import annotations

import json
import queue
import re
import tarfile
import threading
import zlib
from contextlib import ExitStack
from dataclasses import dataclass , field
from typing import Any , BinaryIO , Callable , Iterator

from app.core import config
from app.core.db import BUCKET_USERS , Store , Transaction
from app.core.error_codes import (
    CODE_APP_MISMATCH ,
    CODE_BAD_BUNDLE ,
    CODE_CONFLICT ,
    CODE_FORMAT_UNSUPPORTED ,
    CODE_NOT_FOUND ,
    CODE_TOO_LARGE ,
    CODE_UNKNOWN_PART ,
    Coded ,
)
from app.models import to_iso , utc_now
from app.models import transfer_files
from app.models.user_data import (
    CLASH_SUFFIX ,
    CopyClashModeError ,
    CopyOptions ,
    IDMap ,
    NotCopiedPart ,
    PartReport ,
    UserData ,
    all_parts ,
    valid_clash_mode ,
)
from app.models.users import User , may_act_on_tx , owner_id_tx

# The bundle format this build writes and the newest it reads.
FORMAT = 1
MEDIA_TYPE = "application/x-transfer+gzip"
MANIFEST = "manifest.json"
# The largest manifest.json read, and the longest line of a part.
MANIFEST_MAX = 1024 * 1024
LINE_MAX = 16 * 1024 * 1024
# How much of the body is read, and of the gzip unpacked, at a time.
READ_PIECE = 64 * 1024
# The export hands out its bytes in pieces of about this size, at most
# EXPORT_QUEUE of them ahead of the client, and gives up on a client that has
# taken nothing for EXPORT_STALL_SECONDS.
EXPORT_PIECE = 64 * 1024
EXPORT_QUEUE = 16
EXPORT_STALL_SECONDS = 300

FILE_ENTRY = re.compile( r"files/([A-Za-z0-9_-]{1,128})" )
PART_ENTRY = re.compile( r"parts/([A-Za-z0-9_-]{1,128})\.jsonl" )
PART_NAME = re.compile( r"[A-Za-z0-9_-]{1,128}" )


class BadBundleError( Coded ):
    """Not a well-formed bundle (AUTH-82): a 400 with code bad_bundle."""

    def __init__( self , why: str ) -> None:
        super().__init__( 400 , CODE_BAD_BUNDLE , f"not a bundle this app can read: {why}" )


class FormatUnsupportedError( Coded ):
    def __init__( self , found: int ) -> None:
        super().__init__( 409 , CODE_FORMAT_UNSUPPORTED , f"the bundle is format {found} and this version of the app reads up to {FORMAT}: update the app first" )


class AppMismatchError( Coded ):
    def __init__( self , found: str ) -> None:
        super().__init__( 409 , CODE_APP_MISMATCH , f"the bundle is from {json.dumps( _short( found ) )}, not this app ({config.APP_SLUG})" )


class UnknownPartError( Coded ):
    """A part the bundle has and this app never registered: the source runs a
    newer build. The message names the part."""

    def __init__( self , name: str ) -> None:
        super().__init__( 409 , CODE_UNKNOWN_PART , f"the bundle has records of {name}, which this version of the app does not know: update the app first" )


class TooLargeError( Coded ):
    def __init__( self , limit: int ) -> None:
        super().__init__( 413 , CODE_TOO_LARGE , "the bundle is larger than transfer.max_bytes allows" )


class NoSuchAccountError( Coded ):
    def __init__( self ) -> None:
        super().__init__( 404 , CODE_NOT_FOUND , "no such user" )


class TransferNeverError( Coded ):
    """The account is the owner, an owner seat or a service account."""

    def __init__( self ) -> None:
        super().__init__( 409 , CODE_CONFLICT , "the owner's account, an owner seat and a service account are never exported or imported" )


class _DryRun( Exception ):
    """Ends a dry run's transaction, so nothing it did is kept, carrying what
    it would have done."""

    def __init__( self , report: ImportReport ) -> None:
        super().__init__( "dry run" )
        self.report = report


class _Stopped( Exception ):
    """The client went away from an export."""


def _short( text: str ) -> str:
    """A name from the bundle, made safe to put in a message."""
    text = "".join( character if character.isprintable() else "?" for character in text )
    return text if len( text ) <= 80 else text[ :77 ] + "..."


def account_tx( tx: Transaction , user_id: int , actor_id: int | None ) -> User:
    """The account an export or import acts on, refused as AUTH-80 says: 404
    (NoSuchAccountError), 409 for the owner, an owner seat or a service
    account (TransferNeverError), then the owner ladder (may_act_on_tx)."""
    record = tx.get( BUCKET_USERS , user_id )
    if record is None:
        raise NoSuchAccountError()
    user = User.from_record( record )
    if user.id == owner_id_tx( tx ) or user.is_seat or user.is_service:
        raise TransferNeverError()
    may_act_on_tx( tx , actor_id , user )
    return user


def check_account( store: Store , user_id: int , actor_id: int | None ) -> None:
    """account_tx's refusals alone, from a read."""
    with store.reading() as tx:
        account_tx( tx , user_id , actor_id )


def encode_line( record: dict[ str , Any ] ) -> bytes:
    """One line of a part's file: the record as compact JSON, and a newline."""
    return ( json.dumps( record , ensure_ascii=False , separators=( "," , ":" ) ) + "\n" ).encode()


class PartWriter:
    """What a part's export writes to: out.write(record), once per record,
    each a JSON object. The export counts with one of these before it writes
    with another, so the two runs must write the same records."""

    def __init__( self , emit: Callable[ [ bytes ] , None ] | None = None ) -> None:
        self.records = 0
        self.bytes = 0
        self._emit = emit

    def write( self , record: dict[ str , Any ] ) -> None:
        if not isinstance( record , dict ):
            raise TypeError( "a part's export writes JSON objects (dicts)" )
        line = encode_line( record )
        self.records += 1
        self.bytes += len( line )
        if self._emit is not None:
            self._emit( line )


class PartReader:
    """What a part's import reads from: each record of the part's file in the
    bundle, a dict, in order. Iterate it, or call next() until it answers
    None. A line that is not a JSON object, or more lines than the manifest
    says, is a bad bundle."""

    def __init__( self , name: str , source: Any , expected: int , seen: Callable[ [ dict[ str , Any ] ] , None ] | None = None ) -> None:
        self.name = name
        self.count = 0
        self.expected = expected
        self._source = source
        self._seen = seen

    def __iter__( self ) -> Iterator[ dict[ str , Any ] ]:
        while True:
            record = self.next()
            if record is None:
                return
            yield record

    def next( self ) -> dict[ str , Any ] | None:
        if self._source is None:
            return None
        line = self._source.readline( LINE_MAX + 1 )
        if not line:
            self._source = None
            return None
        if len( line ) > LINE_MAX:
            raise BadBundleError( f"parts/{self.name}.jsonl: a line longer than {LINE_MAX} bytes" )
        try:
            record = json.loads( line )
        except ValueError:
            raise BadBundleError( f"parts/{self.name}.jsonl: line {self.count + 1} is not JSON" ) from None
        if not isinstance( record , dict ):
            raise BadBundleError( f"parts/{self.name}.jsonl: line {self.count + 1} is not a JSON object" )
        self.count += 1
        if self.count > self.expected:
            raise BadBundleError( f"parts/{self.name}.jsonl has more lines than the manifest's {self.expected}" )
        if self._seen is not None:
            self._seen( record )
        return record

    def finish( self ) -> None:
        """Reads what the part's import left, and holds the count to the
        manifest's."""
        while self.next() is not None:
            pass
        if self.count != self.expected:
            raise BadBundleError( f"parts/{self.name}.jsonl has {self.count} lines, the manifest says {self.expected}" )


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


class BundleWriter:
    """A gzip'd tar written as a stream: entries one after another, each
    header ahead of bytes whose length it already says, every piece handed to
    sink as soon as there is enough of it. Nothing is kept but the compressor's
    window."""

    def __init__( self , sink: Callable[ [ bytes ] , None ] , mtime: float ) -> None:
        self._sink = sink
        self._mtime = mtime
        self._zip = zlib.compressobj( 6 , zlib.DEFLATED , 31 )
        self._pending = bytearray()
        self._tar_bytes = 0
        self._left = 0
        self._size = 0

    def begin( self , name: str , size: int ) -> None:
        if self._left:
            raise RuntimeError( "the previous entry is not finished" )
        info = tarfile.TarInfo( name )
        info.size , info.mtime , info.mode , info.type = size , int( self._mtime ) , 0o600 , tarfile.REGTYPE
        self._raw( info.tobuf( tarfile.PAX_FORMAT , "utf-8" , "strict" ) )
        self._left , self._size = size , size

    def write( self , data: bytes ) -> None:
        if len( data ) > self._left:
            raise RuntimeError( "more bytes than the entry's header says" )
        self._left -= len( data )
        self._raw( data )

    def end( self ) -> None:
        if self._left:
            raise RuntimeError( "fewer bytes than the entry's header says" )
        self._raw( b"\0" * ( -self._size % tarfile.BLOCKSIZE ) )

    def add( self , name: str , data: bytes ) -> None:
        self.begin( name , len( data ) )
        self.write( data )
        self.end()

    def close( self ) -> None:
        """The end-of-archive blocks, padded to a whole record as tar(1)
        writes it, and what the compressor still holds."""
        self._raw( b"\0" * ( 2 * tarfile.BLOCKSIZE ) )
        self._raw( b"\0" * ( -self._tar_bytes % tarfile.RECORDSIZE ) )
        self._pending += self._zip.flush()
        self._flush()

    def _raw( self , data: bytes ) -> None:
        self._tar_bytes += len( data )
        self._pending += self._zip.compress( data )
        if len( self._pending ) >= EXPORT_PIECE:
            self._flush()

    def _flush( self ) -> None:
        if self._pending:
            self._sink( bytes( self._pending ) )
            self._pending.clear()


@dataclass
class ExportPlan:
    """What an export holds before it writes a byte: the account, the
    manifest, and each part that moves with its line count and size."""

    user: User
    manifest: dict[ str , Any ]
    parts: list[ tuple[ UserData , int , int ] ] = field( default_factory=list )
    # The account's files whose bytes go in the bundle (transfer_files).
    files: list[ Any ] = field( default_factory=list )

    def part_counts( self ) -> list[ dict[ str , Any ] ]:
        """The manifest's parts: [{name, records}]."""
        return list( self.manifest[ "parts" ] )


def plan_export( tx: Transaction , user_id: int , actor_id: int | None ) -> ExportPlan:
    """Refuses as AUTH-80 says, then reads every part once to count it."""
    user = account_tx( tx , user_id , actor_id )
    plan = ExportPlan( user , {} )
    not_transferred: list[ dict[ str , str ] ] = []
    for part in all_parts():
        reason = part.not_transferred()
        if reason:
            not_transferred.append( { "name": part.name , "reason": reason } )
            continue
        counted = PartWriter()
        part.export( tx , user , counted )
        plan.parts.append( ( part , counted.records , counted.bytes ) )
        if part.name == "files":
            plan.files = transfer_files.account_files( tx , user )
    account: dict[ str , Any ] = { "id": user.id , "display_name": user.display_name , "role": user.role }
    if user.username:
        account[ "username" ] = user.username
    account[ "expires_at" ] = to_iso( user.expires_at )
    plan.manifest = {
        "format": FORMAT ,
        "app": config.APP_SLUG ,
        "exported_at": utc_now().replace( microsecond=0 ).isoformat().replace( "+00:00" , "Z" ) ,
        "account": account ,
        "parts": [ { "name": part.name , "records": records } for part , records , _ in plan.parts ] ,
        "not_transferred": not_transferred ,
    }
    return plan


def write_bundle( tx: Transaction , plan: ExportPlan , out: BundleWriter ) -> None:
    """The bundle, in AUTH-81's order, from the same snapshot plan_export
    read. A part with no records leaves its file out."""
    out.add( MANIFEST , json.dumps( plan.manifest , ensure_ascii=False , indent=2 ).encode() + b"\n" )
    for file in plan.files:
        transfer_files.write_file( tx.store , file , out )
    for part , records , size in plan.parts:
        if not records:
            continue
        out.begin( f"parts/{part.name}.jsonl" , size )
        writer = PartWriter( out.write )
        part.export( tx , plan.user , writer )
        if ( writer.records , writer.bytes ) != ( records , size ):
            raise RuntimeError( f"the {part.name} part wrote other records the second time it was read" )
        out.end()
    out.close()


def export_user_data( store: Store , user_id: int , actor_id: int | None , sink: Callable[ [ bytes ] , None ] , ready: Callable[ [ ExportPlan ] , None ] | None = None ) -> ExportPlan:
    """The whole export, handed to sink a piece at a time, from one read
    transaction. ready hears the plan before the first byte, once every
    refusal has had its say. actor_id is who asks, for the owner rule (None
    for the operator)."""
    with store.reading() as tx:
        plan = plan_export( tx , user_id , actor_id )
        if ready is not None:
            ready( plan )
        write_bundle( tx , plan , BundleWriter( sink , utc_now().timestamp() ) )
    return plan


class ExportStream:
    """An export running in a thread of its own, handed out in pieces as the
    client takes them. The thread holds the read transaction (an SQLite
    connection stays in the thread that opened it) and runs at most
    EXPORT_QUEUE pieces ahead. first() and next_piece() block: call them from
    a worker thread. stop() ends it early, from anywhere."""

    def __init__( self , store: Store , user_id: int , actor_id: int | None ) -> None:
        self._queue: queue.Queue[ tuple[ str , Any ] ] = queue.Queue( maxsize=EXPORT_QUEUE )
        self._stopped = threading.Event()
        self._thread = threading.Thread( target=self._run , args=( store , user_id , actor_id ) , name="export" , daemon=True )
        self._thread.start()

    def _run( self , store: Store , user_id: int , actor_id: int | None ) -> None:
        try:
            export_user_data( store , user_id , actor_id , lambda piece: self._put( ( "bytes" , piece ) ) , lambda plan: self._put( ( "ready" , plan ) ) )
            self._put( ( "end" , None ) )
        except _Stopped:
            pass
        except BaseException as error:  # noqa: BLE001 - handed to whoever is reading
            try:
                self._put( ( "error" , error ) )
            except _Stopped:
                pass

    def _put( self , item: tuple[ str , Any ] ) -> None:
        waited = 0.0
        while not self._stopped.is_set():
            try:
                self._queue.put( item , timeout=0.5 )
                return
            except queue.Full:
                waited += 0.5
                if waited >= EXPORT_STALL_SECONDS:
                    break
        raise _Stopped()

    def first( self ) -> ExportPlan:
        """The plan, or the refusal the export met before writing anything."""
        kind , value = self._queue.get()
        if kind == "error":
            raise value
        return value

    def next_piece( self ) -> bytes | None:
        """The next piece of the bundle, None at its end. A failure part way
        (a file that does not open) raises: the client gets a bundle cut
        short, which no import takes."""
        kind , value = self._queue.get()
        if kind == "error":
            raise value
        return value if kind == "bytes" else None

    def stop( self ) -> None:
        self._stopped.set()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def close( self ) -> None:
        """stop(), then wait for the thread to give its read snapshot back."""
        self.stop()
        self._thread.join( timeout=EXPORT_STALL_SECONDS )


class PipedBundle:
    """An ExportStream read as a file, for an import in the same process
    (account_move.py): the bundle goes from the one to the other a piece at a
    time and is never held whole. A failure of the export reaches the reader
    as it reads."""

    def __init__( self , stream: ExportStream ) -> None:
        self._stream = stream
        self._buffer = b""
        self._ended = False

    def read( self , size: int = -1 ) -> bytes:
        while not self._buffer and not self._ended:
            piece = self._stream.next_piece()
            if piece is None:
                self._ended = True
            else:
                self._buffer = piece
        if size < 0:
            size = len( self._buffer )
        data , self._buffer = self._buffer[ :size ] , self._buffer[ size: ]
        return data


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


class _Limited:
    """The body as sent, refused past limit bytes."""

    def __init__( self , source: BinaryIO , limit: int ) -> None:
        self._source = source
        self._limit = limit
        self.count = 0

    def read( self , size: int ) -> bytes:
        data = self._source.read( size )
        self.count += len( data )
        if self.count > self._limit:
            raise TooLargeError( self._limit )
        return data


class _Gunzip:
    """The body unpacked, a piece at a time however much it unpacks to, and
    refused past limit bytes unpacked: a small body that unpacks huge is
    caught as it grows. A gzip of several members reads as one."""

    def __init__( self , source: _Limited , limit: int ) -> None:
        self._source = source
        self._limit = limit
        self._zip = zlib.decompressobj( 31 )
        self._buffer = bytearray()
        self._started = False
        self._ended = False
        self.count = 0

    def read( self , size: int = -1 ) -> bytes:
        while ( size < 0 or len( self._buffer ) < size ) and not self._ended:
            self._fill()
        if size < 0:
            size = len( self._buffer )
        data = bytes( self._buffer[ :size ] )
        del self._buffer[ :size ]
        return data

    def _fill( self ) -> None:
        try:
            if self._zip.unconsumed_tail:
                out = self._zip.decompress( self._zip.unconsumed_tail , READ_PIECE )
            else:
                raw = self._source.read( READ_PIECE )
                if not raw:
                    if not self._started or not self._zip.eof:
                        raise BadBundleError( "it is not gzip, or it ends early" )
                    self._ended = True
                    return
                if self._zip.eof:
                    # Another gzip member after the first.
                    self._zip = zlib.decompressobj( 31 )
                self._started = True
                out = self._zip.decompress( raw , READ_PIECE )
            while self._zip.eof and self._zip.unused_data:
                rest = self._zip.unused_data
                self._zip = zlib.decompressobj( 31 )
                out += self._zip.decompress( rest , READ_PIECE )
        except zlib.error:
            raise BadBundleError( "it is not gzip" ) from None
        self.count += len( out )
        if self.count > self._limit:
            raise TooLargeError( self._limit )
        self._buffer += out


class _EntryStream:
    """One entry's bytes, with tar's own complaints (a body cut short) said as
    a bad bundle."""

    def __init__( self , source: Any ) -> None:
        self._source = source

    def read( self , size: int = -1 ) -> bytes:
        try:
            return self._source.read( size )
        except ( tarfile.TarError , EOFError , OSError ) as fault:
            raise BadBundleError( f"an entry ends early ({fault})" ) from None

    def readline( self , size: int = -1 ) -> bytes:
        try:
            return self._source.readline( size )
        except ( tarfile.TarError , EOFError , OSError ) as fault:
            raise BadBundleError( f"an entry ends early ({fault})" ) from None


@dataclass
class Manifest:
    format: int
    app: str
    account: dict[ str , Any ]
    # The account's display name, for the clash suffix.
    from_name: str
    # Each part the bundle has, with its line count, in the manifest's order.
    records: dict[ str , int ]
    # What the source left behind: name -> reason.
    not_transferred: dict[ str , str ]


def read_manifest( data: bytes , known: set[ str ] ) -> Manifest:
    """manifest.json checked in AUTH-82's order: it parses, its format is one
    this build reads, it is this app's, it has the right shape, and every
    part it lists is one this app registered."""
    try:
        document = json.loads( data )
    except ValueError:
        raise BadBundleError( "manifest.json does not parse" ) from None
    if not isinstance( document , dict ):
        raise BadBundleError( "manifest.json is not a JSON object" )
    version = document.get( "format" )
    if isinstance( version , bool ) or not isinstance( version , int ) or version < 1:
        raise BadBundleError( "manifest.json has no format" )
    if version > FORMAT:
        raise FormatUnsupportedError( version )
    app = document.get( "app" )
    if not isinstance( app , str ):
        raise BadBundleError( "manifest.json has no app" )
    if app != config.APP_SLUG:
        raise AppMismatchError( app )
    account = document.get( "account" )
    if not isinstance( account , dict ) or not isinstance( account.get( "display_name" ) , str ) or not account[ "display_name" ].strip():
        raise BadBundleError( "manifest.json has no account display_name" )
    parts = document.get( "parts" )
    if not isinstance( parts , list ):
        raise BadBundleError( "manifest.json has no parts" )
    records: dict[ str , int ] = {}
    for entry in parts:
        name = entry.get( "name" ) if isinstance( entry , dict ) else None
        count = entry.get( "records" ) if isinstance( entry , dict ) else None
        if not isinstance( name , str ) or not PART_NAME.fullmatch( name ) or name in records:
            raise BadBundleError( "manifest.json: each part needs a name of its own" )
        if isinstance( count , bool ) or not isinstance( count , int ) or count < 0:
            raise BadBundleError( f"manifest.json: part {name} has no records count" )
        records[ name ] = count
    left = document.get( "not_transferred" , [] )
    if not isinstance( left , list ):
        raise BadBundleError( "manifest.json: not_transferred is not a list" )
    not_transferred: dict[ str , str ] = {}
    for entry in left:
        if not isinstance( entry , dict ) or not isinstance( entry.get( "name" ) , str ) or not isinstance( entry.get( "reason" , "" ) , str ):
            raise BadBundleError( "manifest.json: not_transferred holds {name, reason} objects" )
        not_transferred[ entry[ "name" ] ] = entry.get( "reason" , "" )
    for name in records:
        if name not in known:
            raise UnknownPartError( _short( name ) )
    return Manifest( version , app , account , account[ "display_name" ].strip() , records , not_transferred )


@dataclass
class Entry:
    """A files/ or parts/ entry of the bundle: kind "file" or "part", the id
    or part name its path gives, its size, and its bytes."""

    kind: str
    name: str
    size: int
    stream: _EntryStream


class BundleReader:
    """A bundle read as it arrives, never extracted: the manifest, then each
    entry checked against AUTH-82 before anything reads its bytes."""

    def __init__( self , source: BinaryIO , limit: int ) -> None:
        self.sent = _Limited( source , limit )
        self.unpacked = _Gunzip( self.sent , limit )
        self._tar: tarfile.TarFile | None = None
        self._names: set[ str ] = set()
        self.manifest: Manifest | None = None

    def _next( self ) -> tarfile.TarInfo | None:
        try:
            if self._tar is None:
                self._tar = tarfile.open( fileobj=self.unpacked , mode="r|" )  # type: ignore[call-overload]
            # The first next() answers the member open() already read.
            return self._tar.next()
        except ( tarfile.TarError , EOFError ) as fault:
            raise BadBundleError( f"it is not a tar ({fault})" ) from None

    def _stream( self , member: tarfile.TarInfo ) -> _EntryStream:
        assert self._tar is not None
        try:
            return _EntryStream( self._tar.extractfile( member ) )
        except ( tarfile.TarError , EOFError ) as fault:
            raise BadBundleError( f"{_short(member.name)}: {fault}" ) from None

    def _checked( self , member: tarfile.TarInfo ) -> None:
        if member.type not in ( tarfile.REGTYPE , tarfile.AREGTYPE ):
            raise BadBundleError( f"{_short(member.name)} is not a regular file" )
        if member.name in self._names:
            raise BadBundleError( f"{_short(member.name)} is in it twice" )
        self._names.add( member.name )

    def read_manifest( self , known: set[ str ] ) -> Manifest:
        member = self._next()
        if member is None or member.name != MANIFEST:
            raise BadBundleError( "manifest.json is not its first entry" )
        self._checked( member )
        if member.size > MANIFEST_MAX:
            raise BadBundleError( "manifest.json is too long" )
        self.manifest = read_manifest( self._stream( member ).read() , known )
        return self.manifest

    def entries( self ) -> Iterator[ Entry ]:
        """Every entry after the manifest, in order: files/<id> first, then
        parts/<name>.jsonl for parts the manifest lists. Anything else is a
        bad bundle. An entry's bytes are read before the next is asked for."""
        assert self.manifest is not None
        parts_begun = False
        while True:
            member = self._next()
            if member is None:
                return
            self._checked( member )
            found = FILE_ENTRY.fullmatch( member.name )
            if found:
                if parts_begun:
                    raise BadBundleError( f"{member.name} comes after a part" )
                yield Entry( "file" , found.group( 1 ) , member.size , self._stream( member ) )
                continue
            found = PART_ENTRY.fullmatch( member.name )
            if found:
                if found.group( 1 ) not in self.manifest.records:
                    raise BadBundleError( f"{member.name} is a part the manifest does not list" )
                parts_begun = True
                yield Entry( "part" , found.group( 1 ) , member.size , self._stream( member ) )
                continue
            raise BadBundleError( f"{_short(member.name)} is not manifest.json, files/<id> or parts/<name>.jsonl" )


@dataclass
class ImportOptions( CopyOptions ):
    """CopyOptions for an import, with the bundle's files staged so far, by
    their id in the bundle (transfer_files.Staged): the files part's import
    makes records of them."""

    staged: dict[ str , Any ] = field( default_factory=dict )


@dataclass
class ImportReport:
    """The whole answer (AUTH-86): every part in registration order. A part's
    copied is what it imported."""

    dry_run: bool = False
    from_name: str = ""
    parts: list[ PartReport ] = field( default_factory=list )
    not_transferred: list[ NotCopiedPart ] = field( default_factory=list )


def import_user_data(
    store: Store , user_id: int , actor_id: int | None , source: BinaryIO , options: ImportOptions , limit: int , storage_limit: int = 0 ,
    into: Callable[ [ Transaction ] , User ] | None = None ,
) -> ImportReport:
    """Reads a bundle from source into user_id's account: every part in one
    transaction, all of it or none. limit is transfer.max_bytes, for the body
    as sent and unpacked; storage_limit the instance's storage_bytes (0 for
    none), which the files staged count against. Refusals: CopyClashModeError,
    then account_tx's, then the bundle's (BadBundleError, FormatUnsupportedError,
    AppMismatchError, UnknownPartError, TooLargeError) and the instance's
    quota. A part's exception passes through, after everything is undone.

    into, when given, answers the receiving account inside the import's
    transaction instead of user_id: account_move.py makes a new one there
    (INST-43), so it exists only if the import commits."""
    if not valid_clash_mode( options.on_name_clash ):
        raise CopyClashModeError()
    options.on_name_clash = options.on_name_clash or CLASH_SUFFIX
    options.staged = {}
    if into is None:
        check_account( store , user_id , actor_id )

        def into( tx: Transaction ) -> User:
            return account_tx( tx , user_id , actor_id )

    try:
        report = _import( store , into , BundleReader( source , limit ) , options , storage_limit )
    except _DryRun as dry:
        transfer_files.remove_staged( store , options.staged )
        return dry.report
    except BaseException:
        transfer_files.remove_staged( store , options.staged )
        raise
    transfer_files.keep_staged( store , options.staged )
    return report


def _import( store: Store , into: Callable[ [ Transaction ] , User ] , bundle: BundleReader , options: ImportOptions , storage_limit: int ) -> ImportReport:
    known = { part.name: part for part in all_parts() }
    manifest = bundle.read_manifest( set( known ) )
    options.from_name = manifest.from_name
    done: dict[ str , PartReport ] = {}
    named: dict[ str , int ] = {}
    seen: set[ str ] = set()
    ids = IDMap()
    room = transfer_files.Room( store , storage_limit )

    def name_file( record: dict[ str , Any ] ) -> None:
        file_id , size = record.get( "id" ) , record.get( "size" )
        if not isinstance( file_id , str ) or isinstance( size , bool ) or not isinstance( size , int ):
            raise BadBundleError( "parts/files.jsonl: a file record needs an id and a size" )
        named[ file_id ] = size

    with ExitStack() as held:
        tx: Transaction | None = None
        user: User | None = None
        for entry in bundle.entries():
            if entry.kind == "file":
                transfer_files.stage( store , entry.name , entry.size , entry.stream , options , room )
                continue
            if tx is None:
                # The records' one write transaction, only now that every
                # file's bytes are staged.
                tx = held.enter_context( store.transaction() )
                user = into( tx )
            assert user is not None
            seen.add( entry.name )
            reader = PartReader( entry.name , entry.stream , manifest.records[ entry.name ] , name_file if entry.name == "files" else None )
            part = known[ entry.name ]
            if part.transferable():
                assert part.import_ is not None
                report = part.import_( tx , user , reader , ids , options )
                report.name = part.name
                done[ part.name ] = report
            reader.finish()
        if tx is None:
            # A bundle with no part files: the account is still checked, or
            # made, in a transaction of its own.
            tx = held.enter_context( store.transaction() )
            into( tx )
        for name , count in manifest.records.items():
            if count and name not in seen:
                raise BadBundleError( f"the manifest says {name} has {count} records, and parts/{name}.jsonl is missing" )
        for file_id , staged in options.staged.items():
            if file_id not in named:
                raise BadBundleError( f"files/{_short(file_id)}: no file record names it" )
            if named[ file_id ] != staged.size:
                raise BadBundleError( f"files/{_short(file_id)} is {staged.size} bytes, its record says {named[file_id]}" )
        report = _report( manifest , done , options.dry_run )
        if options.dry_run:
            raise _DryRun( report )
    return report


def _report( manifest: Manifest , done: dict[ str , PartReport ] , dry_run: bool ) -> ImportReport:
    """AUTH-86's reply: each part this app moves, in registration order,
    unless the source left it behind; and what stays behind, with why."""
    report = ImportReport( dry_run=dry_run , from_name=manifest.from_name )
    for part in all_parts():
        reason = part.not_transferred()
        if not reason and part.name not in manifest.records and part.name in manifest.not_transferred:
            reason = manifest.not_transferred[ part.name ] or "not transferred"
        if reason:
            report.not_transferred.append( NotCopiedPart( part.name , reason ) )
            continue
        report.parts.append( done.get( part.name ) or PartReport( name=part.name ) )
    return report
