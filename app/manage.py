"""`python -m app manage ...` -- the handful of account operations that cannot
happen through the web UI, because they are needed before anyone can log in or
at the point when nobody can.

It opens the databases directly, whether or not the server is running. SQLite
in WAL mode allows that: readers never block, and a write here waits its turn
behind the server's (up to the busy timeout) rather than failing. That is why
this template has no control socket, unlike the Go one -- bolt hands its file
to a single process, SQLite does not. Where the Go twin would ask the running
server over its socket (restore-instance), this works on the files itself and
gets its safety from the instance's lock (instances.Manager.take_offline).

An account command acts on one database: control.db (the owner's own account,
scope "c") or one instance's, chosen with --instance (see parse_scope).

Every command goes through the same model functions the web routes use, so the
rules hold whichever door a change comes through: disabling an account kills
its sessions and live login links, and an API key can never outrank the
account that owns it.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from app.core import bootstrap , config , db , instances , restore_instance , rotate , server_lock
from app.core import backup
from app.core import logs
from app.models import credentials , login_tokens , users
from app.models import api_keys
from app.models import portal
from app.models import invite_links

USAGE = """manage -- account administration for WSWO-History

Usage:
  list-instances                        id, name, status of every instance
  migrate-instances [--dry-run]         move a server from before instances into one (server stopped)
  restore-instance --from path --yes [--instance id] [--key-file path]
                                        put one instance's export back; the others keep serving
  bootstrap-admin --name "Ada"          create the first owner-level admin + login link (the "c" account)
  create-login    --name "Grace" [--role admin|user|viewer] [--uses 5|unlimited] [--expires 7d|never]
  reissue-login   --user-id 3 [--uses 5|unlimited] [--expires 7d|never]
                                        fresh link for an existing user; once and
                                        30 minutes unless --uses/--expires say otherwise
  list-users                            id, name, role, status
  set-disabled    --user-id 3 [--enable]
  revoke-access   --user-id 3           end every session, login link and API key
  reset-2fa       --user-id 3           take two-factor sign-in off an account
  delete-user     --user-id 3 --yes     remove the account and everything it held
  transfer-owner  --user-id 3           make another enabled admin the owner
  list-keys       [--user-id 3]         API keys, whose they are, when last used
  create-key      --user-id 3 --name "CI" [--role admin|user|viewer] [--days 90]
  revoke-key      --key-id abc123       kill one API key now, keep its record
  delete-key      --key-id abc123       kill one API key now and remove its record
  create-invite   --user-id 1 --label "Book club" [--uses 10] [--days 30]
                                        one link a group can join through
  backup          [--out path] [--include-key]
                                        one file with control.db, every instance's
                                        database and storage, and config.yaml, safe
                                        while the server runs
  restore         --from path --yes [--key-file path]
                                        put a backup back; the server must be stopped
  rotate-key      --yes                 move to a new secret key; the server must be
                                        stopped (in Docker: docker/rotate-key.sh)
  paths                                 where this app keeps its state
  logs            [--day 2026-11-02] [--q "status:5xx"] [--limit 50]
                                        the activity log: days, or one day's
                                        entries newest first, as JSON lines

The owner is the first admin, and the one account that can delete other
admins from the web UI. Nothing deletes or disables the owner -- move it with
transfer-owner first. delete-user cannot be undone, hence --yes.

An API key carries a role from the same set users do, so an admin-scoped key
can do what an admin can and a user-scoped one cannot. A key never outranks
the account it belongs to. --days 0 means it never expires; omit --days to use
the server's configured default.

A backup leaves secret.key out unless --include-key says otherwise, so keep a
copy of the key apart from your backups. Without it a backup cannot be read.
restore keeps what it replaces beside it, as control.db.before-restore-<time>
and instances.before-restore-<time>. A backup made under an older key needs
--key-file, naming that key.

restore-instance puts back one instance's export (the owner's Export on the
instance, or its file from /api/owner/instances/<id>/export) and touches
nothing else. It works with the server running: the instance goes offline,
waiting up to 30 seconds for requests already inside it to finish -- if they
do not, it is refused as still busy and left as it was -- and what it replaced
is kept beside it, as instances/<id>.before-restore-<time>. --instance may
name the instance the file is expected to hold.

rotate-key re-encrypts control.db, every instance's database, two-factor
secrets and the activity logs, and everyone has to sign in again. The old key
stays as secret.key.retired-<time>, because every backup made before it still
needs it.

Global flag, before or after the command name:
  --instance <id>                       which instance's accounts a command acts on.
                                        Needed for the account commands when there is more
                                        than one active instance; --instance c is the owner's
                                        own account. bootstrap-admin, transfer-owner,
                                        list-instances and portal-connect without --instance
                                        use the owner's account.

