"""Moving a server from before instances -- one app.db, no control.db -- into
one with a single instance (spec INST-40). Go twin:
server/instances/migrate.go.

It runs on the first start of a build with instances, before serving
(instances.Manager.open), and on demand as `manage migrate-instances
[--dry-run]`.
"""
from __future__ import annotations

import os
from datetime import datetime , timezone
from pathlib import Path

from app.core import config , db , instances , server_lock

# Written in the app dir when a move starts, holding the instance id it is
# moving to, and removed when it is done. A move cut short resumes into the
# same instance from wherever it stopped, so storage moved before the cut is
# never left behind in a half-made instance.
JOURNAL_NAME = "instances.moving"

# What the first instance is called after the move.
LEGACY_NAME = "Default"


def _exists( path: Path ) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def move_legacy( cfg: config.Config , dry_run: bool = False , server_lock_path: Path | None = None ) -> None:
    """Turn a server from before instances into one with a single instance:

    1. app.db is copied into instances/<iid>/ and re-sealed there under the
       instance's root key, its own sealed fields (two-factor secrets, file
       keys, webhook secrets) with it. File bytes are not rewritten: only
       their keys, which live in the records, are.
    2. control.db is made beside it. The owner moves into it with the same
       name, username, password and two-factor, and the owner's account in
       the instance becomes its owner seat, keeping its id, sessions and
       keys.
    3. storage/ and uploads/ move into the instance.
    4. control.db takes its real name: from here on the server is moved.
    5. app.db is renamed app.db.before-instances-<stamp>, and kept.

    Everyone else keeps their role; nobody becomes an instance admin.
    Two-part credentials -- every link, key and cookie handed out before --
    keep working in this one instance until the owner turns them off. Old
    logs stay where they are, as the control log.

    server_lock_path is for a caller that is not the server (manage): the
    move refuses while a server holds that lock, as db.open_store does.

    With dry_run it only says what it would do. A failure raises
    RuntimeError with the reason, and leaves app.db untouched."""
    app_dir = Path( cfg.app_dir )
    if _exists( instances.control_path( app_dir ) ):
        if dry_run:
            print( "Nothing to move: control.db exists, this server already has instances." )
        return
    if not _exists( cfg.database_path ):
        if dry_run:
            print( "Nothing to move: there is no app.db." )
        return
    journal = app_dir / JOURNAL_NAME
    iid = ""
    try:
        iid = journal.read_text( encoding="utf-8" ).strip()
    except FileNotFoundError:
        pass
    if iid and not instances.valid_iid( iid ):
        raise RuntimeError( f"{journal} does not hold an instance id; remove it to start the move again" )
    if dry_run:
        _describe( cfg , iid )
        return
    if server_lock_path is not None and server_lock.held( server_lock_path ):
        raise RuntimeError( "a server is running on this app dir -- restart it, which moves the database itself" )
    if not iid:
        iid = instances.new_iid()
        fd = os.open( journal , os.O_WRONLY | os.O_CREAT | os.O_TRUNC , 0o600 )
        with os.fdopen( fd , "w" , encoding="utf-8" ) as handle:
            handle.write( iid + "\n" )
    print( f"[instances] moving {cfg.database_path} into instance {iid}" , flush=True )
    try:
        _move( cfg , iid , server_lock_path )
    except Exception as error:
        raise RuntimeError(
            f"moving the database into instance {iid} stopped, and resumes at the next start (app.db is untouched): {error}"
        ) from error
    journal.unlink( missing_ok=True )
    print( f"[instances] done: {LEGACY_NAME} is instance {iid}; control.db holds the owner" , flush=True )


