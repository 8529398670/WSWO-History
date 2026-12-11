"""The play history's background work, as two jobs on the template's registry
(app/core/jobs.py) instead of the two threads _old/server.py ran:

  history-feed   reads the station's feed into the archive (was Refresher)
  history-links  matches tracks to each configured service (was LinkResolver)

Both are synchronous and run in the registry's worker thread, never on a
request. What they last did is kept here, in memory, for /api/history/status.

Each instance has its own archive, under its own storage directory
(<instance>/storage/history/history.db), its own streaming keys, and its own
record of what the jobs last did: Histories holds one History per instance,
and each job runs once for every active instance with that instance's
database (spec INST-9). Control has no history.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.core import db, instances
from app.history import archive, services
from app.models import streaming

FEED_JOB = "history-feed"
LINKS_JOB = "history-links"

# Where an instance's archive lives, inside its storage directory, which
# backups and instance exports carry.
DIR_NAME = "history"
DB_NAME = "history.db"


def archive_path(store: db.Store) -> Path:
    return store.storage_dir / DIR_NAME / DB_NAME


def apply_settings(cfg: Any) -> None:
    """Hand services.py the settings it reads: config.yaml's history
    section, the same for every instance."""
    services.settings["storefront"] = cfg.storefront
    services.settings["youtube_daily_searches"] = cfg.youtube_daily_searches


class NoHistory(Exception):
    """Control.db, which holds no instance's data, has no archive."""


class Histories:
    """Every instance's History, each made on first use, keyed by scope."""

    def __init__(self, settings: Callable[[], Any]) -> None:
        self.settings = settings
        # Called from a job's worker thread with (scope, plays added).
        self.on_new_plays: Callable[[str, int], None] | None = None
        self._lock = threading.Lock()
        self._by_scope: dict[str, History] = {}

    def apply_settings(self) -> None:
        apply_settings(self.settings())

    def for_store(self, store: db.Store) -> "History":
        """store's History: its archive, made or brought up to date the
        first time it is asked for."""
        if store.scope == instances.CONTROL_SCOPE:
            raise NoHistory()
        path = archive_path(store)
        with self._lock:
            found = self._by_scope.get(store.scope)
            if found is not None and found.db_path == path:
                return found
            history = History(path, store.scope, self.settings, self._notify)
            history.open()
            self._by_scope[store.scope] = history
            return history

    def _notify(self, scope: str, added: int) -> None:
        listener = self.on_new_plays
        if listener is not None:
            listener(scope, added)

    def _per_instance(self, manager: instances.Manager, run: Callable[["History", db.Store], tuple[str, str]]) -> Callable[[], tuple[str, str]]:
        """A job run once for each active instance, like housekeeping.per_scope
        but without control. One instance failing, by an error or by
        raising, is reported and the rest still run."""

        def job() -> tuple[str, str]:
            notes: list[str] = []
            errors: dict[str, str] = {}

            def visit(instance: instances.Instance, store: db.Store) -> None:
                note, error = run(self.for_store(store), store)
                notes.append(note)
                if error:
                    errors[instance.iid] = error

            for iid, failure in manager.each(visit).items():
                errors[iid] = str(failure) or type(failure).__name__
            note = notes[0] if len(notes) == 1 else f"ran in {len(notes)} instances"
            return note, "; ".join(f"{iid}: {errors[iid]}" for iid in sorted(errors))

        return job

    def feed_job(self, manager: instances.Manager) -> Callable[[], tuple[str, str]]:
        return self._per_instance(manager, lambda history, store: history.read_feed())

    def links_job(self, manager: instances.Manager) -> Callable[[], tuple[str, str]]:
        def run(history: History, store: db.Store) -> tuple[str, str]:
            with streaming.credentials(store):
                return history.resolve_links()

        return self._per_instance(manager, run)


