"""The web server. This module only wires things together -- load config,
resolve assets, open the database, build the app, start and stop cleanly.
Every decision of substance lives in a module under app/core/, app/models/,
or app/routes/. If you find yourself adding business logic here, it belongs
in a route module or a new core module instead.

Started by `python -m app` (see app/__main__.py), never by pointing uvicorn
at it from the command line: host, port, and every other setting come from
config.yaml, and a second place to pass them would be a second source of
truth.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

from app.core import assets , bootstrap , changes , config , config_live , graceful , housekeeping , instances , jobs , language , live_reload , logs , server_lock
from app.core import metrics
from app.core import sse
from app.core import webhooks
from app.core.maintenance import Maintenance
from app.core.middleware import EXCEPTION_HANDLERS , AppVersion , NoStore , RateLimit , SecurityHeaders
from app.core.request_id import RequestID
from app.core.request_log import RequestLog
from app.core.security import LoadActor , ViewOnly
from app.core.static_files import StaticServer
from app.core.skill_origin import skill_origin
from app.models import webhooks as webhook_models
from app.history.runner import FEED_JOB, LINKS_JOB, Histories
from app.routes import build_routes

# Open pages per scope with a live screen (app/core/changes.py): each holds a
# connection while it is showing.
CHANGES_LIMIT = 256

# How often config.yaml is checked for edits made outside the Settings screen.
CONFIG_POLL_SECONDS = 2


def _publish_from_thread( loop: asyncio.AbstractEventLoop , hubs: sse.Hubs , scope: str ) -> None:
    """Hubs.publish from the log's writer thread. A loop already closed means
    the server is on its way out, and nobody is listening."""
    try:
        loop.call_soon_threadsafe( hubs.publish , scope , sse.CHANGED )
    except RuntimeError:
        pass


async def config_watch( settings: config_live.Holder ) -> None:
    """Apply edits to config.yaml made by hand, or by `config set`, while the
    server runs. See config_live.Holder.poll."""
    while True:
        await asyncio.sleep( CONFIG_POLL_SECONDS )
        try:
            await run_in_threadpool( settings.poll )
        except Exception as error:  # noqa: BLE001 -- a bad poll must never take the server down
            print( f"[config] check failed: {error}" , flush=True )


def build_app(
    settings: config_live.Holder ,
    manager: instances.Manager ,
    lang: language.Language ,
    static_server: StaticServer ,
    version: str = "dev" ,
    reload_watcher: live_reload.Watcher | None = None ,
) -> Starlette:
    # The configuration the server started with: what is set up once (the
    # body limit, the log's routes and directory). Everything read per
    # request comes from settings, which follows edits to config.yaml.
    cfg = settings.boot()
    # The activity log writes from its own thread; closing it, last, lets the
    # final requests make it to disk.
    logger = logs.Logger( cfg.logs , cfg.secret_key , cfg.encrypt_at_rest )
    # Each instance's activity log is its own, under its own directory and
    # root key (spec INST-29); this one is the control log.
    logger.scoped( logs.instance_scopes( manager , cfg.secret_key ) )

    # A change to config.yaml reaches the activity log's own settings, and is
    # reported on stdout and in the log itself.
    settings.on_change( lambda old , new: logger.apply( new.logs ) )

    def report( level: str , message: str , detail: dict ) -> None:
        print( f"[config] {message}" , flush=True )
        logger.system( level , message , detail )

    settings.report = report

    # Job records live in control.db; the jobs themselves run in every
    # database (housekeeping.per_scope).
    registry = jobs.Registry( manager.control , logger )
    housekeeping.register( registry , manager , settings , logger )
    dispatcher = webhooks.Dispatcher( manager , settings )
    dispatcher.registry = registry
    registry.register( webhooks.JOB_NAME , webhooks.JOB_INTERVAL_SECONDS , dispatcher.run )

    def job_failed( name: str ) -> None:
        # Not its own failure: that would queue a delivery about being unable
        # to deliver.
        if name != webhooks.JOB_NAME:
            dispatcher.emit( manager.control , webhook_models.EVENT_JOB_FAILED , { "job": name } )

    registry.on_failure = job_failed
    # Nudges open pages when something they show changes. See app/core/changes.
    notifier = changes.Notifier( CHANGES_LIMIT )
    # Jobs belong to the whole server, so every scope hears.
    registry.on_change = lambda _name: notifier.tell_everyone_from_thread( "jobs" )
    # One live-tail hub per scope, so a page hears only its own log.
    log_hubs = sse.Hubs()

    # The station's play history (app/history/). Each instance has its own
    # archive under its own storage, its own streaming keys and its own live
    # stream of new plays; the two jobs that keep it current run once per
    # instance (spec INST-9).
    histories = Histories(lambda: settings.get().history)
    histories.apply_settings()
    history_hubs = sse.Hubs(max_clients=64)
    if cfg.history.refresh_seconds > 0:
        registry.register(FEED_JOB, cfg.history.refresh_seconds, histories.feed_job(manager))
    registry.register(LINKS_JOB, cfg.history.links_interval_seconds, histories.links_job(manager))
    measured = metrics.Metrics()

    @asynccontextmanager
    async def lifespan( app: Starlette ) -> AsyncIterator[ None ]:
        loop = asyncio.get_running_loop()
        notifier.loop = loop
        logger.on_flushed = lambda scope: _publish_from_thread( loop , log_hubs , scope )
        dispatcher.loop = loop

        def new_plays(scope: str, added: int) -> None:
            # From the feed job's worker thread: tell this instance's open
            # pages, and match the new tracks now rather than at the next
            # links run.
            try:
                loop.call_soon_threadsafe(history_hubs.publish, scope, sse.event("plays", str(added)))
            except RuntimeError:
                return  # The loop is closed: the server is on its way out.

            def start_links() -> None:
                try:
                    registry.run_now(LINKS_JOB)
                except (jobs.JobRunningError, jobs.UnknownJobError):
                    pass

            loop.call_soon_threadsafe(start_links)

        histories.on_new_plays = new_plays
        logger.start()
        logger.system( logs.LEVEL_INFO , "server started" , { "version": version } )
        if cfg.secret_migrated:
            logger.system( logs.LEVEL_WARN , "secret key moved to secret.key" , { "config": str( cfg.config_file ) , "secret": str( cfg.secret_file ) } )
        watcher = asyncio.create_task( config_watch( settings ) )
        registry.start()
        try:
            yield
        finally:
            # By now requests have finished and streams have ended (serve's
            # on_stop). Jobs next, since they write to the log; the log last.
            watcher.cancel()
            dispatcher.loop = None
            histories.on_new_plays = None
            await registry.stop()
            notifier.loop = None
            notifier.close()
            log_hubs.close()
            history_hubs.close()
            logger.on_flushed = None
            logger.system( logs.LEVEL_INFO , "server stopped" )
            await run_in_threadpool( logger.close )

    app = Starlette(
        routes=build_routes( static_server , reload_watcher ) ,
        # Outermost first. Every request gets its reference and is counted,
        # whatever becomes of it; headers go on everything; the body limit is
        # here rather than Starlette's max_body_size= because that one sits
        # outside all of this, and its 413 would have neither; the rate limit
        # runs before anything touches the database, so a flood is cheap to
        # refuse; then the caller is resolved once for every route behind it;
        # then each request is written to the activity log, knowing who made
        # it; then maintenance mode can refuse it, knowing who asked; and only after
        # that does a viewer's write get its 403, so during maintenance it gets the 503.
        middleware=[
            Middleware( RequestID ) ,
            Middleware( metrics.MeasureRequests , metrics=measured ) ,
            Middleware( NoStore ) ,
            Middleware( AppVersion , version=version ) ,
            Middleware( SecurityHeaders , settings=settings ) ,
            Middleware( RequestBodyLimitMiddleware , max_body_size=cfg.body_limit_bytes ) ,
            Middleware( RateLimit , settings=settings , logger=logger ) ,
            Middleware( LoadActor , manager=manager , settings=settings ) ,
            Middleware( RequestLog , settings=settings , logger=logger ) ,
            Middleware( Maintenance , settings=settings ) ,
            Middleware( ViewOnly ) ,
        ] ,
        exception_handlers=EXCEPTION_HANDLERS ,
        lifespan=lifespan ,
    )
    app.state.settings = settings
    # control.db and every instance. There is no app.state.store: a request
    # reads the one database its credential names (get_store, spec INST-7).
    app.state.instances = manager
    app.state.logs = logger
    app.state.jobs = registry
    app.state.webhooks = dispatcher
    app.state.changes = notifier
    app.state.log_hubs = log_hubs
    app.state.histories = histories
    app.state.history_hubs = history_hubs
    app.state.metrics = measured
    app.state.language = lang
    # Reported to MCP clients as serverInfo.version.
    app.state.version = version
    # Reported by /api/me, so ProjectPortal can tell an app behind its template.
    app.state.skill , app.state.skill_commit = skill_origin()
    app.state.live_reload = reload_watcher
    return app


def serve( version: str ) -> None:
    cfg = config.load()
    if cfg.rotation_pending:
        raise RuntimeError( config.ROTATION_PENDING_MESSAGE )
    if cfg.rotation_finished:
        print( f"[secret] finished a key rotation that had been cut short; the new key is in {cfg.secret_file}" , flush=True )
    # Held until the process ends. See app/core/server_lock.py.
    lock = server_lock.acquire( cfg.app_dir / config.SERVER_LOCK_NAME , timeout_seconds=5 )
    if lock is None:
        raise RuntimeError( f"another server is already running on {cfg.app_dir}" )
    # Everything in static_dir is public, so it may not be, hold, or sit
    # inside the config or state directory. See app/core/assets.py.
    assets.check_static_dir( cfg.static_dir , cfg.config_file.parent , cfg.app_dir , cfg.secret_file , cfg.database_path )
    bundle = assets.resolve( cfg.static_dir , cfg.language_file )
    # control.db and every instance's database (spec INST-1, INST-3). A
    # server from before instances is moved into one here, before serving
    # (INST-40).
    manager = instances.Manager.open( cfg )
    lang = language.parse( bundle.language_yaml )
    static_server = StaticServer( bundle.static_dir )

    bootstrap.ensure_first_admin( manager , cfg , "Owner" )

    # Tell open pages about a change to the frontend (server.live_reload).
    # See app/core/live_reload.py.
    reload_watcher = live_reload.Watcher( bundle.static_dir ) if cfg.live_reloads( version ) else None
    app = build_app( config_live.Holder( cfg ) , manager , lang , static_server , version , reload_watcher )

    print( f"[start] {cfg.project_name} {version} listening on {cfg.listen_address} (secure cookies: {cfg.secure_cookies})" )
    print( f"[url]    {cfg.url}  (from {cfg.url_source})" )
    if cfg.config_created:
        print( f"[config] {cfg.config_file} (created; edits apply while the server runs)" )
    else:
        print( f"[config] {cfg.config_file} (edits apply while the server runs)" )
    if cfg.secret_migrated:
        print( f"[secret] {cfg.secret_file}" )
        print( "[secret] ================================================================" )
        print( f"[secret] MOVED server.secret_key out of {cfg.config_file}" )
        print( f"[secret] into {cfg.secret_file} (mode 0600). config.yaml holds no secret now." )
        print( "[secret] Back secret.key up with the database: nothing else can read it." )
        print( "[secret] ================================================================" )
    elif cfg.secret_created:
        print( f"[secret] {cfg.secret_file} (created, with a new key -- back it up)" )
    else:
        print( f"[secret] {cfg.secret_file}" )
    if cfg.config_warning:
        print( f"[config] warning: {cfg.config_warning}" )
    print( f"[state]  {cfg.app_dir}" )
    if cfg.logs.enabled:
        print( f"[logs]   {cfg.logs.dir} (keeping {cfg.logs.retention_days} days, up to {cfg.logs.max_total_bytes // 1024 // 1024} MB)" )
    print( f"[assets] {bundle.source}" , flush=True )

    def stop_waiting() -> None:
        """Before uvicorn waits for connections: it would otherwise wait the
        full 10 seconds for a request that is never going to finish."""
        app.state.changes.close()
        app.state.log_hubs.close()
        app.state.history_hubs.close()
        if reload_watcher is not None:
            reload_watcher.close()

    try:
        graceful.run(
            app ,
            on_stop=stop_waiting ,
            host=cfg.host ,
            port=cfg.port ,
            # An empty Server header keeps the response from advertising which
            # server and version is running -- free reconnaissance otherwise.
            server_header=False ,
            # Proxy trust is server.trust_proxy, applied by the rate limiter's
            # client_ip(); uvicorn's own X-Forwarded-For handling would be a
            # second, differently configured answer to the same question.
            proxy_headers=False ,
            # Idle keep-alive connections are dropped rather than held until the
            # process runs out of sockets; in-flight requests get 10s to finish
            # on shutdown so the database is never left mid-write.
            timeout_keep_alive=75 ,
            timeout_graceful_shutdown=10 ,
            lifespan="on" ,
            log_level="info" ,
            # Every request is in the activity log already, and with logs.echo
            # on, a one-line summary goes to stdout from there (with the real
            # client address and who it was); uvicorn's own line would repeat it.
            access_log=False ,
        )
    finally:
        # Instance databases still borrowed are let go as they are given back.
        manager.close()
