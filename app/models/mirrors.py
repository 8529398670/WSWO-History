"""Mirrors keep one account's data copied into another, and keep the copies
current (portal contract capability user_data_mirror, spec AUTH-69..76): so
one account can gather what several others make, without anyone copying it by
hand. An admin sets one up between two accounts; the people are not told. Go's
twin is server/models/mirror.go.

A mirror is built on the parts a copy uses (user_data.py). A part that can be
mirrored has a mirror part (MirrorPart): it lists one account's records,
writes one, and deletes one. The engine here does the rest, the same for
every part:

- A record the source makes is copied to the target (with the clash rule for
  its name), and a link remembers which copy is whose.
- A change to the source is written to the copy; a delete deletes it. Soft
  deletes and restores are ordinary changes.
- Two-way, the same goes the other way; when both sides changed since the
  last sync, the one with the later updated_at wins (the source when neither
  has one), and the sync counts a conflict.
- One-way, a copy the target deletes stays deleted (the link is dropped), and
  a change the target makes to a copy is overwritten by the source's next
  change.
- A record that arrived through a mirror is never mirrored onward, so mirrors
  do not chain (A to B to C) or loop (A to B to A).

A sync runs every part of one mirror in one transaction. The "mirrors" job
syncs every mirror every 30 seconds (core/housekeeping.py), and an admin can
sync one at once.

Records are the parts' own dicts, and an id is text here whether the part
stores it as a number or a string.
"""
from __future__ import annotations

import copy as copy_module
import hashlib
import json
from dataclasses import dataclass , field
from datetime import datetime
from typing import Any , Callable , Protocol

from app.core import encryption
from app.core.db import BUCKET_MIRROR_LINKS , BUCKET_MIRRORS , BUCKET_USERS , Record , Store , Transaction
from app.models import from_iso , to_iso , utc_now
from app.models.user_data import (
    CLASH_SKIP ,
    CLASH_SUFFIX ,
    DEFAULT_NAME_MAX ,
    CopyClashModeError ,
    CopyNeverError ,
    CopyNoSuchUserError ,
    CopySameAccountError ,
    all_parts ,
    name_key ,
    suffixed_name ,
    valid_clash_mode ,
)
from app.models.users import User , may_act_on_tx , owner_id_tx

class MirrorSkip( Exception ):
    """A part saying a record cannot be copied now: counted as skipped, and
    tried again next sync."""


class MirrorExistsError( Exception ):
    """A 409 (code conflict)."""

    def __init__( self ) -> None:
        super().__init__( "these two accounts already have a mirror between them" )


class MirrorNotFoundError( LookupError ):
    def __init__( self ) -> None:
        super().__init__( "mirror not found" )


class MirrorNeverError( CopyNeverError ):
    """Either account is the owner, an owner seat or a service account: a 409
    (code conflict)."""

    def __init__( self ) -> None:
        Exception.__init__( self , "the owner's account, an owner seat and a service account are never mirrored to or from" )


class MirrorSyncError( Exception ):
    """A part failed during a sync. The message is kept on the mirror."""


@dataclass
class MirrorFields:
    """Where a part's records keep their owner and name."""

    # Empty is user_id and name; name_field "-" is a record with no name,
    # which never clashes.
    user_field: str = ""
    name_field: str = ""
    # Makes a name for a copy whose name the other side already has, asking
    # taken; None is the copy's suffix (" (from Alice)"), cut to 80
    # characters.
    rename: Callable[ [ str , str , Callable[ [ str ] , bool ] ] , str ] | None = None


class MirrorPart( Protocol ):
    """What a part does for a mirror. Every method runs inside the sync's
    transaction."""

    def fields( self ) -> MirrorFields: ...

    def list( self , tx: Transaction , user: User ) -> dict[ str , Record ]:
        """user's records, by id, deleted ones included."""
        ...

    def write( self , tx: Transaction , user: User , record_id: str , record: Record , sync: "MirrorSync" ) -> tuple[ str , Record ]:
        """Stores record as user's: a new record when record_id is "", else
        over the record record_id. The engine has already set the name; the
        part sets the id and owner, keeps what it must not take from the
        other side, and answers (the id, what it stored). MirrorSkip leaves
        the record out of this sync."""
        ...

    def delete( self , tx: Transaction , user: User , record: Record , sync: "MirrorSync" ) -> None: ...


