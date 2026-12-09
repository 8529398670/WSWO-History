"""The play history's background work, as two jobs on the template's registry
(app/core/jobs.py) instead of the two threads _old/server.py ran:

  history-feed   reads the station's feed into the archive (was Refresher)
  history-links  matches tracks to each configured service (was LinkResolver)

Both are synchronous and run in the registry's worker thread, never on a
request. What they last did is kept here, in memory, for /api/history/status.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.history import archive, services

FEED_JOB = "history-feed"
LINKS_JOB = "history-links"


class History:
    """The archive's location, its settings, and what the jobs last did."""

    def __init__(self, db_path: Path, settings: Callable[[], Any]) -> None:
        # settings() is the running config's history section, read on every
        # pass so a [live] change on the Settings screen applies at once.
        self.db_path = db_path
        self.settings = settings
        self.on_new_plays: Callable[[int], None] | None = None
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
        return archive.connect(str(self.db_path))

    def apply_settings(self) -> None:
        """Hand services.py the settings it reads."""
        cfg = self.settings()
        services.settings["storefront"] = cfg.storefront
        services.settings["youtube_daily_searches"] = cfg.youtube_daily_searches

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
        if added and self.on_new_plays is not None:
            self.on_new_plays(added)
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
