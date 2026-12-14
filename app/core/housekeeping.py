"""The jobs the template itself runs (app/core/jobs.py): dropping what has
expired, applying the activity log's retention, the scheduled backup,
clearing out files, and deleting instances archived long enough ago. An
app adds its own the same way, from main.build_app.

purge and files run once for control.db and once per active instance
(per_scope, spec INST-9): one database failing is reported, and the others
still run.
"""
from __future__ import annotations

from typing import Callable

from app.core import config_live , db , instances , logs
from app.core import backup
from app.core import jobs
from app.core.jobs import Registry
from app.models import credentials , login_tokens , mirrors , sessions , utc_now , view_links
from app.models import api_keys
from app.models import files
from app.models import invite_links
from app.models import sign_in
from app.models import webhooks

HOUR_SECONDS = 60 * 60
# How often every mirror is brought up to date: the scheduler's own tick, so a
# change reaches the other account within about a minute.
MIRROR_SECONDS = jobs.TICK_SECONDS


def purge( store: db.Store ) -> tuple[ str , str ]:
    """Disable the accounts past their expiry and revoke their access (see
    credentials.expire_due_accounts), then drop expired sessions, expired
    login tokens, the API keys and invite
    links that have been dead long enough to stop being worth listing, and old
    webhook rows.
    None of it is a correctness issue -- every one of those is already refused
    on read, an expired account included -- so this is only here to make an
    expiry final and keep the file from growing forever.

    Every step runs even when one fails, so a damaged invite link cannot stop
    expired sessions being dropped, and the errors are reported together."""
    # The note's words are Go's, in its order, with a count for every step
    # whether or not it removed anything (a step that failed counts 0).
    steps: tuple[ tuple[ str , str , Callable[ [ db.Store ] , int ] ] , ... ] = (
        # First, so what an expiring account held goes in this same pass.
        ( "expired accounts" , "expired {} accounts" , credentials.expire_due_accounts ) ,
        ( "sessions" , "removed {} sessions" , sessions.purge_expired_sessions ) ,
        ( "login tokens" , "{} login links" , login_tokens.purge_expired_login_tokens ) ,
        ( "view links" , "{} view links" , view_links.purge_view_links ) ,
        ( "api keys" , "{} keys" , api_keys.purge_dead_api_keys ) ,
        ( "invite links" , "{} invite links" , invite_links.purge_dead_invite_links ) ,
        ( "sign-in challenges" , "{} challenges" , sign_in.purge_expired_challenges ) ,
        ( "webhook rows" , "{} webhook rows" , webhooks.purge_webhooks ) ,
    )
    parts: list[ str ] = []
    errors: list[ str ] = []
    changed = False
    for name , words , step in steps:
        try:
            count = step( store )
        except Exception as error:  # noqa: BLE001 -- the next step still runs
            errors.append( f"{name}: {error}" )
            count = 0
        changed = changed or count > 0
        parts.append( words.format( count ) )
    note = ", ".join( parts )
    if changed:
        print( f"[purge] {note}" , flush=True )
    return note , "; ".join( errors )


def prune_logs( logger: logs.Logger ) -> tuple[ str , str ]:
    """The activity log's retention: compress, expire, recycle, in the
    control log and every instance's."""
    pruned = logger.prune_all()
    if pruned[ "deleted" ] or pruned[ "compressed" ]:
        print( f"[purge] logs: {pruned['deleted']} days deleted, {pruned['compressed']} compressed" , flush=True )
        logger.system( logs.LEVEL_INFO , "logs pruned" , { "deleted": pruned[ "deleted" ] , "compressed": pruned[ "compressed" ] } )
    return f"{pruned['deleted']} days deleted, {pruned['compressed']} compressed" , ""


