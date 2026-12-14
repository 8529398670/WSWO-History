"""Moving one account to another instance of this container (portal contract
capability account_move, spec INST-42..46): ProjectPortal's "Move to another
instance" when both instances are in one container, through POST
/api/owner/instances/{iid}/users/{user_id}/move. Go's twin is
server/models/move.go.

It is transfer.py's export piped straight into its import inside the process:
the export runs in a thread of its own (transfer.ExportStream, holding the
source's read snapshot) and the import reads it as it is written
(transfer.PipedBundle), so the bundle is never written to disk or sent
anywhere, and transfer.max_bytes does not apply. Every other rule of the
import holds: new ids through the id map, the clash rule, files sealed again
under the target's keys, all parts in one target transaction.

Either side failing stops the other: an export failure reaches the import as
it reads, which takes back what it staged; an import failure closes the
export, which lets its snapshot go. The source is deleted only after the
target's transaction has committed, in a transaction of its own.
"""
from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import ExitStack , contextmanager
from dataclasses import dataclass , field
from typing import Any

from app.core import instances
from app.core.db import BUCKET_USERS , Store , Transaction
from app.core.error_codes import (
    CODE_CONFLICT ,
    CODE_INSTANCE_FULL ,
    CODE_INSTANCE_OFFLINE ,
    CODE_INSTANCE_PURGED ,
    CODE_INVALID ,
    CODE_NOT_FOUND ,
    CODE_OWNER_SEAT ,
    Coded ,
)
from app.models import credentials , transfer , users
from app.models.user_data import valid_clash_mode
from app.models.users import User

log = logging.getLogger( __name__ )


class MoveRefusal( Coded ):
    """One of INST-44's refusals. field names the request field a 400 is
    about."""

    def __init__( self , status: int , code: str , message: str , field: str = "" ) -> None:
        super().__init__( status , code , message )
        self.field = field


@dataclass
class MoveOptions:
    to_iid: str
    # The receiving account in the target; 0 makes a new one (INST-43).
    into_user_id: int = 0
    on_name_clash: str = ""
    dry_run: bool = False
    keep_source: bool = False


@dataclass
class Moved:
    """What a move did, with both instances' databases still held, for the
    route's log entries and events."""

    source: Store
    target: Store
    report: transfer.ImportReport
    # The export's manifest parts: [{name, records}].
    exported: list[ dict[ str , Any ] ] = field( default_factory=list )
    # The receiving account; 0 on a dry run that would make one.
    user_id: int = 0
    created: bool = False
    source_deleted: bool = False
    # Why the source could not be deleted after the move, or "".
    delete_error: str = ""


def _row( manager: instances.Manager , iid: str ) -> instances.Instance:
    row = manager.refresh( iid )
    if row is None:
        raise MoveRefusal( 404 , CODE_NOT_FOUND , "no such instance" )
    return row


def _status( row: instances.Instance ) -> None:
    """An instance that is not active, as INST-44 answers it."""
    if row.status == instances.STATUS_OFFLINE:
        raise MoveRefusal( 503 , CODE_INSTANCE_OFFLINE , "this instance is being restored" )
    if row.status == instances.STATUS_PURGED:
        raise MoveRefusal( 410 , CODE_INSTANCE_PURGED , "this instance was deleted for good" )
    if not row.active:
        raise MoveRefusal( 409 , CODE_CONFLICT , "this instance is archived" )


def _account( store: Store | None , user_id: int ) -> User | None:
    """The account, or a 404. None when its instance cannot be read (not
    active): that instance's own refusal comes later in the ladder."""
    if store is None:
        return None
    user = users.get_user( store , user_id )
    if user is None:
        raise MoveRefusal( 404 , CODE_NOT_FOUND , "no such user" )
    return user


def _username_taken( store: Store , source: User ) -> bool:
    """Whether the target has an account with the source's username."""
    return bool( source.username ) and any( user.username == source.username for user in users.list_users( store ) )