@dataclass
class MirrorLink:
    """Pairs a record on the source side (a) with its copy, or original, on
    the target side (b). origin says which side made it."""

    mirror_id: int
    part: str
    a: str
    b: str = ""
    a_hash: str = ""
    b_hash: str = ""
    a_name: str = ""
    b_name: str = ""
    origin: str = "a"
    # One-way, the target deleted its copy, which stays deleted.
    dropped: bool = False

    def key( self ) -> str:
        return f"{self.mirror_id:020d}|{self.part}|{self.a}"

    def to_record( self ) -> Record:
        return {
            "mirror_id": self.mirror_id ,
            "part": self.part ,
            "a": self.a ,
            "b": self.b ,
            "a_hash": self.a_hash ,
            "b_hash": self.b_hash ,
            "a_name": self.a_name ,
            "b_name": self.b_name ,
            "origin": self.origin ,
            "dropped": self.dropped ,
        }

    @classmethod
    def from_record( cls , record: Record ) -> "MirrorLink":
        return cls(
            mirror_id=record[ "mirror_id" ] , part=record[ "part" ] , a=record[ "a" ] , b=record[ "b" ] ,
            a_hash=record.get( "a_hash" , "" ) , b_hash=record.get( "b_hash" , "" ) ,
            a_name=record.get( "a_name" , "" ) , b_name=record.get( "b_name" , "" ) ,
            origin=record.get( "origin" , "a" ) , dropped=bool( record.get( "dropped" , False ) ) ,
        )


@dataclass
class MirrorPartReport:
    """What one sync did in one part."""

    name: str = ""
    copied: int = 0
    updated: int = 0
    deleted: int = 0
    conflicts: int = 0
    skipped: int = 0

    def to_record( self ) -> Record:
        return {
            "name": self.name , "copied": self.copied , "updated": self.updated ,
            "deleted": self.deleted , "conflicts": self.conflicts , "skipped": self.skipped ,
        }


@dataclass
class Mirror:
    """One mirror between two accounts."""

    from_user_id: int
    to_user_id: int
    two_way: bool = False
    on_name_clash: str = CLASH_SUFFIX
    created_by: int = 0
    created_at: datetime = field( default_factory=utc_now )
    id: int = 0
    last_sync_at: datetime | None = None
    last_report: list[ Record ] = field( default_factory=list )
    not_mirrored: list[ Record ] = field( default_factory=list )
    last_error: str = ""

    def to_record( self ) -> Record:
        return {
            "id": self.id ,
            "from_user_id": self.from_user_id ,
            "to_user_id": self.to_user_id ,
            "two_way": self.two_way ,
            "on_name_clash": self.on_name_clash ,
            "created_by": self.created_by ,
            "created_at": to_iso( self.created_at ) ,
            "last_sync_at": to_iso( self.last_sync_at ) ,
            "last_report": self.last_report ,
            "not_mirrored": self.not_mirrored ,
            "last_error": self.last_error ,
        }

    @classmethod
    def from_record( cls , record: Record ) -> "Mirror":
        return cls(
            id=record[ "id" ] ,
            from_user_id=record[ "from_user_id" ] ,
            to_user_id=record[ "to_user_id" ] ,
            two_way=bool( record.get( "two_way" , False ) ) ,
            on_name_clash=record.get( "on_name_clash" , CLASH_SUFFIX ) ,
            created_by=record.get( "created_by" ) or 0 ,
            created_at=from_iso( record[ "created_at" ] ) ,
            last_sync_at=from_iso( record.get( "last_sync_at" ) ) ,
            last_report=record.get( "last_report" ) or [] ,
            not_mirrored=record.get( "not_mirrored" ) or [] ,
            last_error=record.get( "last_error" , "" ) ,
        )