These work whether or not the server is running, except restore, migrate-instances
and rotate-key: the databases are opened directly, which SQLite's WAL mode makes safe
alongside a live server.

Every command reads the same config.yaml and secret.key as the server (see
"paths" for which). secret.key in particular must hold the key the data was
written with, or the stored records cannot be decrypted.
"""


class ManageError( Exception ):
    """A command that cannot do what was asked. Shown as `error: <message>`."""


def add_link_arguments( parser: argparse.ArgumentParser ) -> None:
    parser.add_argument( "--uses" , default="" , help="how many sign-ins the link allows: a number (1-1000) or unlimited (default once)" )
    parser.add_argument( "--expires" , default="" , help="how long the link lasts: 30m, 12h, 7d, or never (default from config)" )


def link_options( cfg: config.Config , args: argparse.Namespace ) -> login_tokens.LinkOptions:
    """--uses and --expires, with the configured defaults filling the gaps."""
    try:
        max_uses , minutes = login_tokens.parse_link_flags( args.uses , args.expires )
    except ValueError as problem:
        raise ManageError( str( problem ) ) from None
    return login_tokens.resolve_link( max_uses , minutes , cfg.login_token_ttl_seconds , cfg.multi_use_login_token_ttl_seconds )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser( prog="python -m app manage" , description=USAGE ,
                                     formatter_class=argparse.RawDescriptionHelpFormatter )
    commands = parser.add_subparsers( dest="command" , required=True , metavar="command" )

    commands.add_parser( "list-instances" , help="id, name, status of every instance" )

    p = commands.add_parser( "migrate-instances" , help="move a server from before instances into one; the server must be stopped" )
    p.add_argument( "--dry-run" , action="store_true" , help="say what would be moved, and move nothing" )

    p = commands.add_parser( "restore-instance" , help="put one instance's export back; the others keep serving" )
    p.add_argument( "--from" , dest="source" , required=True , help="the instance export (.tar.gz)" )
    p.add_argument( "--key-file" , default="" , help="the secret.key the export was made with, if it is not the current one" )
    p.add_argument( "--yes" , action="store_true" , help="confirm: the instance's database and files are replaced" )

    p = commands.add_parser( "bootstrap-admin" , help="create the first admin + login link" )
    p.add_argument( "--name" , required=True , help="display name for the first admin" )
    p.add_argument( "--force" , action="store_true" , help="create another admin even if one exists" )

    p = commands.add_parser( "create-login" , help="create a user and print a login link" )
    p.add_argument( "--name" , required=True , help="display name" )
    p.add_argument( "--role" , choices=[ users.ROLE_ADMIN , users.ROLE_USER , users.ROLE_VIEWER ] , default=users.ROLE_USER ,
                   help="admin, user or viewer (a viewer reads and changes nothing); default user" )
    add_link_arguments( p )

    p = commands.add_parser( "reissue-login" , help="fresh login link for an existing user" )
    p.add_argument( "--user-id" , type=int , required=True )
    add_link_arguments( p )

    commands.add_parser( "list-users" , help="id, name, role, status" )

    p = commands.add_parser( "set-disabled" , help="disable (or re-enable) an account" )
    p.add_argument( "--user-id" , type=int , required=True )
    p.add_argument( "--enable" , action="store_true" , help="re-enable instead of disabling" )

    p = commands.add_parser( "revoke-access" , help="end every session, login link and API key" )
    p.add_argument( "--user-id" , type=int , required=True )

    p = commands.add_parser( "reset-2fa" , help="take two-factor sign-in off an account" )
    p.add_argument( "--user-id" , type=int , required=True )

    p = commands.add_parser( "delete-user" , help="remove an account and everything it held" )
    p.add_argument( "--user-id" , type=int , required=True )
    p.add_argument( "--yes" , action="store_true" , help="confirm: this cannot be undone" )

    p = commands.add_parser( "transfer-owner" , help="make another enabled admin the owner" )
    p.add_argument( "--user-id" , type=int , required=True )

    p = commands.add_parser( "list-keys" , help="API keys, whose they are, when last used" )
    p.add_argument( "--user-id" , type=int , default=None , help="only this user's keys (default: everyone's)" )

    p = commands.add_parser( "create-key" , help="mint an API key for an account" )
    p.add_argument( "--user-id" , type=int , required=True , help="id of the account the key belongs to" )
    p.add_argument( "--name" , required=True , help='what this key is for, e.g. "deploy bot"' )
    p.add_argument( "--role" , choices=[ users.ROLE_ADMIN , users.ROLE_USER , users.ROLE_VIEWER ] , default=users.ROLE_USER ,
                   help="admin, user or viewer; never more than the account has; default user" )
    p.add_argument( "--days" , type=int , default=None ,
                   help="lifetime in days; 0 never expires; omit for the server default" )

    p = commands.add_parser( "portal-connect" , help="ProjectPortal's own account and admin key, shown once" )
    p.add_argument( "--name" , default="ProjectPortal" , help="the service account's name" )
    p.add_argument( "--days" , type=int , default=365 , help="the key's lifetime in days, 1-365" )

    p = commands.add_parser( "revoke-key" , help="kill one API key now, keep its record" )
    p.add_argument( "--key-id" , required=True , help="id of the key to revoke (from list-keys)" )

    p = commands.add_parser( "delete-key" , help="kill one API key now and remove its record" )
    p.add_argument( "--key-id" , required=True , help="id of the key to delete (from list-keys)" )

    p = commands.add_parser( "create-invite" , help="one link a whole group can join through" )
    p.add_argument( "--user-id" , type=int , required=True , help="id of the admin the link is made as" )
    p.add_argument( "--label" , required=True , help='what the link is for, e.g. "Book club"' )
    p.add_argument( "--uses" , type=int , default=10 , help="how many people can join through it (1-1000)" )
    p.add_argument( "--days" , type=int , default=30 , help="days until it stops working (1-365)" )

    p = commands.add_parser( "backup" , help="one file with control.db, every instance and config.yaml" )
    p.add_argument( "--out" , default="" , help="a file to write, or a folder to write into (default: the backups folder)" )
    p.add_argument( "--include-key" , action="store_true" , help="put secret.key in the backup: anyone with the file can then read everything" )

    p = commands.add_parser( "restore" , help="put a backup back; the server must be stopped" )
    p.add_argument( "--from" , dest="source" , required=True , help="the backup file" )
    p.add_argument( "--key-file" , default="" , help="the key this backup was made with, if it is not the current one" )
    p.add_argument( "--yes" , action="store_true" , help="confirm: the database and storage are replaced" )

    p = commands.add_parser( "rotate-key" , help="move to a new secret key; the server must be stopped" )
    p.add_argument( "--new-key-file" , default="" , help="the new key, for docker/rotate-key.sh; empty means make one" )
    p.add_argument( "--yes" , action="store_true" , help="confirm: everyone has to sign in again" )

    commands.add_parser( "paths" , help="where this app keeps its state" )

    p = commands.add_parser("authorize", help="grant Spotify or YouTube playlist access; saves the refresh token")
    p.add_argument("service", choices=("spotify", "youtube"))
    p.add_argument("--port", type=int, default=8888, help="loopback port for the redirect; must match the one registered with the service")
    p.add_argument("--no-browser", action="store_true", help="print the address instead of opening a browser")

    p = commands.add_parser("logs", help="the activity log: days, or one day's entries")
    p.add_argument("--day", default="", help="a UTC date, YYYY-MM-DD; without it, list the days")
    p.add_argument("--q", default="", help="a search, as typed on the Logs screen")
    p.add_argument("--limit", type=int, default=50, help="entries to print, newest first (1-1000)")
    return parser


def parse_scope( arguments: list[ str ] ) -> tuple[ str , list[ str ] ]:
    """Take --instance <id> (or --instance=<id>) out of the arguments, wherever
    it stands, so no command has to know about it. The scope is an instance id,
    "c" for the owner's own account, or "" for the one active instance."""
    scope = ""
    rest: list[ str ] = []
    index = 0
    while index < len( arguments ):
        argument = arguments[ index ]
        if argument in ( "--instance" , "-instance" ):
            if index + 1 >= len( arguments ):
                raise ManageError( "--instance needs an instance id, or c for the owner's own account" )
            index += 1
            scope = arguments[ index ]
        elif argument.startswith( "--instance=" ):
            scope = argument.removeprefix( "--instance=" )
        else:
            rest.append( argument )
        index += 1
    if scope and scope != instances.CONTROL_SCOPE and not instances.valid_iid( scope ):
        raise ManageError( "--instance must be an instance id, or c for the owner's own account" )
    return scope , rest


