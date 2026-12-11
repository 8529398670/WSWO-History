"""Moving the archive between servers: a full copy out, and a merge in.

Export is a consistent snapshot of history.db made with SQLite's backup API,
so it is safe while the feed job writes.

Import never replaces the archive. It merges: every play the file has that this
archive lacks is added, and every play already here is left alone, so the
plays this server has logged since it started are kept. A play is the same play
when its title, artist, album and the feed's own timestamp match -- the plays
table's UNIQUE key, the same rule the feed reader uses.

Two kinds of file are taken:

  history.db   this app's archive, or the original app's (_old/). Plays and
               streaming-service matches both come across.
  .csv         the "Every play" export (HISTORY_HEADER). Plays, and each
               service's id/URL/URI where the row has one.

A service match from the file fills a track that has none here (no row, or a
recorded miss); a match this archive already has is never overwritten.
"""
from __future__ import annotations

import csv
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from app.history import archive, services

SQLITE_MAGIC = b"SQLite format 3\x00"

# One import at a time per archive: two merges into the same file would only
# wait on each other's write lock, and the second would report nothing useful.
# Each instance has its own archive, so one instance's import never holds up
# another's.
_busy_lock = threading.Lock()
_busy: set[Path] = set()


class ImportError_(ValueError):
    """The file is not something this can import. The message says why."""


class ImportBusyError(Exception):
    pass


PLAY_COLUMNS = ("title", "artist", "album", "played_at", "show_name",
                "played_at_utc", "played_at_et", "cover", "duration")
SERVICE_TABLE_COLUMNS = ("track_key", "service", "service_id", "url", "uri", "title", "artist",
                         "matched_title", "matched_artist", "matched_album", "score", "extra", "checked_at")

# Fill a track's match only where this archive has none: a hit here is kept.
_SERVICE_UPSERT = '''
    ON CONFLICT(track_key, service) DO UPDATE SET
        service_id = excluded.service_id,
        url = excluded.url,
        uri = excluded.uri,
        matched_title = excluded.matched_title,
        matched_artist = excluded.matched_artist,
        matched_album = excluded.matched_album,
        score = excluded.score,
        extra = excluded.extra,
        checked_at = excluded.checked_at
    WHERE track_services.service_id IS NULL AND excluded.service_id IS NOT NULL
'''


# -- export ----------------------------------------------------------------------


def export_db(db_path: Path, dest: Path) -> None:
    """A consistent copy of the archive at dest, taken while it may be written."""
    source = archive.connect(str(db_path))
    try:
        target = sqlite3.connect(str(dest))
        try:
            source.backup(target)
            # One self-contained file: no -wal beside it to lose in a download.
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            target.close()
    finally:
        source.close()


# -- import ----------------------------------------------------------------------


def sniff(head: bytes) -> str:
    """'sqlite' or 'csv' from a file's first bytes, or raises ImportError_."""
    if head.startswith(SQLITE_MAGIC):
        return "sqlite"
    text = head.lstrip(b"\xef\xbb\xbf")
    if text.startswith(archive.HISTORY_HEADER[0].encode()):
        return "csv"
    raise ImportError_("the file is neither a history.db nor an \"Every play\" CSV export")


def import_file(db_path: Path, source: Path, work_dir: Path) -> dict[str, int | str]:
    """Merges source into the archive at db_path. Returns what changed:
    kind, plays (rows in the file), added, skipped, links (matches filled).
    Raises ImportError_ for a file it cannot read, ImportBusyError while
    another import runs."""
    with _busy_lock:
        if db_path in _busy:
            raise ImportBusyError()
        _busy.add(db_path)
    try:
        with source.open("rb") as handle:
            kind = sniff(handle.read(64))
        if kind == "sqlite":
            result = _merge_sqlite(db_path, source, work_dir)
        else:
            result = _merge_csv(db_path, source)
        result["kind"] = kind
        return result
    finally:
        with _busy_lock:
            _busy.discard(db_path)