class MirrorSync:
    """What a part is told while a mirror syncs."""

    def __init__( self , mirror: Mirror , links: dict[ str , MirrorLink ] , undo: list[ Callable[ [] , None ] ] , after: list[ Callable[ [] , None ] ] ) -> None:
        # The display name of the account the record came from.
        self.from_name = ""
        self.mirror = mirror
        self.towards = 0
        self.links = links
        self._undo = undo
        self._after = after

    def other( self , part: str , record_id: str ) -> str | None:
        """The id, on the side being written, of the record record_id of part
        on the other side, when the mirror has linked the two: so a record
        that points at another (a playlist's songs) can point at the copy.
        None when it is not linked."""
        for link in self.links.values():
            if link.part != part or link.dropped:
                continue
            if self.towards == self.mirror.to_user_id and link.a == record_id:
                return link.b
            if self.towards == self.mirror.from_user_id and link.b == record_id:
                return link.a
        return None

    def undo( self , action: Callable[ [] , None ] ) -> None:
        """Runs action when the sync is not kept."""
        self._undo.append( action )

    def after( self , action: Callable[ [] , None ] ) -> None:
        """Runs action once the sync is kept: a part that deletes bytes
        outside the database does it there."""
        self._after.append( action )


# ---------------------------------------------------------------------------
# the operations
# ---------------------------------------------------------------------------


def create_mirror( store: Store , from_id: int , to_id: int , two_way: bool , on_name_clash: str , actor_id: int | None ) -> Mirror:
    """Sets up a mirror and runs its first sync, in one transaction. Refusals
    are copy_user_data's (CopySameAccountError, CopyClashModeError,
    CopyNoSuchUserError, CopyNeverError, may_act_on_tx's), plus
    MirrorExistsError for two accounts that already have one in either
    direction."""
    if from_id == to_id:
        raise CopySameAccountError()
    if not valid_clash_mode( on_name_clash ):
        raise CopyClashModeError()
    mirror = Mirror( from_user_id=from_id , to_user_id=to_id , two_way=two_way , on_name_clash=on_name_clash or CLASH_SUFFIX , created_by=actor_id or 0 )

    def work( tx: Transaction , undo: list[ Callable[ [] , None ] ] , after: list[ Callable[ [] , None ] ] ) -> None:
        _accounts( tx , from_id , to_id , actor_id )
        for other in _list_mirrors( tx ):
            if ( other.from_user_id == from_id and other.to_user_id == to_id ) or ( other.from_user_id == to_id and other.to_user_id == from_id ):
                raise MirrorExistsError()
        mirror.id = tx.next_sequence( BUCKET_MIRRORS )
        _sync_mirror( tx , mirror , undo , after )

    _run( store , work )
    return mirror


def sync_mirror( store: Store , mirror_id: int ) -> Mirror:
    """Brings one mirror up to date now. A failure is kept on the mirror
    (last_error) and raised."""
    holder: list[ Mirror ] = []

    def work( tx: Transaction , undo: list[ Callable[ [] , None ] ] , after: list[ Callable[ [] , None ] ] ) -> None:
        record = tx.get( BUCKET_MIRRORS , mirror_id )
        if record is None:
            raise MirrorNotFoundError()
        mirror = Mirror.from_record( record )
        holder.append( mirror )
        _sync_mirror( tx , mirror , undo , after )

    try:
        _run( store , work )
    except MirrorNotFoundError:
        raise
    except Exception as error:
        message = str( error )

        def keep( record: Record ) -> None:
            record[ "last_error" ] = message

        store.update_value( BUCKET_MIRRORS , mirror_id , keep )
        raise
    return holder[ 0 ]


def sync_all_mirrors( store: Store ) -> tuple[ int , str ]:
    """Syncs every mirror in store, each on its own, for the "mirrors" job.
    One failing does not stop the rest. Answers (how many synced, the errors
    joined, empty for none)."""
    synced , errors = 0 , []
    for mirror in list_mirrors( store ):
        try:
            sync_mirror( store , mirror.id )
        except Exception as error:  # noqa: BLE001 -- the next mirror still syncs
            errors.append( f"mirror {mirror.id}: {error}" )
            continue
        synced += 1
    return synced , "; ".join( errors )


def list_mirrors( store: Store , user_id: int = 0 ) -> list[ Mirror ]:
    """Every mirror, or those user_id is on either side of."""
    found = [ Mirror.from_record( record ) for _ , record in store.all( BUCKET_MIRRORS ) ]
    return [ mirror for mirror in found if user_id == 0 or user_id in ( mirror.from_user_id , mirror.to_user_id ) ]