def run( arguments: list[ str ] ) -> None:
    scope , arguments = parse_scope( arguments )
    args = build_parser().parse_args( arguments )
    try:
        cfg = config.load()
    except config.ConfigError as error:
        raise ManageError( f"config error: {error}" ) from None
    if cfg.secret_migrated:
        print( f"MOVED server.secret_key out of {cfg.config_file} into {cfg.secret_file} -- back it up with the database." , file=sys.stderr )

    # "paths" reports configuration only, so it never needs the database and
    # stays useful when everything else is failing.
    if args.command == "paths":
        command_paths( cfg )
        return
    # "logs" reads the log files, never the database, so it works the same
    # with the server up or down -- the files are only ever appended to.
    if args.command == "logs":
        command_logs( cfg , args )
        return

    if cfg.rotation_finished:
        print( f"[secret] finished a key rotation that had been cut short; the new key is in {cfg.secret_file}" , file=sys.stderr )
    if args.command == "rotate-key":
        command_rotate_key( cfg , args )
        return
    if cfg.rotation_pending:
        raise ManageError( config.ROTATION_PENDING_MESSAGE )

    # "restore" replaces the databases, so it must not depend on opening them --
    # it has to work on a database too damaged for anything else to read.
    if args.command == "restore":
        command_restore( cfg , args )
        return

    # "restore-instance" takes its instance from the file, so it needs no scope.
    if args.command == "restore-instance":
        command_restore_instance( cfg , scope , args )
        return

    # "migrate-instances" works on the files, so the server must be stopped and
    # nothing may have opened the database first.
    if args.command == "migrate-instances":
        command_migrate_instances( cfg , args )
        return

    # The owner's account lives in control.db, so these never take their scope
    # from the instance flag's absence.
    if args.command in ( "bootstrap-admin" , "transfer-owner" , "list-instances" ):
        scope = scope or instances.CONTROL_SCOPE
        if args.command != "list-instances" and scope != instances.CONTROL_SCOPE:
            raise ManageError( f"{args.command} acts on the owner's account, so it takes no --instance other than c" )
    elif args.command == "portal-connect":
        scope = scope or instances.CONTROL_SCOPE

    try:
        manager = instances.Manager.open( cfg )
    except ( RuntimeError , db.DecodeError ) as error:
        raise ManageError( str( error ) ) from None
    try:
        # A database written before the owner marker existed gets one here too,
        # so the owner rules hold for commands run before the server's first
        # boot on the new version.
        users.ensure_owner( manager.control )

        # Container-wide: they take no scope, so a server with several
        # instances needs no --instance for them.
        if args.command in ( "list-instances" , "backup" ):
            print( f"[manage] databases in {cfg.app_dir}" , file=sys.stderr )
            try:
                { "list-instances": command_list_instances , "backup": command_backup }[ args.command ]( manager , cfg , args )
            except ( backup.BackupError , instances.InstanceError ) as error:
                raise ManageError( str( error ) ) from None
            return

        store , release = resolve_scope( manager , scope )
        try:
            # Say where this went. stderr, so piping list-users stays clean.
            print( f"[manage] database in {cfg.app_dir}{scope_note(scope)}" , file=sys.stderr )
            handlers = {
                "bootstrap-admin": command_bootstrap_admin,
                "create-login": command_create_login,
                "reissue-login": command_reissue_login,
                "list-users": command_list_users,
                "set-disabled": command_set_disabled,
                "revoke-access": command_revoke_access,
                "reset-2fa": command_reset_two_factor,
                "delete-user": command_delete_user,
                "transfer-owner": command_transfer_owner,
                "list-keys": command_list_keys,
                "create-key": command_create_key,
                "portal-connect": command_portal_connect,
                "revoke-key": command_revoke_key,
                "delete-key": command_delete_key,
                "create-invite": command_create_invite,
                "authorize": command_authorize,
            }
            try:
                handlers[ args.command ]( store , cfg , args )
            except (
                backup.BackupError ,
                db.DecodeError ,
                credentials.OwnerProtectedError ,
                users.NotAdminError ,
                invite_links.BadInviteLinkError ,
                invite_links.InviteNotAdminError ,
            ) as error:
                raise ManageError( str( error ) ) from None
        finally:
            release()
    finally:
        manager.close()