class History:
    """One instance's archive: its location, its settings, and what the jobs
    last did there."""

    def __init__(self, db_path: Path, scope: str, settings: Callable[[], Any],
                 notify: Callable[[str, int], None] | None = None) -> None:
        # settings() is the running config's history section, read on every
        # pass so a [live] change on the Settings screen applies at once.
        self.db_path = db_path
        self.scope = scope
        self.settings = settings
        self._notify = notify
        self._lock = threading.Lock()
        self._feed: dict[str, Any] = {"last_attempt": None, "last_success": None, "error": None}
        self._links: dict[str, Any] = {"last_run": None, "resolvedThisRun": 0, "error": None, "services": {}}

    # -- setup ---------------------------------------------------------------

    def open(self) -> None:
        """Create the archive, or bring an older one up to the current schema,
        before the first request."""
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive.init_db(str(self.db_path)).close()

    def connect(self) -> Any:
        if not self.db_path.exists():
            # An instance restored from an export without one, or a fresh one.
            self.open()
        return archive.connect(str(self.db_path))

    def new_plays(self, added: int) -> None:
        """Tell this instance's open pages, and start matching."""
        if added and self._notify is not None:
            self._notify(self.scope, added)

    def apply_settings(self) -> None:
        apply_settings(self.settings())

    # -- status --------------------------------------------------------------

    def feed_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._feed)

    def links_status(self) -> dict[str, Any]:
        with self._lock:
            snapshot = dict(self._links)
            snapshot["services"] = {name: dict(state) for name, state in snapshot["services"].items()}
        return snapshot

    def _note_service(self, service: str, **fields: Any) -> None:
        with self._lock:
            self._links["services"].setdefault(service, {}).update(fields)

    # -- the feed ------------------------------------------------------------

    def read_feed(self) -> tuple[str, str]:
        """One read of the station's feed. A job: returns (note, error)."""
        now = datetime.now(timezone.utc).isoformat()
        cfg = self.settings()
        try:
            conn = self.connect()
            try:
                added = archive.fetch_and_update(conn, cfg.feed_url)
            finally:
                conn.close()
        except Exception as error:  # noqa: BLE001 -- recorded, retried next pass
            message = f"{type(error).__name__}: {error}"
            with self._lock:
                self._feed.update(last_attempt=now, error=message)
            return "", message
        with self._lock:
            self._feed.update(last_attempt=now, last_success=now, error=None)
        self.new_plays(added)
        return f"{added} new plays", ""

    # -- the links -----------------------------------------------------------

    def resolve_links(self) -> tuple[str, str]:
        """One batch per configured service. A job: returns (note, error).
        Each service keeps its own pace between calls and YouTube its daily
        budget, as before; a full batch simply waits for the next run."""
        cfg = self.settings()
        if not cfg.resolve_links:
            return "off", ""
        self.apply_settings()
        notes: list[str] = []
        errors: list[str] = []
        conn = self.connect()
        try:
            for service in services.resolving_services():
                try:
                    found, looked = self._resolve_batch(conn, service, cfg.links_batch, cfg.storefront)
                    notes.append(f"{service} {found}/{looked}")
                except services.NotConfigured as error:
                    self._note_service(service, error=str(error))
                except Exception as error:  # noqa: BLE001 -- one service failing must not stop the rest
                    message = f"{type(error).__name__}: {error}"
                    self._note_service(service, error=message)
                    errors.append(f"{service}: {message}")
        finally:
            conn.close()
        with self._lock:
            self._links.update(last_run=datetime.now(timezone.utc).isoformat(), error="; ".join(errors) or None)
        return ", ".join(notes) or "nothing configured", "; ".join(errors)

    def _resolve_batch(self, conn: Any, service: str, batch: int, country: str) -> tuple[int, int]:
        spec = services.SERVICES[service]
        budget = batch
        cap = services.daily_cap(service)
        if cap is not None:
            spent = archive.resolved_today(conn, service)
            budget = min(budget, max(0, cap - spent))
            self._note_service(service, spentToday=spent, dailyCap=cap)
            if not budget:
                # Out of quota until midnight UTC. Not an error.
                self._note_service(service, error=None, note="daily search budget spent")
                return 0, 0

        pending = archive.unlinked_tracks(conn, service, limit=budget)
        if not pending:
            self._note_service(service, error=None, note=None)
            return 0, 0

        pace = max(spec["pace"], 0)
        found = 0
        for index, (title, artist, _) in enumerate(pending):
            # The first call goes at once, so a single new play resolves quickly.
            if index and pace:
                time.sleep(pace)
            result = archive.resolve_track(service, title, artist, country)
            archive.save_link(conn, service, title, artist, result)
            if result:
                found += 1

        self._note_service(service, error=None, note=None, lastFound=found)
        with self._lock:
            self._links["resolvedThisRun"] += found
        return found, len(pending)