def delete_mirror( store: Store , mirror_id: int , remove_copies: bool , actor_id: int | None ) -> tuple[ Mirror , int ]:
    """Ends a mirror. Its copies stay, as ordinary records of their accounts,
    unless remove_copies: then every copy it made is deleted too, on whichever
    side it was made. Answers (the mirror, how many copies were removed)."""
    result: list[ Any ] = []

    def work( tx: Transaction , undo: list[ Callable[ [] , None ] ] , after: list[ Callable[ [] , None ] ] ) -> None:
        record = tx.get( BUCKET_MIRRORS , mirror_id )
        if record is None:
            raise MirrorNotFoundError()
        mirror = Mirror.from_record( record )
        from_user , to_user = _get_user( tx , mirror.from_user_id ) , _get_user( tx , mirror.to_user_id )
        for user in ( from_user , to_user ):
            if user is not None:
                may_act_on_tx( tx , actor_id , user )
        links = _links( tx , mirror.id )
        removed = 0
        if remove_copies:
            sync = MirrorSync( mirror , {} , undo , after )
            for part in all_parts():
                if part.mirror is None:
                    continue
                for side in ( from_user , to_user ):
                    if side is None:
                        continue
                    records = part.mirror.list( tx , side )
                    for link in links:
                        if link.part != part.name or link.dropped:
                            continue
                        copy_id = link.a if link.origin == "b" else link.b
                        if ( link.origin == "a" ) != ( side.id == mirror.to_user_id ):
                            continue
                        if copy_id in records:
                            sync.towards = side.id
                            part.mirror.delete( tx , side , records[ copy_id ] , sync )
                            removed += 1
        for link in links:
            tx.delete( BUCKET_MIRROR_LINKS , link.key() )
        tx.delete( BUCKET_MIRRORS , mirror.id )
        result.extend( [ mirror , removed ] )

    _run( store , work )
    return result[ 0 ] , result[ 1 ]


def delete_mirrors_for_user_tx( tx: Transaction , user_id: int ) -> None:
    """Ends every mirror an account is on, inside delete_user. The copies stay
    with the other account."""
    for mirror in _list_mirrors( tx ):
        if user_id not in ( mirror.from_user_id , mirror.to_user_id ):
            continue
        for link in _links( tx , mirror.id ):
            tx.delete( BUCKET_MIRROR_LINKS , link.key() )
        tx.delete( BUCKET_MIRRORS , mirror.id )


def _run( store: Store , work: Callable[ [ Transaction , list[ Callable[ [] , None ] ] , list[ Callable[ [] , None ] ] ] , None ] ) -> None:
    """Runs work in one write transaction, then the after functions if it was
    kept, or the undo ones if not."""
    undo: list[ Callable[ [] , None ] ] = []
    after: list[ Callable[ [] , None ] ] = []
    try:
        with store.transaction() as tx:
            work( tx , undo , after )
    except BaseException:
        for action in reversed( undo ):
            action()
        raise
    for action in after:
        action()


def _get_user( tx: Transaction , user_id: int ) -> User | None:
    record = tx.get( BUCKET_USERS , user_id )
    return None if record is None else User.from_record( record )


def _accounts( tx: Transaction , from_id: int , to_id: int , actor_id: int | None ) -> tuple[ User , User ]:
    """Loads both accounts and holds them to copy-from's rules (AUTH-56):
    neither is the owner, an owner seat or a service account, and the owner
    rule applies to both."""
    from_user , to_user = _get_user( tx , from_id ) , _get_user( tx , to_id )
    if from_user is None or to_user is None:
        raise CopyNoSuchUserError()
    owner_id = owner_id_tx( tx )
    for user in ( from_user , to_user ):
        if user.id == owner_id or user.is_seat or user.is_service:
            raise MirrorNeverError()
    for user in ( from_user , to_user ):
        may_act_on_tx( tx , actor_id , user )
    return from_user , to_user


def _list_mirrors( tx: Transaction ) -> list[ Mirror ]:
    return [ Mirror.from_record( record ) for _ , record in tx.all( BUCKET_MIRRORS ) ]


def _links( tx: Transaction , mirror_id: int = 0 ) -> list[ MirrorLink ]:
    found = [ MirrorLink.from_record( record ) for _ , record in tx.all( BUCKET_MIRROR_LINKS ) ]
    return [ link for link in found if mirror_id == 0 or link.mirror_id == mirror_id ]


# ---------------------------------------------------------------------------
# the sync
# ---------------------------------------------------------------------------


@dataclass
class _Side:
    """One account's records in one part while a part syncs."""

    user: User
    records: dict[ str , Record ]