def resolve_scope( manager: instances.Manager , scope: str ):
    """Turn a scope -- "c" for control.db, an instance id, or empty -- into the
    database to act on, and the function that gives it back. Empty means the
    one active instance, and is refused when there are several."""
    if scope == instances.CONTROL_SCOPE:
        return manager.control , lambda: None
    iid = scope
    if not iid:
        only = manager.only()
        if only is None:
            raise ManageError(
                f"this server has {len(manager.active())} instances: name one with --instance <id>, "
                "or --instance c for the owner's own account"
            )
        iid = only
    try:
        return manager.acquire( iid )
    except instances.Offline:
        raise ManageError( "instance is offline" ) from None
    except instances.InstanceError:
        raise ManageError( "no such instance" ) from None


def scope_note( scope: str ) -> str:
    """Which account space a command is acting in."""
    if not scope:
        return ", the only instance"
    if scope == instances.CONTROL_SCOPE:
        return ", the owner's own account (c)"
    return f", instance {scope}"


def require_user( store: db.Store , user_id: int ) -> users.User:
    user = users.get_user( store , user_id )
    if user is None:
        raise ManageError( f"no user with id {user_id}" )
    return user


def command_bootstrap_admin( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    if not users.valid_display_name( args.name ):
        raise ManageError( "--name must be 1-80 characters" )
    if users.any_admin_exists( store ) and not args.force:
        print( "An admin already exists. Re-run with --force to create another." )
        return
    user = users.create_user( store , args.name , users.ROLE_ADMIN )
    credential , info = login_tokens.issue_login_link( store , user.id , login_tokens.once( cfg.login_token_ttl_seconds ) )
    bootstrap.print_login_link( cfg , f"admin #{user.id} {user.display_name!r}" , credential , info )


def command_create_login( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    if not users.valid_display_name( args.name ):
        raise ManageError( "--name must be 1-80 characters" )
    options = link_options( cfg , args )
    user = users.create_user( store , args.name , args.role )
    credential , info = login_tokens.issue_login_link( store , user.id , options )
    bootstrap.print_login_link( cfg , f"{user.role} #{user.id} {user.display_name!r}" , credential , info )


def command_reissue_login( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    user = require_user( store , args.user_id )
    options = link_options( cfg , args )
    credential , info = login_tokens.issue_login_link( store , user.id , options )
    bootstrap.print_login_link( cfg , f"{user.role} #{user.id} {user.display_name!r}" , credential , info )


def command_list_users( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    rows = users.list_users( store )
    if not rows:
        print( 'No users yet. Create the first admin with: python -m app manage bootstrap-admin --name "Your Name"' )
        return
    owner_id = users.get_owner_id( store )
    print( f"{'ID':<6} {'NAME':<30} {'ROLE':<8} STATUS" )
    for user in rows:
        status = "disabled" if user.disabled else "active"
        if user.id == owner_id:
            status += ", owner"
        print( f"{user.id:<6} {user.display_name:<30} {user.role:<8} {status}" )


def command_set_disabled( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    user = require_user( store , args.user_id )
    disabled = not args.enable
    # Disabling deletes the account's sessions and live login links in the
    # same transaction -- see credentials.set_user_disabled.
    credentials.set_user_disabled( store , user.id , disabled )
    print( f"user #{user.id} ({user.display_name}) disabled={str(disabled).lower()}" )


def command_revoke_access( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """The incident-response command: run it when an account's credentials
    may be in someone else's hands. The account stays enabled; follow it with
    reissue-login to let its owner back in."""
    user = require_user( store , args.user_id )
    # The operator may revoke the owner's access too -- see
    # credentials.revoke_all_credentials.
    revoked = credentials.revoke_all_credentials( store , user.id , allow_owner=True )
    if revoked is None:
        raise ManageError( f"no user with id {user.id}" )
    print(
        f"user #{user.id} ({user.display_name}): ended {revoked.sessions} sessions, deleted "
        f"{revoked.login_links} live login links"
        f", removed {revoked.passwords} passwords"
        f", revoked {revoked.api_keys} API keys"
    )
    print( f"To let them back in: python -m app manage reissue-login --user-id {user.id}" )


def command_reset_two_factor( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """The way back for someone with neither their phone nor their recovery
    codes -- the owner included, who no one can reset from the web."""
    user = require_user( store , args.user_id )
    credentials.reset_two_factor( store , user.id , None )
    print( f"user #{user.id} ({user.display_name}): two-factor sign-in is off" )


def command_delete_user( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """Asks for --yes because nothing brings the account back: the id is never
    reused and its keys and links are gone with it. Disabling is the
    reversible option, and the error says so. Acts as the operator (actor
    None): any account but the owner."""
    if not args.yes:
        raise ManageError(
            f"delete-user cannot be undone; re-run with --yes "
            f"(or use set-disabled --user-id {args.user_id} to keep the account)"
        )
    user = require_user( store , args.user_id )
    removed = credentials.delete_user( store , user.id , None )
    if removed is None:
        raise ManageError( f"no user with id {user.id}" )
    print(
        f"user #{user.id} ({user.display_name}) deleted, with {removed.sessions} sessions, "
        f"{removed.login_links} login links"
        f" and {removed.api_keys} API keys"
    )


def command_transfer_owner( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    user = users.transfer_owner( store , args.user_id )
    if user is None:
        raise ManageError( f"no user with id {args.user_id}" )
    print( f"user #{user.id} ({user.display_name}) is now the owner" )


def command_create_invite( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """A link a whole group can join through, made as the admin --user-id: it
    stops working if that admin is disabled or demoted."""
    issued = invite_links.issue_invite_link_as( store , args.user_id , args.label , args.uses , args.days )
    if issued is None:
        raise ManageError( f"no user with id {args.user_id}" )
    credential , link = issued
    if not cfg.invite_links_enabled:
        print( "note: auth.invite_links is off, so this link answers 404 until it is switched on" )
    bootstrap.print_invite_link( cfg , f"{link.label!r}, {link.max_uses} places" , credential , format_time( link.expires_at ) )


def format_time( value: datetime | None , absent: str = "never" ) -> str:
    """Minute precision keeps the listings narrow -- enough for "when was this
    last used", and a full timestamp per column would wrap any normal
    terminal."""
    return absent if value is None else value.astimezone().strftime( "%Y-%m-%d %H:%M" )


def key_status( key: api_keys.APIKey ) -> str:
    if key.revoked:
        return "revoked"
    if key.expired:
        return "expired"
    return "active"


def command_list_keys( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    keys = (
        api_keys.list_api_keys( store )
        if args.user_id is None
        else api_keys.list_api_keys_for_user( store , args.user_id )
    )
    if not keys:
        print( 'No API keys. Create one with: python -m app manage create-key --user-id <id> --name "CI"' )
        return
    names = { user.id: user.display_name for user in users.list_users( store ) }
    row = "{:<18} {:<22} {:<6} {:<20} {:<8} {:<16} {}"
    print( row.format( "KEY ID" , "NAME" , "ROLE" , "OWNER" , "STATUS" , "LAST USED" , "EXPIRES" ) )
    for key in keys:
        print( row.format(
            key.id , key.name , key.role , names.get( key.user_id , f"#{key.user_id}" ) , key_status( key ) ,
            format_time( key.last_used_at ) , format_time( key.expires_at ) ,
        ) )


def command_portal_connect( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """The owner's Connect on the API keys screen, for a headless install:
    ProjectPortal's service account (made when there is none by that name)
    and one admin key for it that may make keys, shown once. The shell is
    the owner's say-so."""
    if not cfg.api_keys_enabled:
        raise ManageError( "api keys are disabled on this server (auth.api_keys: false)" )
    if not cfg.portal_enabled:
        raise ManageError( "ProjectPortal is switched off on this server (auth.portal: false)" )
    if not 1 <= args.days <= 365:
        raise ManageError( "--days must be 1-365" )
    try:
        credential , key , user = portal.connect_portal( store , None , args.name , args.days * 24 * 60 * 60 )
    except ( portal.BadPortalNameError , users.OwnerRequiredError , api_keys.APIKeyError ) as error:
        raise ManageError( str( error ) or "there is no owner yet" ) from None
    bootstrap.print_api_key(
        cfg ,
        f"ProjectPortal's admin key {key.name!r} for #{user.id} {user.display_name!r} -- paste it into ProjectPortal: Catalog, this app, Admin key" ,
        credential ,
        format_time( key.expires_at ) ,
    )


def command_create_key( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """How a CI system or a cron job gets a credential without anyone signing
    in. --role is what "mirroring admin and non-admin permissions" means in
    practice: --role admin produces a key that can do what an admin can, and
    the default produces one that cannot."""
    # Refuse rather than mint something that cannot be used: with the feature
    # off the server ignores the Authorization header entirely.
    if not cfg.api_keys_enabled:
        raise ManageError( "api keys are disabled on this server (auth.api_keys: false)" )
    if not api_keys.valid_name( args.name ):
        raise ManageError( "--name must be 1-80 characters" )
    owner = require_user( store , args.user_id )
    ttl_seconds = api_keys.ttl_from_days( args.days , cfg.api_key_ttl_seconds )
    if ttl_seconds is None:
        raise ManageError( f"--days must be 0 (never) or up to {api_keys.API_KEY_MAX_DAYS}" )
    try:
        credential , key = api_keys.issue_api_key( store , owner.id , args.name , args.role , ttl_seconds )
    except api_keys.APIKeyError as error:
        raise ManageError( str( error ) ) from None
    bootstrap.print_api_key(
        cfg ,
        f"{key.role}-scoped {key.name!r} for #{owner.id} {owner.display_name!r}" ,
        credential ,
        format_time( key.expires_at ) ,
    )


def command_revoke_key( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    key = api_keys.revoke_api_key( store , args.key_id )
    if key is None:
        raise ManageError( f"no api key with id {args.key_id}" )
    print( f"api key {key.id} ({key.name!r}, owner #{key.user_id}) revoked -- it stops working immediately" )


def command_delete_key( store: db.Store , cfg: config.Config , args: argparse.Namespace ) -> None:
    """revoke-key without the record left behind. Unlike deleting in the web
    UI there is no undo here, so the row goes at once (purge_api_key)."""
    key = api_keys.get_api_key( store , args.key_id )
    if key is None or not api_keys.purge_api_key( store , key.id ):
        raise ManageError( f"no api key with id {args.key_id}" )
    print( f"api key {key.id} ({key.name!r}, owner #{key.user_id}) deleted -- it stops working immediately" )


def command_backup( manager: instances.Manager , cfg: config.Config , args: argparse.Namespace ) -> None:
    result = backup.create( manager , cfg , out=args.out , include_key=args.include_key )
    print( f"Backup written: {result.path} ({result.size} bytes, {len(result.manifest.instances)} instances)" )
    if result.manifest.contains_key:
        print( "WARNING: it includes secret.key. Anyone holding this file can read all the data." )
    else:
        print( f"secret.key is NOT in it. It needs the key with fingerprint {result.manifest.key_fingerprint}:" )
        print( "keep a copy of secret.key somewhere safe, apart from this file." )
    if not result.manifest.encrypt_at_rest:
        print( "server.encrypt_at_rest is off, so the databases in this backup are not encrypted." )


def command_list_instances( manager: instances.Manager , cfg: config.Config , args: argparse.Namespace ) -> None:
    rows = manager.list()
    if not rows:
        print( "No instances yet." )
        return
    print( f"{'ID':<14} {'NAME':<30} STATUS" )
    for row in rows:
        print( f"{row.iid:<14} {row.name:<30} {row.status}" )


def command_restore( cfg: config.Config , args: argparse.Namespace ) -> None:
    if not args.yes:
        raise ManageError( "restore replaces the databases and storage; pass --yes to confirm" )
    try:
        result = backup.restore( cfg , args.source , key_file=args.key_file )
    except backup.BackupError as error:
        raise ManageError( str( error ) ) from None
    print( f"Restored the backup from {result.manifest.created_at}." )
    if result.rekeyed:
        print( "It was made under another key and has been moved onto the current one." )
        print( "Everyone has to sign in again, because their cookies were sealed with the other key." )
    if result.saved_database:
        print( f"The database it replaced: {result.saved_database}" )
    if result.saved_instances:
        print( f"The instances it replaced: {result.saved_instances}" )
    if result.saved_storage:
        print( f"The storage it replaced:  {result.saved_storage}" )
    if result.saved_config:
        print( f"config.yaml was left as it is; the backup's copy is at {result.saved_config}" )


def command_restore_instance( cfg: config.Config , scope: str , args: argparse.Namespace ) -> None:
    """Put one instance's export back (spec INST-38). This template has no
    control socket: the files are worked on here, with the server running or
    not, and the instance's lock (instances.Manager.take_offline) is what keeps
    a running server out while it is swapped."""
    if not args.yes:
        raise ManageError( "restore-instance replaces one instance's database and files; pass --yes to confirm" )
    if scope == instances.CONTROL_SCOPE:
        raise ManageError( "restore-instance restores an instance, not the owner's account: --instance names the instance the file holds" )
    try:
        manager = instances.Manager.open( cfg )
    except ( RuntimeError , db.DecodeError ) as error:
        raise ManageError( str( error ) ) from None
    try:
        print( f"[manage] opened {instances.control_path(cfg.app_dir)} directly" , file=sys.stderr )
        try:
            result = restore_instance.restore(
                manager , cfg , str( Path( args.source ).absolute() ) , iid=scope ,
                key_file=str( Path( args.key_file ).absolute() ) if args.key_file else "" ,
            )
        except instances.Busy:
            raise ManageError( "refused: the instance is still busy (requests in it did not finish within the wait); it was left as it was -- try again" ) from None
        except instances.Offline:
            raise ManageError( "refused: the instance is already being restored" ) from None
        except ( backup.BackupError , instances.InstanceError ) as error:
            raise ManageError( str( error ) ) from None
    finally:
        manager.close()
    print( f"Restored instance {result.manifest.instance} from the export made {result.manifest.created_at}." )
    if result.rekeyed:
        print( "It was made under another key and has been moved onto the current one." )
    print( f"Its database and files from before: {result.saved}" )
    print( "Links, keys and sessions are as they were when the export was made: revoke any ended since." )


def command_migrate_instances( cfg: config.Config , args: argparse.Namespace ) -> None:
    """Move a server from before instances into one with a single instance. It
    works on the files, so it runs with the server stopped and before anything
    opens the database."""
    if server_lock.held( cfg.app_dir / config.SERVER_LOCK_NAME ):
        raise ManageError( "the server is running: stop it before migrating" )
    from app.core import instances_migrate

    try:
        instances_migrate.move_legacy( cfg , dry_run=args.dry_run )
    except ( RuntimeError , OSError , instances.InstanceError ) as error:
        raise ManageError( str( error ) ) from None


def command_rotate_key( cfg: config.Config , args: argparse.Namespace ) -> None:
    # Loading the config just finished a rotation that was cut short, which is
    # what this command was probably run to do. Rotating again on top of it
    # is not.
    if cfg.rotation_finished:
        print( "That finished the rotation that was cut short. Run this again to rotate once more." )
        return
    if not args.yes:
        raise ManageError( "rotate-key signs everyone out and needs the server stopped; pass --yes to confirm" )
    try:
        result = rotate.run( cfg , new_key_file=args.new_key_file )
    except rotate.RotateError as error:
        raise ManageError( str( error ) ) from None
    if result.resumed:
        print( "Finished moving the data onto the new key." )
        return
    print( f"The data is on the new key (fingerprint {result.new_fingerprint}, was {result.old_fingerprint})." )
    if cfg.encrypt_at_rest:
        print( f"Re-encrypted control.db, every instance's database and {result.log_files} log files." )
    if args.new_key_file:
        return
    print( f"The new key is in {cfg.secret_file}: back it up." )
    print( "Everyone has to sign in again." )
    if result.retired_key:
        print( f"The old key is kept at {result.retired_key}" )
        print( "Backups made before now still need it: `manage restore --key-file` takes it. Delete it" )
        print( "once those backups no longer matter, and do not keep it beside them." )


def command_logs( cfg: config.Config , args: argparse.Namespace ) -> None:
    reader = logs.Logger( cfg.logs , cfg.secret_key , cfg.encrypt_at_rest )
    query = logs.Query( args.q )
    if not args.day:
        days , total = reader.days( query )
        for row in days:
            line = f"{row['date']}  {row['entries']:7d} entries  {row['errors']:5d} errors  {row['bytes']:9d} bytes"
            if "matches" in row:
                line += f"  {row['matches']} matches"
            if row[ "compressed" ]:
                line += "  (gzipped)"
            print( line )
        print( f"{total} bytes in {cfg.logs.dir}" )
        return
    if not 1 <= args.limit <= 1000:
        raise ManageError( "--limit must be 1-1000" )
    try:
        records , _ = reader.read_day( args.day , query , -1 , args.limit )
    except logs.BadDayError:
        raise ManageError( "--day must be a date like 2026-11-02" ) from None
    for record in records:
        print( json.dumps( record , ensure_ascii=False ) )


def command_authorize(store: db.Store, cfg: config.Config, args: argparse.Namespace) -> None:
    """The one-time OAuth grant for creating playlists (app/history/authorize.py)."""
    from app.history import authorize
    from app.models import streaming
    if store.scope == instances.CONTROL_SCOPE:
        # The keys belong to an instance: its playlists land in its listener's account.
        raise ManageError("authorize saves an instance's streaming keys: name the instance with --instance <id>")
    stored = streaming.load_all(store).get(args.service) or {}
    refresh = authorize.authorize(args.service, stored, port=args.port, open_browser=not args.no_browser)
    streaming.update(store, args.service, {"refresh_token": refresh})
    print(f"\nDone. The {args.service} refresh token is saved; playlists can be created now.")


def command_paths(cfg: config.Config) -> None:
    """Answers "where did it put my data", which is otherwise a question you
    can only settle by reading the source or the startup log."""

    def note( path: str ) -> str:
        return "" if Path( path ).exists() else "  (absent -- the bundled copy is used)"

    print( f"{'config':<14} {cfg.config_file}" )
    print( f"{'secret':<14} {cfg.secret_file}  (the secret key: back it up with the database)" )
    print( f"{'project dir':<14} {cfg.project_dir}  (relative paths in the config start here)" )
    print( f"{'url':<14} {cfg.url}  (from {cfg.url_source})" )
    print( f"{'app dir':<14} {cfg.app_dir}" )
    print( f"{'control':<14} {instances.control_path(cfg.app_dir)}  (the owner and the instance registry; plus -wal and -shm files while in use)" )
    print( f"{'instances':<14} {cfg.app_dir / instances.DIR_NAME}  (one folder per instance: app.db and storage)" )
    print( f"{'storage':<14} {cfg.storage_dir}" )
    print( f"{'logs':<14} {cfg.logs.dir}" )
    print( f"{'backups':<14} {cfg.backups.dir}" )
    print( f"{'static':<14} {cfg.static_dir}{note(cfg.static_dir)}" )
    print( f"{'language':<14} {cfg.language_file}{note(cfg.language_file)}" )
    if cfg.config_warning:
        print( f"{'warning':<14} {cfg.config_warning}" )

    # Whether the key sits inside the app dir decides what a backup has to
    # cover, so say which case this is rather than leaving it to be worked out
    # from the paths above.
    print( "" )
    print( f"Change any of these in {cfg.config_file} (server.app_dir moves the app dir)." )
    if cfg.secret_file.parent == cfg.app_dir:
        print( "Back up the app dir as a unit -- the databases are unreadable without secret.key." )
    else:
        print( "secret.key is NOT in the app dir. Back up config.yaml, secret.key and the app" )
        print( "dir together; the databases are unreadable without secret.key." )
    print( "`manage backup` is safe while the server runs. Copying a database by hand is not: the" )
    print( "copy can miss writes still in its -wal file." )