@contextmanager
def moving( manager: instances.Manager , defaults: Any , iid: str , user_id: int , options: MoveOptions ) -> Iterator[ Moved ]:
    """Move user_id of instance iid into options.to_iid (INST-42). Refuses
    with MoveRefusal in INST-44's order before anything is written; the
    bundle's and the import's own refusals pass through as transfer raises
    them. Yields what it did while both databases are still held. defaults is
    config.yaml's instances section, for the target's limits."""
    with ExitStack() as held:
        # 404: either instance, then either account. An instance that is not
        # active cannot be read: its own refusal below says why.
        source_row , target_row = _row( manager , iid ) , _row( manager , options.to_iid )
        stores: dict[ str , Store | None ] = {}
        for row in ( source_row , target_row ):
            if row.iid in stores:
                continue
            stores[ row.iid ] = None
            if row.active:
                try:
                    store , release = manager.acquire( row.iid )
                except instances.Offline:
                    continue
                except instances.Unknown:
                    continue
                held.callback( release )
                stores[ row.iid ] = store
        moving_user = _account( stores[ iid ] , user_id )
        receiver = None
        if options.into_user_id and stores[ options.to_iid ] is not None:
            receiver = users.get_user( stores[ options.to_iid ] , options.into_user_id )  # type: ignore[arg-type]
            if receiver is None:
                raise MoveRefusal( 404 , CODE_NOT_FOUND , "no such user in the target instance" , "into_user_id" )
        # 400.
        if options.to_iid == iid:
            raise MoveRefusal( 400 , CODE_INVALID , "to_iid is the instance the account is already in" , "to_iid" )
        if not valid_clash_mode( options.on_name_clash ):
            raise MoveRefusal( 400 , CODE_INVALID , "on_name_clash must be suffix, merge or skip" , "on_name_clash" )
        # 503, 410, 409: either instance not active.
        _status( source_row )
        _status( target_row )
        source , target = stores[ iid ] , stores[ options.to_iid ]
        assert source is not None and target is not None and moving_user is not None
        # 409 owner_seat, then 409 conflict for a service account.
        for user , store in ( ( moving_user , source ) , ( receiver , target ) ):
            if user is not None and ( user.is_seat or user.id == users.get_owner_id( store ) ):
                raise MoveRefusal( 409 , CODE_OWNER_SEAT , "an owner seat never moves, and nothing moves into one" )
        for user in ( moving_user , receiver ):
            if user is not None and user.is_service:
                raise MoveRefusal( 409 , CODE_CONFLICT , "a service account never moves, and nothing moves into one" )
        if receiver is None:
            limit = target_row.effective( defaults ).max_accounts
            if limit and sum( 1 for user in users.list_users( target ) if not user.is_seat ) >= limit:
                raise MoveRefusal( 409 , CODE_INSTANCE_FULL , "the target instance has as many accounts as it may" )
            if _username_taken( target , moving_user ):
                raise MoveRefusal( 409 , CODE_CONFLICT , "the target instance already has an account with that username" )

        made: list[ User ] = []

        def into( tx: Transaction ) -> User:
            if receiver is not None:
                return transfer.account_tx( tx , receiver.id , None )
            return _create( tx , moving_user , made )

        stream = transfer.ExportStream( source , user_id , None )
        try:
            plan = stream.first()
            import_options = transfer.ImportOptions( on_name_clash=options.on_name_clash , dry_run=options.dry_run )
            storage_limit = target_row.effective( defaults ).storage_bytes
            report = transfer.import_user_data(
                target , receiver.id if receiver is not None else 0 , None , transfer.PipedBundle( stream ) , import_options ,
                sys.maxsize , storage_limit , into=into ,
            )
        finally:
            stream.close()
        moved = Moved( source=source , target=target , report=report , exported=plan.part_counts() )
        moved.created = receiver is None
        if not options.dry_run:
            moved.user_id = receiver.id if receiver is not None else made[ 0 ].id
            if not options.keep_source:
                moved.delete_error = _delete_source( source , user_id )
                moved.source_deleted = not moved.delete_error
        yield moved


def _create( tx: Transaction , source: User , made: list[ User ] ) -> User:
    """The receiving account, made in the import's transaction from the
    source's display_name, role, expires_at and username (INST-43)."""
    if _username_taken_tx( tx , source ):
        raise MoveRefusal( 409 , CODE_CONFLICT , "the target instance already has an account with that username" )
    user = users.create_user_tx( tx , source.display_name , users.ROLE_USER , source.expires_at )
    # create_user_tx takes only the roles an admin hands out; instance_admin
    # is set the way the owner's appointment sets it.
    user.role = source.role
    user.username = source.username
    tx.put( BUCKET_USERS , user.id , user.to_record() )
    made.clear()
    made.append( user )
    return user


def _username_taken_tx( tx: Transaction , source: User ) -> bool:
    """_username_taken inside the import's transaction."""
    return bool( source.username ) and any( record.get( "username" , "" ) == source.username for _ , record in tx.all( BUCKET_USERS ) )


def _delete_source( source: Store , user_id: int ) -> str:
    """INST-45: the source goes after the target's commit, in a transaction of
    its own, always as moved (AUTH-89): each part's left removes what came
    along. A failure leaves it in both places, and says why ("" when it is
    gone)."""
    try:
        if credentials.delete_user( source , user_id , None , moved=True ) is None:
            return "no such user"
    except Exception as error:  # noqa: BLE001 -- the move happened; the reply says the source stayed
        log.warning( "the moved account %d could not be deleted from its old instance" , user_id , exc_info=True )
        return str( error ) or type( error ).__name__
    return ""