def _arrived_key( user_id: int , part: str , record_id: str ) -> str:
    return f"{user_id}|{part}|{record_id}"


def _sync_mirror( tx: Transaction , mirror: Mirror , undo: list[ Callable[ [] , None ] ] , after: list[ Callable[ [] , None ] ] ) -> None:
    """One sync of mirror, every part, inside tx; it stores the mirror with its
    report."""
    from_user , to_user = _get_user( tx , mirror.from_user_id ) , _get_user( tx , mirror.to_user_id )
    if from_user is None or to_user is None:
        raise CopyNoSuchUserError()
    own: dict[ str , MirrorLink ] = {}
    # Every record, by account and part, that a mirror made: never mirrored
    # onward.
    arrived: set[ str ] = set()
    sides = { each.id: ( each.from_user_id , each.to_user_id ) for each in _list_mirrors( tx ) }
    for link in _links( tx ):
        if link.mirror_id == mirror.id:
            own[ link.key() ] = link
            continue
        pair = sides.get( link.mirror_id , ( 0 , 0 ) )
        if link.origin == "a":
            arrived.add( _arrived_key( pair[ 1 ] , link.part , link.b ) )
        else:
            arrived.add( _arrived_key( pair[ 0 ] , link.part , link.a ) )
    sync = MirrorSync( mirror , own , undo , after )
    report: list[ Record ] = []
    not_mirrored: list[ Record ] = []
    for part in all_parts():
        if part.mirror is None:
            reason = part.not_mirrored or part.not_copied or "not mirrored"
            not_mirrored.append( { "name": part.name , "reason": reason } )
            continue
        try:
            done = _sync_part( tx , mirror , part , from_user , to_user , sync , arrived )
        except Exception as error:
            raise MirrorSyncError( f"mirroring {part.name}: {error}" ) from error
        done.name = part.name
        report.append( done.to_record() )
    mirror.last_sync_at , mirror.last_report , mirror.not_mirrored , mirror.last_error = utc_now() , report , not_mirrored , ""
    tx.put( BUCKET_MIRRORS , mirror.id , mirror.to_record() )


def _sync_part( tx: Transaction , mirror: Mirror , part: Any , from_user: User , to_user: User , sync: MirrorSync , arrived: set[ str ] ) -> MirrorPartReport:
    """The rules in the module comment, for one part."""
    fields = _filled( part.mirror.fields() )
    a , b = _Side( from_user , part.mirror.list( tx , from_user ) ) , _Side( to_user , part.mirror.list( tx , to_user ) )
    report = MirrorPartReport()
    keys = sorted( key for key , link in sync.links.items() if link.part == part.name )
    linked_a: set[ str ] = set()
    linked_b: set[ str ] = set()
    for key in keys:
        link = sync.links[ key ]
        linked_a.add( link.a )
        linked_b.add( link.b )
        a_record , b_record = a.records.get( link.a ) , b.records.get( link.b )
        if link.dropped:
            if a_record is None:
                _drop_link( tx , sync , link )
        elif a_record is None and b_record is None:
            _drop_link( tx , sync , link )
        elif a_record is None:
            sync.towards = to_user.id
            part.mirror.delete( tx , to_user , b_record , sync )
            _drop_link( tx , sync , link )
            report.deleted += 1
        elif b_record is None and mirror.two_way:
            sync.towards = from_user.id
            part.mirror.delete( tx , from_user , a_record , sync )
            _drop_link( tx , sync , link )
            report.deleted += 1
        elif b_record is None:
            link.dropped = True
            tx.put( BUCKET_MIRROR_LINKS , link.key() , link.to_record() )
        else:
            _sync_pair( tx , mirror , part , fields , a , b , link , sync , report )
    _copy_new( tx , mirror , part , fields , a , b , "a" , linked_a , linked_b , sync , arrived , report )
    if mirror.two_way:
        _copy_new( tx , mirror , part , fields , b , a , "b" , linked_b , linked_a , sync , arrived , report )
    return report


def _filled( fields: MirrorFields ) -> MirrorFields:
    return MirrorFields( fields.user_field or "user_id" , fields.name_field or "name" , fields.rename )


def _drop_link( tx: Transaction , sync: MirrorSync , link: MirrorLink ) -> None:
    sync.links.pop( link.key() , None )
    tx.delete( BUCKET_MIRROR_LINKS , link.key() )