def scheduled_backup( manager: instances.Manager , settings: config_live.Holder , logger: logs.Logger ) -> tuple[ str , str ]:
    """The scheduled backup, when one is on and due. The job is hourly and
    backups.interval_hours decides which of those passes write a file. The
    settings are read on every pass, so switching it on needs no restart."""
    cfg = settings.get()
    if not cfg.backups.enabled:
        return "off" , ""
    made , removed = backup.run_scheduled( manager , cfg )
    if made is None:
        return "not due" , ""
    print( f"[backup] {made.path} ({made.size} bytes), {removed} old backups removed" , flush=True )
    logger.system( logs.LEVEL_INFO , "scheduled backup written" , { "path": str( made.path ) , "bytes": made.size , "removed": removed } )
    return f"wrote {made.path.name}, removed {removed} old" , ""


def sweep_files( store: db.Store , settings: config_live.Holder ) -> tuple[ str , str ]:
    """Remove what uploads leave behind; see files.sweep_files. It runs with
    files.enabled off as well: switching uploads off is no reason to keep a
    deleted file past its undo window."""
    removed , strays = files.sweep_files( store , settings.get() )
    return f"removed {removed} files, {strays} strays" , ""


def per_scope( manager: instances.Manager , job: Callable[ [ db.Store ] , tuple[ str , str ] ] ) -> Callable[ [] , tuple[ str , str ] ]:
    """A job run once for control.db and once for each active instance, with
    that database (spec INST-9). One database failing, by an error or by
    raising, is reported and the rest still run. The note is the database's
    own when only one ran, else how many did; errors are each scope's, in
    scope order."""

    def run() -> tuple[ str , str ]:
        notes: list[ str ] = []
        errors: dict[ str , str ] = {}

        def visit( scope: str , store: db.Store ) -> None:
            note , error = job( store )
            notes.append( note )
            if error:
                errors[ scope ] = error

        for scope , failure in manager.each_scope( visit ).items():
            errors[ scope ] = str( failure ) or type( failure ).__name__
        note = notes[ 0 ] if len( notes ) == 1 else f"ran in {len(notes)} databases"
        return note , "; ".join( f"{scope}: {errors[scope]}" for scope in sorted( errors ) )

    return run


def sync_mirrors( store: db.Store ) -> tuple[ str , str ]:
    """Brings every mirror in one database up to date
    (mirrors.sync_all_mirrors). A mirror that fails keeps its error for the
    admin screen and is tried again next time."""
    synced , error = mirrors.sync_all_mirrors( store )
    return f"synced {synced} mirrors" , error


def purge_instances( manager: instances.Manager , settings: config_live.Holder , logger: logs.Logger ) -> tuple[ str , str ]:
    """Delete, for good, the instances archived longer ago than
    instances.purge_after_days (INST-34). Their rows stay, so an id is never
    reused and a restore answers instance_purged."""
    purged: list[ str ] = []
    error = ""
    try:
        purged = manager.purge_archived( utc_now() , settings.get().instances.purge_after_seconds )
    except ExceptionGroup as failures:
        error = "; ".join( str( failure ) for failure in failures.exceptions )
    for iid in purged:
        # Its log went with its directory: close what was still open.
        logger.drop( iid )
        logger.system( logs.LEVEL_WARN , "instance purged" , { "instance": iid } )
    return f"purged {len(purged)}" , error


def register( registry: Registry , manager: instances.Manager , settings: config_live.Holder , logger: logs.Logger ) -> None:
    registry.register( "purge" , HOUR_SECONDS , per_scope( manager , purge ) )
    registry.register( "instances" , HOUR_SECONDS , lambda: purge_instances( manager , settings , logger ) )
    if logger.enabled:
        registry.register( "prune-logs" , HOUR_SECONDS , lambda: prune_logs( logger ) )
    registry.register( "backup" , HOUR_SECONDS , lambda: scheduled_backup( manager , settings , logger ) )
    registry.register( "mirrors" , MIRROR_SECONDS , per_scope( manager , sync_mirrors ) )
    registry.register( "files" , HOUR_SECONDS , per_scope( manager , lambda store: sweep_files( store , settings ) ) )