def _merge_sqlite(db_path: Path, source: Path, work_dir: Path) -> dict[str, int | str]:
    # Check it is an archive before touching it: init_db would happily create
    # empty tables in any SQLite file and report nothing added.
    try:
        probe = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        try:
            tables = {row[0] for row in probe.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            columns = {row[1] for row in probe.execute("PRAGMA table_info(plays)")}
        finally:
            probe.close()
    except sqlite3.DatabaseError as cause:
        raise ImportError_(f"the database could not be read: {cause}") from None
    if "plays" not in tables or not {"title", "artist", "album", "played_at"} <= columns:
        raise ImportError_("the database has no plays table, so it is not a play history archive")

    # Bring the file up to the current schema (older archives lack columns and
    # sortable timestamps) on the upload itself, which is a scratch copy.
    try:
        archive.init_db(str(source)).close()
    except sqlite3.DatabaseError as cause:
        raise ImportError_(f"the database could not be updated to this version: {cause}") from None

    conn = archive.connect(str(db_path))
    try:
        conn.execute("ATTACH DATABASE ? AS src", (str(source),))
        plays = conn.execute("SELECT COUNT(*) FROM src.plays").fetchone()[0]
        cols = ", ".join(PLAY_COLUMNS)
        before = conn.total_changes
        conn.execute(f"INSERT OR IGNORE INTO main.plays ({cols}) SELECT {cols} FROM src.plays ORDER BY id")
        added = conn.total_changes - before

        # Artwork and length the file has for a play this archive logged without.
        conn.execute('''
            UPDATE main.plays SET
                cover = COALESCE(NULLIF(main.plays.cover, ''), s.cover),
                duration = COALESCE(main.plays.duration, s.duration)
            FROM (SELECT title, artist, album, played_at, cover, duration FROM src.plays
                  WHERE COALESCE(cover, '') <> '' OR duration IS NOT NULL) AS s
            WHERE main.plays.title IS s.title AND main.plays.artist IS s.artist
              AND main.plays.album IS s.album AND main.plays.played_at IS s.played_at
              AND ((COALESCE(main.plays.cover, '') = '' AND COALESCE(s.cover, '') <> '')
                   OR (main.plays.duration IS NULL AND s.duration IS NOT NULL))
        ''')

        cols = ", ".join(SERVICE_TABLE_COLUMNS)
        before = conn.total_changes
        conn.execute(f"INSERT INTO main.track_services ({cols}) SELECT {cols} FROM src.track_services WHERE true "
                     + _SERVICE_UPSERT)
        links = conn.total_changes - before
        conn.commit()
        conn.execute("DETACH DATABASE src")
    except sqlite3.DatabaseError as cause:
        conn.rollback()
        raise ImportError_(f"the merge failed and nothing was changed: {cause}") from None
    finally:
        conn.close()
    return {"plays": plays, "added": added, "skipped": plays - added, "links": links}


def _csv_rows(source: Path) -> Iterator[dict[str, str]]:
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = {"Played At (UTC)", "Title", "Artist"} - set(reader.fieldnames or ())
        if missing:
            raise ImportError_("the CSV is missing the column(s): " + ", ".join(sorted(missing)))
        yield from reader


def _service_columns() -> Iterable[tuple[str, str, str, str]]:
    for name in services.ORDER:
        spec = services.SERVICES[name]
        yield name, spec["id_label"], f"{spec['label']} URL", f"{spec['label']} URI"


def _merge_csv(db_path: Path, source: Path) -> dict[str, int | str]:
    now = datetime.now(timezone.utc).isoformat()
    play_rows = []
    link_rows = {}
    bad = 0
    try:
        for row in _csv_rows(source):
            title = (row.get("Title") or "").strip()
            artist = (row.get("Artist") or "").strip()
            album = (row.get("Album") or "").strip()
            if not title and not artist:
                bad += 1
                continue
            try:
                utc_dt = datetime.fromisoformat((row.get("Played At (UTC)") or "").strip()).astimezone(timezone.utc)
            except ValueError:
                bad += 1
                continue
            et_dt = archive.to_eastern(utc_dt)
            show = (row.get("Show Name") or "").strip() or archive.get_show_name(et_dt)
            try:
                duration = int((row.get("Duration (s)") or "").strip())
            except ValueError:
                duration = None
            # The feed's own format, so the UNIQUE key matches what the feed
            # reader stored for the same play.
            played_at = utc_dt.strftime(archive.SOURCE_TS_FORMAT)
            play_rows.append((title, artist, album, played_at, show,
                              utc_dt.isoformat(), et_dt.isoformat(), None, duration))
            for name, id_col, url_col, uri_col in _service_columns():
                service_id = (row.get(id_col) or "").strip()
                if not service_id:
                    continue
                key = (archive.link_key(title, artist), name)
                link_rows.setdefault(key, (key[0], name, service_id, (row.get(url_col) or "").strip() or None,
                                           (row.get(uri_col) or "").strip() or None, title, artist,
                                           None, None, None, None, None, now))
    except (UnicodeDecodeError, csv.Error) as cause:
        raise ImportError_(f"the CSV could not be read: {cause}") from None
    if not play_rows:
        raise ImportError_("the CSV has no plays in it")

    conn = archive.connect(str(db_path))
    try:
        before = conn.total_changes
        conn.executemany(f"INSERT OR IGNORE INTO plays ({', '.join(PLAY_COLUMNS)}) VALUES ({', '.join('?' * len(PLAY_COLUMNS))})",
                         reversed(play_rows))  # the export is newest first
        added = conn.total_changes - before
        before = conn.total_changes
        conn.executemany(f"INSERT INTO track_services ({', '.join(SERVICE_TABLE_COLUMNS)}) "
                         f"VALUES ({', '.join('?' * len(SERVICE_TABLE_COLUMNS))}) " + _SERVICE_UPSERT,
                         list(link_rows.values()))
        links = conn.total_changes - before
        conn.commit()
    except sqlite3.DatabaseError as cause:
        conn.rollback()
        raise ImportError_(f"the merge failed and nothing was changed: {cause}") from None
    finally:
        conn.close()
    return {"plays": len(play_rows) + bad, "added": added, "skipped": len(play_rows) - added + bad, "links": links}