def _sync_pair(
    tx: Transaction , mirror: Mirror , part: Any , fields: MirrorFields , a: _Side , b: _Side , link: MirrorLink , sync: MirrorSync , report: MirrorPartReport
) -> None:
    """Brings a linked pair level: whichever side changed since the last sync
    is written over the other."""
    a_record , b_record = a.records[ link.a ] , b.records[ link.b ]
    a_hash , a_name = _hash( a_record , fields ) , _name( a_record , fields )
    b_hash , b_name = _hash( b_record , fields ) , _name( b_record , fields )
    a_changed = a_hash != link.a_hash or a_name != link.a_name
    b_changed = b_hash != link.b_hash or b_name != link.b_name
    if not mirror.two_way and not a_changed:
        b_changed = False
    if not a_changed and not b_changed:
        # One-way, a change the target made to its copy is only noted: the
        # source's next change overwrites it.
        if b_hash != link.b_hash or b_name != link.b_name:
            link.b_hash , link.b_name = b_hash , b_name
            tx.put( BUCKET_MIRROR_LINKS , link.key() , link.to_record() )
        return
    a_wins = a_changed
    if a_changed and b_changed and mirror.two_way:
        report.conflicts += 1
        a_wins = _later_or_equal( a_record , b_record )
    winner , loser = a , b
    winner_id , loser_id , name_changed = link.a , link.b , a_name != link.a_name
    if not a_wins:
        winner , loser = b , a
        winner_id , loser_id , name_changed = link.b , link.a , b_name != link.b_name
    record = copy_module.deepcopy( winner.records[ winner_id ] )
    name = _name( loser.records[ loser_id ] , fields )
    if name_changed:
        name , _ = _free_name( mirror , fields , _name( record , fields ) , loser , loser_id , winner.user.display_name )
    _set_name( record , fields , name )
    sync.towards = loser.user.id
    sync.from_name = winner.user.display_name
    try:
        _ , stored = part.mirror.write( tx , loser.user , loser_id , record , sync )
    except MirrorSkip:
        report.skipped += 1
        return
    loser.records[ loser_id ] = stored
    report.updated += 1
    link.a_hash , link.a_name = _hash( a.records[ link.a ] , fields ) , _name( a.records[ link.a ] , fields )
    link.b_hash , link.b_name = _hash( b.records[ link.b ] , fields ) , _name( b.records[ link.b ] , fields )
    tx.put( BUCKET_MIRROR_LINKS , link.key() , link.to_record() )


def _copy_new(
    tx: Transaction , mirror: Mirror , part: Any , fields: MirrorFields , source: _Side , target: _Side , origin: str ,
    linked: set[ str ] , target_linked: set[ str ] , sync: MirrorSync , arrived: set[ str ] , report: MirrorPartReport ,
) -> None:
    """Copies every record of source's that no link knows, that is not deleted
    and did not arrive through a mirror, to target. linked and target_linked
    are the ids links already know on each side; a copy made here joins
    target_linked, so the other direction leaves it be."""
    for record_id in sorted( source.records ):
        record = source.records[ record_id ]
        if record_id in linked or _arrived_key( source.user.id , part.name , record_id ) in arrived or _deleted( record ):
            continue
        name , free = _free_name( mirror , fields , _name( record , fields ) , target , "" , source.user.display_name )
        if not free:
            report.skipped += 1
            continue
        copied = copy_module.deepcopy( record )
        _set_name( copied , fields , name )
        sync.towards = target.user.id
        sync.from_name = source.user.display_name
        try:
            new_id , stored = part.mirror.write( tx , target.user , "" , copied , sync )
        except MirrorSkip:
            report.skipped += 1
            continue
        target.records[ new_id ] = stored
        target_linked.add( new_id )
        link = MirrorLink( mirror_id=mirror.id , part=part.name , a="" , origin=origin )
        if origin == "a":
            link.a , link.b = record_id , new_id
            link.a_hash , link.a_name = _hash( record , fields ) , _name( record , fields )
            link.b_hash , link.b_name = _hash( stored , fields ) , _name( stored , fields )
        else:
            link.a , link.b = new_id , record_id
            link.a_hash , link.a_name = _hash( stored , fields ) , _name( stored , fields )
            link.b_hash , link.b_name = _hash( record , fields ) , _name( record , fields )
        sync.links[ link.key() ] = link
        tx.put( BUCKET_MIRROR_LINKS , link.key() , link.to_record() )
        report.copied += 1