def _move( cfg: config.Config , iid: str , server_lock_path: Path | None ) -> None:
    from app.models import sealed , users

    app_dir = Path( cfg.app_dir )
    stamp = datetime.now( timezone.utc ).strftime( "%Y%m%d-%H%M%S" )
    home = instances.instance_dir( app_dir , iid )
    home.mkdir( mode=0o700 , parents=True , exist_ok=True )
    root = instances.root( cfg.secret_key , iid )

    # 1. The instance database: a copy, re-sealed, then given its name. A
    # copy left half re-sealed by a cut is started again.
    instance_path = instances.database_path( app_dir , iid )
    if not _exists( instance_path ):
        partial = instance_path.with_name( instance_path.name + ".partial" )
        partial.unlink( missing_ok=True )
        if db.sealed_the_old_way( cfg.database_path ):
            raise RuntimeError( "app.db is sealed the old way; start the previous version once to bring it up to date" )
        # A consistent copy, -wal included, made 0600.
        db.Store( cfg.database_path , cfg.secret_key , cfg.encrypt_at_rest ).snapshot( partial )
        db.rekey( partial , cfg.secret_key , root , cfg.encrypt_at_rest , sealed.rekey_record( cfg.secret_key , root ) )
        os.replace( partial , instance_path )

    # 2. control.db, made under a temporary name.
    control_final = instances.control_path( app_dir )
    control_partial = control_final.with_name( control_final.name + ".partial" )
    for leftover in ( control_partial , control_partial.with_name( control_partial.name + "-wal" ) , control_partial.with_name( control_partial.name + "-shm" ) ):
        leftover.unlink( missing_ok=True )
    instance = db.open_store( instance_path , root , cfg.encrypt_at_rest , server_lock_path )
    instance.scope , instance.legacy = iid , True
    control = db.open_store( control_partial , cfg.secret_key , cfg.encrypt_at_rest , server_lock_path , migrations=db.CONTROL_MIGRATIONS )
    control.scope , control.legacy = instances.CONTROL_SCOPE , False
    users.move_owner_to_control( instance , control )
    row = instances.Instance( iid=iid , name=LEGACY_NAME , status=instances.STATUS_ACTIVE , created_at=datetime.now( timezone.utc ) )
    with control.transaction() as tx:
        tx.put( db.BUCKET_INSTANCES , iid , row.to_record() )
        tx.put( db.BUCKET_META , instances.META_LEGACY_INSTANCE , { "value": iid } )
        tx.put( db.BUCKET_META , instances.META_LEGACY_CREDENTIALS , { "value": True } )
    # Fold the -wal into the file, so the rename below carries everything.
    connection = control.connect()
    try:
        connection.execute( "PRAGMA wal_checkpoint(TRUNCATE)" )
    finally:
        connection.close()

    # 3. Files: renamed, not copied, so nothing is ever in two places.
    names = [ config.STORAGE_DIR_NAME ]
    names.append( config.UPLOADS_DIR_NAME )
    for name in names:
        source , target = app_dir / name , home / name
        if not source.exists():
            continue
        if target.exists():
            raise RuntimeError( f"both {source} and {target} exist; move one aside and start again" )
        os.rename( source , target )

    # 4. From here on, the server is moved.
    os.replace( control_partial , control_final )
    for suffix in ( "-wal" , "-shm" ):
        control_partial.with_name( control_partial.name + suffix ).unlink( missing_ok=True )

    # 5. The old database stays, under a name nothing opens.
    kept = cfg.database_path.with_name( f"{cfg.database_path.name}.before-instances-{stamp}" )
    os.rename( cfg.database_path , kept )
    for suffix in ( "-wal" , "-shm" ):
        side = cfg.database_path.with_name( cfg.database_path.name + suffix )
        if side.exists():
            os.rename( side , kept.with_name( kept.name + suffix ) )


def _describe( cfg: config.Config , iid: str ) -> None:
    from app.models import users

    store = db.Store( cfg.database_path , cfg.secret_key , cfg.encrypt_at_rest )
    everyone = users.list_users( store )
    owner_id = users.get_owner_id( store )
    owner = "(none)"
    for user in everyone:
        if user.id == owner_id:
            owner = f"{user.display_name} (id {user.id})"
    app_dir = Path( cfg.app_dir )
    print( f"Would move {cfg.database_path} into {instances.instance_dir(app_dir, '<iid>')}, named {LEGACY_NAME!r} ({iid or 'a new instance id'})." )
    print( f"  accounts:  {len(everyone)}, keeping their roles" )
    print( f"  owner:     {owner} moves to control.db; their account in the instance becomes its owner seat" )
    print( f"  files:     {app_dir / config.STORAGE_DIR_NAME} moves into the instance, and so do uploads still arriving" )
    print( f"  kept:      {cfg.database_path}.before-instances-<stamp>" )
    print( "  links, keys and browsers from before keep working in this instance until the owner turns that off." )