def _free_name( mirror: Mirror , fields: MirrorFields , name: str , target: _Side , own_id: str , source_name: str ) -> tuple[ str , bool ]:
    """name, or a name for it the target side does not have (other than the
    record own_id), by the mirror's clash rule. The second answer is False
    when the rule is skip and the name is taken."""
    if fields.name_field == "-":
        return name , True
    taken = { name_key( _name( record , fields ) ) for record_id , record in target.records.items() if record_id != own_id and not _deleted( record ) }
    if name_key( name ) not in taken:
        return name , True
    if mirror.on_name_clash == CLASH_SKIP:
        return name , False

    def is_taken( candidate: str ) -> bool:
        return name_key( candidate ) in taken

    if fields.rename is not None:
        return fields.rename( name , source_name , is_taken ) , True
    return suffixed_name( name , "" , source_name , lambda text: len( text ) <= DEFAULT_NAME_MAX , is_taken ) , True


def _hash( record: Record , fields: MirrorFields ) -> str:
    """What says a record changed: its fields but the id, owner and name, as
    JSON with the keys in order."""
    body = { key: value for key , value in record.items() if key not in ( "id" , fields.user_field , fields.name_field ) }
    return hashlib.sha256( json.dumps( body , separators=( "," , ":" ) , sort_keys=True ).encode() ).hexdigest()


def _name( record: Record , fields: MirrorFields ) -> str:
    if fields.name_field == "-":
        return ""
    value = record.get( fields.name_field , "" )
    return value if isinstance( value , str ) else ""


def _set_name( record: Record , fields: MirrorFields , name: str ) -> None:
    if fields.name_field != "-":
        record[ fields.name_field ] = name


def _deleted( record: Record ) -> bool:
    return record.get( "deleted_at" ) is not None


def _later_or_equal( a: Record , b: Record ) -> bool:
    """True when a's updated_at is not before b's, or either has none: the
    source wins a tie."""
    try:
        a_time , b_time = from_iso( a[ "updated_at" ] ) , from_iso( b[ "updated_at" ] )
        return not b_time > a_time
    except ( KeyError , TypeError , ValueError ):
        return True


# ---------------------------------------------------------------------------
# the generic mirror part, for register_user_data_records
# ---------------------------------------------------------------------------


class RecordsMirror:
    """A bucket of records with an id (a next_sequence number or a random
    string), an owner and a name: the mirror part of
    user_data.register_user_data_records."""

    def __init__( self , bucket: str , user_field: str = "user_id" , name_field: str = "name" , name_max: int = DEFAULT_NAME_MAX ) -> None:
        self.bucket = bucket
        self.user_field = user_field or "user_id"
        self.name_field = name_field or "name"
        self.name_max = name_max if name_max > 0 else DEFAULT_NAME_MAX

    def fields( self ) -> MirrorFields:
        def rename( name: str , source_name: str , taken: Callable[ [ str ] , bool ] ) -> str:
            return suffixed_name( name , "" , source_name , lambda text: len( text ) <= self.name_max , taken )

        return MirrorFields( self.user_field , self.name_field , rename )

    def list( self , tx: Transaction , user: User ) -> dict[ str , Record ]:
        return { str( record[ "id" ] ): record for _ , record in tx.all( self.bucket ) if record.get( self.user_field ) == user.id }

    def write( self , tx: Transaction , user: User , record_id: str , record: Record , sync: MirrorSync ) -> tuple[ str , Record ]:
        stored = copy_module.deepcopy( record )
        textual = isinstance( record[ "id" ] , str )
        new_id = record_id
        if not new_id and textual:
            new_id = encryption.url_token( 12 )
        if not new_id:
            new_id = str( tx.next_sequence( self.bucket ) )
        key: int | str = new_id if textual else int( new_id )
        stored[ "id" ] = key
        stored[ self.user_field ] = user.id
        tx.put( self.bucket , key , stored )
        return new_id , stored

    def delete( self , tx: Transaction , user: User , record: Record , sync: MirrorSync ) -> None:
        tx.delete( self.bucket , record[ "id" ] )
