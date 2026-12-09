"""The play archive: the station's feed read into a plain SQLite file, the
queries the History screen and the exports run, and the cache of each track's
id on each streaming service.

Ported from _old/backup.py. It is a separate file from the app's own database
on purpose: this is public radio data, it needs GROUP BY and COUNT over tens of
thousands of rows, and the app's store is an encrypted key/value table that can
do neither. It lives at <app dir>/storage/history/history.db, so backups carry
it (app/core/backup.py snapshots it with SQLite's backup API).
"""
from __future__ import annotations

import io
import urllib.request
import xml.etree.ElementTree as ET
import sqlite3
import csv
import json
import re
import sys
from datetime import datetime, timedelta, timezone

from app.history import services

# Use modern zoneinfo to strictly enforce Eastern Time, regardless of server config.
try:
    from zoneinfo import ZoneInfo
    EASTERN_TZ = ZoneInfo("America/New_York")
except ImportError:
    # Fallback for Python < 3.9
    EASTERN_TZ = None

# ==========================================
# SCHEDULE CONFIGURATION
# ==========================================
# All times outside of these defined blocks will default to this show name:
DEFAULT_SHOW_NAME = "Oldies 97.3"

# Define your specialty shows in the gaps.
# 1 = Sunday, 2 = Monday, 3 = Tuesday, 4 = Wednesday, 5 = Thursday, 6 = Friday, 7 = Saturday
# Times are 24-hour format ("HH:MM"). End times are exclusive.
SPECIALTY_SHOWS = [
    # Sunday
    {"day": 1, "start": "09:30", "end": "10:00", "name": "Alpha and Omega Ministries"},
    {"day": 1, "start": "18:00", "end": "21:00", "name": "Kel Crum"},
    {"day": 1, "start": "21:30", "end": "22:00", "name": "Sunday Night Music and Conversation"},
    {"day": 1, "start": "23:00", "end": "00:00", "name": "The Dayton Scene"},

    # Monday
    {"day": 2, "start": "00:00", "end": "01:00", "name": "The Dayton Scene"},
    {"day": 2, "start": "15:00", "end": "19:00", "name": "Panama Jack"},

    # Tuesday
    {"day": 3, "start": "10:00", "end": "14:00", "name": "JC Kelly"},

    # Wednesday
    {"day": 4, "start": "20:00", "end": "23:00", "name": "The Wax Carnival"},

    # Thursday
    {"day": 5, "start": "10:00", "end": "14:00", "name": "John Bennett"},

    # Friday
    {"day": 6, "start": "07:00", "end": "10:00", "name": "Doctor Rock"},
    {"day": 6, "start": "18:00", "end": "21:00", "name": "Funky Fridays"},

    # Saturday
    {"day": 7, "start": "07:00", "end": "08:00", "name": "Cool Bobby Bs Doo Wop Stop"},
    {"day": 7, "start": "08:00", "end": "09:00", "name": "Swinging Down the Lane"},
    {"day": 7, "start": "14:00", "end": "18:00", "name": "Gary Quinn"},
    {"day": 7, "start": "19:00", "end": "22:00", "name": "Joey B"},
]

DB_NAME = 'history.db'

# Upstream sends UTC timestamps in this format, e.g. "08 Aug 2026 16:47:36".
SOURCE_TS_FORMAT = "%d %b %Y %H:%M:%S"

# CSV layouts. The summary is the canonical "export" the web UI mirrors.
#
# The service columns are appended, never inserted, and are generated from the
# registry rather than typed out -- adding a fourth service widens every export
# on its own. Appending matters: a downstream script reading these by position
# keeps working, which is the same reason the play count stays out of the
# history export entirely (see history_csv_row).
SERVICE_COLUMNS = []
for _name in services.ORDER:
    _spec = services.SERVICES[_name]
    SERVICE_COLUMNS += [_spec['id_label'], f"{_spec['label']} URL", f"{_spec['label']} URI"]

SUMMARY_HEADER = ['Title', 'Artist', 'Album', 'Show Name', 'Play Count'] + SERVICE_COLUMNS
HISTORY_HEADER = ['Played At (Eastern)', 'Played At (UTC)', 'Title', 'Artist', 'Album',
                  'Show Name', 'Duration (s)'] + SERVICE_COLUMNS

# One row per distinct track rather than per play -- the shape a playlist is
# actually built from. Match Score is how well the service's result matched the
# station's text; see services.match_score.
PLAYLIST_HEADER = (['Title', 'Artist', 'Album', 'Show Name', 'Play Count',
                    'First Played (Eastern)', 'Last Played (Eastern)'] +
                   SERVICE_COLUMNS + [f"{services.SERVICES[n]['label']} Match" for n in services.ORDER])


def to_eastern(utc_dt):
    """Converts an aware UTC datetime to Eastern Time."""
    if EASTERN_TZ:
        return utc_dt.astimezone(EASTERN_TZ)
    return utc_dt.astimezone()


def parse_program_ts(played_at_str):
    """
    Parses an upstream timestamp string into (utc_dt, eastern_dt).
    Raises ValueError if the string is not in the expected format.
    """
    utc_dt = datetime.strptime(played_at_str, SOURCE_TS_FORMAT).replace(tzinfo=timezone.utc)
    return utc_dt, to_eastern(utc_dt)


def get_show_name(local_dt):
    """
    Checks the local time against the SPECIALTY_SHOWS config.
    Returns the specialty show name if it matches, otherwise defaults.
    """
    # Python's isoweekday() returns 1 (Mon) through 7 (Sun).
    # This formula safely converts it so 1=Sun, 2=Mon, 3=Tue, 4=Wed, 5=Thu, 6=Fri, 7=Sat.
    current_day = (local_dt.isoweekday() % 7) + 1
    current_time = local_dt.strftime("%H:%M")

    for show in SPECIALTY_SHOWS:
        if show["day"] == current_day and show["start"] <= current_time < show["end"]:
            return show["name"]

    return DEFAULT_SHOW_NAME


def connect(db_path):
    """A connection for one piece of work. Any thread may call it."""
    conn = sqlite3.connect(db_path, timeout=15)
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(db_path):
    conn = sqlite3.connect(db_path, timeout=15)
    cursor = conn.cursor()

    # WAL lets the web server read while the cron job writes.
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=10000")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS plays (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            artist TEXT,
            album TEXT,
            played_at TEXT,
            show_name TEXT,
            played_at_utc TEXT,
            played_at_et TEXT,
            cover TEXT,
            duration INTEGER,
            UNIQUE(title, artist, album, played_at)
        )
    ''')

    # One resolved streaming link per track, not per play -- see the
    # "Streaming service links" section below for why this table exists at all.
    #
    # Superseded by track_services, which holds the same thing for any number of
    # services. Still created so an older database opens without an error, and
    # still populated by nothing: migrate_db() copies its rows across once.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS track_links (
            track_key TEXT PRIMARY KEY,
            title TEXT,
            artist TEXT,
            apple_url TEXT,
            apple_artist TEXT,
            apple_title TEXT,
            apple_album TEXT,
            checked_at TEXT NOT NULL
        )
    ''')

    # One row per (track, service). The service's own id is the column that
    # matters: a URL is a link, an id is what a playlist API takes, and the id
    # cannot be recovered from a search after the fact without spending the
    # whole rate limit again. `score` records how well the result matched the
    # station's text, so a playlist can demand a better match than a link does.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS track_services (
            track_key TEXT NOT NULL,
            service TEXT NOT NULL,
            service_id TEXT,
            url TEXT,
            uri TEXT,
            title TEXT,
            artist TEXT,
            matched_title TEXT,
            matched_artist TEXT,
            matched_album TEXT,
            score REAL,
            extra TEXT,
            checked_at TEXT NOT NULL,
            PRIMARY KEY (track_key, service)
        )
    ''')

    migrate_db(conn)
    conn.commit()
    return conn


def migrate_db(conn):
    """Brings older databases up to the current schema without losing rows."""
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(plays)")
    columns = {col[1] for col in cursor.fetchall()}

    if "show_name" not in columns:
        cursor.execute(f"ALTER TABLE plays ADD COLUMN show_name TEXT DEFAULT '{DEFAULT_SHOW_NAME}'")

    for column, column_type in (("played_at_utc", "TEXT"), ("played_at_et", "TEXT"),
                                ("cover", "TEXT"), ("duration", "INTEGER")):
        if column not in columns:
            cursor.execute(f"ALTER TABLE plays ADD COLUMN {column} {column_type}")

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_plays_played_at_utc ON plays(played_at_utc DESC)")

    # The history view shows each track's archive-wide play count, which is a
    # COUNT(*) per row. Without this index that subquery scans the whole table
    # once for every row on the page -- fine at 300 plays, not at 300,000.
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_plays_track ON plays(title, artist, album)")

    # Backfill sortable timestamps for rows written before those columns existed.
    cursor.execute("SELECT id, played_at FROM plays WHERE played_at_utc IS NULL AND played_at IS NOT NULL")
    updates = []
    for row_id, played_at in cursor.fetchall():
        try:
            utc_dt, local_dt = parse_program_ts(played_at)
        except ValueError:
            continue
        updates.append((utc_dt.isoformat(), local_dt.isoformat(), row_id))

    if updates:
        cursor.executemany("UPDATE plays SET played_at_utc = ?, played_at_et = ? WHERE id = ?", updates)
        print(f"Backfilled Eastern timestamps for {len(updates)} existing rows.")

    # Counting a day's resolutions against a quota is a per-service scan of
    # checked_at, which is otherwise a full table scan of a growing table.
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_track_services_checked ON track_services(service, checked_at)")

    migrate_track_links(conn)


# The song id sits in the query string of a stored trackViewUrl
# (.../album/name/1443423089?i=1443423093) and the storefront is the first path
# segment. Both are recoverable, which is the whole point of doing this here:
# re-resolving an archive through Apple's rate limit takes hours, and the answer
# is already on disk.
_APPLE_URL_PARTS = re.compile(r'https?://[^/]+/([a-z]{2})/.*[?&]i=(\d+)')


def migrate_track_links(conn):
    """Moves the Apple-only cache into track_services, once."""
    cursor = conn.cursor()

    already = cursor.execute(
        "SELECT COUNT(*) FROM track_services WHERE service = 'apple'").fetchone()[0]
    if already:
        return

    rows = cursor.execute('''
        SELECT track_key, title, artist, apple_url, apple_title, apple_artist, apple_album, checked_at
        FROM track_links
    ''').fetchall()
    if not rows:
        return

    moved = []
    for key, title, artist, url, m_title, m_artist, m_album, checked_at in rows:
        track_id = uri = None
        parts = _APPLE_URL_PARTS.match(url or '')
        if parts:
            storefront, track_id = parts.group(1), parts.group(2)
            # The stored URL is kept exactly as Apple gave it -- it works, it is
            # what a fresh resolve produces, and it lands on the album the track
            # was found on rather than a bare song page. Only the id was
            # missing, and only the id is added.
            uri = services.apple_app_uri(track_id, storefront)

        # A row with no id is still worth carrying: it records that the track was
        # already checked, so the resolver does not queue it again. It is left
        # with a NULL id, which is what makes it eligible for the id backfill in
        # unlinked_tracks() below.
        moved.append((key, 'apple', track_id, url, uri, title, artist,
                      m_title, m_artist, m_album,
                      services.match_score(title, artist, m_title, m_artist) if m_title else None,
                      checked_at))

    cursor.executemany('''
        INSERT OR IGNORE INTO track_services
            (track_key, service, service_id, url, uri, title, artist,
             matched_title, matched_artist, matched_album, score, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', moved)

    with_ids = sum(1 for row in moved if row[2])
    print(f"Migrated {len(moved)} Apple link(s) into track_services; "
          f"{with_ids} carried a song id recoverable from the stored URL.")


def fetch_and_update(conn, url, timeout=20):
    """
    Pulls the upstream history feed and stores any plays we have not seen.
    Returns the number of newly inserted rows. Raises on network/parse failure.
    """
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        xml_data = response.read()

    root = ET.fromstring(xml_data)

    cursor = conn.cursor()
    added_count = 0

    for song in root.findall('song'):
        title = (song.findtext('title') or "").strip()
        artist = (song.findtext('artist') or "").strip()
        album = (song.findtext('album') or "").strip()
        cover = (song.findtext('cover') or "").strip()
        played_at_str = (song.findtext('programStartTS') or "").strip()

        try:
            duration = int((song.findtext('duration') or "").strip())
        except ValueError:
            duration = None

        if not title and not artist:
            continue

        try:
            utc_dt, local_dt = parse_program_ts(played_at_str)
            show_name = get_show_name(local_dt)
        except ValueError as e:
            print(f"Warning: Could not parse timestamp '{played_at_str}': {e}", file=sys.stderr)
            continue

        try:
            cursor.execute('''
                INSERT OR IGNORE INTO plays
                    (title, artist, album, played_at, show_name, played_at_utc, played_at_et, cover, duration)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (title, artist, album, played_at_str, show_name,
                  utc_dt.isoformat(), local_dt.isoformat(), cover or None, duration))

            if cursor.rowcount > 0:
                added_count += 1
            elif cover or duration is not None:
                # Already logged, but the feed may now carry artwork we did not have.
                cursor.execute('''
                    UPDATE plays
                    SET cover = COALESCE(NULLIF(cover, ''), ?), duration = COALESCE(duration, ?)
                    WHERE title = ? AND artist = ? AND album = ? AND played_at = ?
                ''', (cover or None, duration, title, artist, album, played_at_str))
        except sqlite3.Error as e:
            print(f"Database error: {e}", file=sys.stderr)

    conn.commit()
    return added_count


# ==========================================
# Streaming service links
# ==========================================
# A search URL is the only link the feed's text can produce on its own, and for
# Apple that is not enough: the music:// scheme has no /search route and the
# https search page is not one of Apple's universal-link paths, so a search
# link opens a web page and never the app. A link to a specific *song* is a
# universal link, and does open the app.
#
# So each distinct track is looked up once per service and the id it returns is
# cached here. Tracks a catalogue does not have keep falling back to the search
# URL the front end builds on its own.
#
# The id, not the URL, is the reason this is worth doing early. A link only has
# to be good enough to click; a playlist entry has to be an exact id, and
# collecting a few thousand of those inside somebody's rate limit is measured in
# days. Doing it now means that when the keys arrive, building a playlist is one
# call over a list that is already sitting in the database and in the CSV.

# How long a miss is trusted before the track is offered to the resolver again.
# A hit is never re-checked: these ids are stable.
LINK_RETRY_DAYS = 30

# This key must match the SQL expression in unlinked_tracks() exactly.
# Album is deliberately not part of it: the same recording arrives under a
# different compilation name every time it plays, and the link is the same.
_KEY_SQL = "lower(trim(COALESCE({0}.title,''))) || char(31) || lower(trim(COALESCE({0}.artist,'')))"


def link_key(title, artist):
    # char(31) in the SQL above -- a separator no title or artist can contain.
    return '\x1f'.join(((title or '').strip().lower(), (artist or '').strip().lower()))


def resolve_track(service, title, artist, country='us'):
    """
    Looks one track up in one service and returns its id and links, or None when
    that catalogue has no match. Network failures raise, so the caller can tell
    "not in the catalogue" (cache it) from "the service did not answer" (back
    off and ask again later).
    """
    return services.resolve(service, title, artist, country)


def unlinked_tracks(conn, service, limit=25, retry_days=LINK_RETRY_DAYS):
    """
    Distinct tracks this service has no id for yet, most recently played first.

    A row that exists with a NULL service_id is either a genuine miss (retried
    after retry_days) or a link migrated from the old Apple-only table whose id
    could not be read out of its URL. Both want re-checking, and both are the
    same condition, so neither is special-cased.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retry_days)).isoformat()
    return conn.execute(f'''
        SELECT p.title, p.artist, MAX(p.played_at_utc) AS last_played
        FROM plays p
        LEFT JOIN track_services s
               ON s.track_key = {_KEY_SQL.format('p')} AND s.service = ?
        WHERE COALESCE(p.title, '') <> ''
          AND (s.track_key IS NULL OR (s.service_id IS NULL AND s.checked_at < ?))
        GROUP BY {_KEY_SQL.format('p')}
        ORDER BY last_played DESC
        LIMIT ?
    ''', (service, cutoff, limit)).fetchall()


def save_link(conn, service, title, artist, found):
    """Records a lookup. `found` is resolve_track()'s result, or None for a miss."""
    found = found or {}
    conn.execute('''
        INSERT INTO track_services
            (track_key, service, service_id, url, uri, title, artist,
             matched_title, matched_artist, matched_album, score, extra, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    ''', (link_key(title, artist), service, found.get('id'), found.get('url'), found.get('uri'),
          title, artist, found.get('title'), found.get('artist'), found.get('album'),
          found.get('score'), json.dumps(found['extra']) if found.get('extra') else None,
          datetime.now(timezone.utc).isoformat()))
    conn.commit()


def links_for(conn, tracks):
    """
    Maps (title, artist) pairs onto every service id resolved for them:

        {track_key: {'apple': {'id', 'url', 'uri', 'score'}, 'spotify': {...}}}

    Only rows that actually have an id are returned, so a caller can treat
    presence as "this is playlist-ready".
    """
    keys = list({link_key(title, artist) for title, artist in tracks})
    links = {}
    # SQLite limits host parameters per statement. A page is far below that,
    # but chunking keeps this safe if it is ever handed a whole export.
    for start in range(0, len(keys), 400):
        chunk = keys[start:start + 400]
        rows = conn.execute(
            "SELECT track_key, service, service_id, url, uri, score FROM track_services "
            f"WHERE service_id IS NOT NULL AND track_key IN ({','.join('?' * len(chunk))})",
            chunk)
        for key, service, service_id, url, uri, score in rows:
            links.setdefault(key, {})[service] = {
                "id": service_id, "url": url, "uri": uri, "score": score,
            }
    return links


def link_counts(conn):
    """Per-service progress of the background resolver, for /api/status."""
    counts = {}
    for service in services.ORDER:
        resolved, not_found = conn.execute(
            "SELECT COUNT(service_id), COUNT(*) - COUNT(service_id) "
            "FROM track_services WHERE service = ?", (service,)).fetchone()
        pending = conn.execute(f'''
            SELECT COUNT(*) FROM (
                SELECT 1 FROM plays p
                LEFT JOIN track_services s
                       ON s.track_key = {_KEY_SQL.format('p')} AND s.service = ?
                WHERE COALESCE(p.title, '') <> '' AND s.track_key IS NULL
                GROUP BY {_KEY_SQL.format('p')}
            )
        ''', (service,)).fetchone()[0]
        counts[service] = {"resolved": resolved, "notFound": not_found, "pending": pending}
    return counts


def resolved_today(conn, service):
    """
    Lookups charged to this service since midnight UTC.

    YouTube's free quota is a daily unit budget rather than a rate limit, and a
    search costs 100 of the 10,000 -- so the resolver has to count what it has
    spent, not just how fast it is going. Counting from the table rather than in
    memory means a container restart does not hand it a fresh budget.
    """
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0,
                                                  microsecond=0).isoformat()
    return conn.execute(
        "SELECT COUNT(*) FROM track_services WHERE service = ? AND checked_at >= ?",
        (service, midnight)).fetchone()[0]


# ==========================================
# Queries (shared by the CLI export and the web server)
# ==========================================
def _like(term):
    """Escapes a user search term for use with LIKE ... ESCAPE '\\'."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def build_filter(q=None, show=None, after=None):
    """Returns (where_clause, params) for the optional search/show/since filters."""
    clauses, params = [], []

    if q:
        clauses.append("(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\' OR album LIKE ? ESCAPE '\\')")
        params.extend([_like(q)] * 3)
    if show:
        clauses.append("show_name = ?")
        params.append(show)
    if after:
        clauses.append("played_at_utc >= ?")
        params.append(after)

    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


# How many times a track appears in the whole archive, for a row of `plays p`.
# Deliberately blind to the q/show filters: it describes the track, not the
# current view, so searching or picking a show never changes the numbers.
_PLAY_COUNT_SQL = '''(SELECT COUNT(*) FROM plays c
                      WHERE c.title IS p.title AND c.artist IS p.artist
                        AND c.album IS p.album)'''


def history_rows(conn, q=None, show=None, after=None, limit=None, offset=0, order='recent'):
    """
    The logged plays, in one of the two orders the page offers.

    'recent' is one row per play, most recently played first. 'plays' collapses
    the list to one row per track, heaviest rotation first, each row carrying
    that track's most recent play -- same columns either way, so the caller
    never has to know which it asked for.

    The last column is the archive-wide play count (_PLAY_COUNT_SQL). 'plays'
    sorts on exactly the number the row displays, which is the point of leaving
    it unfiltered: changing the order only ever moves rows around, it never
    renumbers them. Grouping is by title/artist/album only -- unlike
    summary_rows(), which also splits on show_name -- so one song aired on two
    shows counts as two there and as one track here.
    """
    where, params = build_filter(q, show, after)

    if order == 'plays':
        # The bare columns (id, show_name, cover, ...) come from the row holding
        # the MAX(): SQLite fills them in from the max/min row when a query has
        # exactly one such aggregate. So each track shows its own latest play,
        # and picking that row needs neither a self-join nor a second pass.
        sql = f'''
            SELECT p.id, p.title, p.artist, p.album, p.show_name, p.played_at_et,
                   MAX(p.played_at_utc) AS last_utc, p.cover, p.duration,
                   {_PLAY_COUNT_SQL} AS play_count
            FROM plays p{where}
            GROUP BY p.title, p.artist, p.album
            ORDER BY play_count DESC, last_utc DESC, p.id DESC
        '''
    else:
        sql = f'''
            SELECT p.id, p.title, p.artist, p.album, p.show_name, p.played_at_et,
                   p.played_at_utc, p.cover, p.duration, {_PLAY_COUNT_SQL}
            FROM plays p{where}
            ORDER BY p.played_at_utc DESC, p.id DESC
        '''

    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = params + [limit, offset]

    return conn.execute(sql, params).fetchall()


def summary_rows(conn, q=None, show=None, limit=None, offset=0):
    """Play counts per track/show -- the first five columns are the CSV export."""
    where, params = build_filter(q, show)
    sql = f'''
        SELECT title, artist, album, show_name, COUNT(*) AS play_count,
               MAX(played_at_utc) AS last_played_utc, MAX(cover) AS cover
        FROM plays{where}
        GROUP BY title, artist, album, show_name
        ORDER BY play_count DESC, show_name, artist, title
    '''
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = params + [limit, offset]

    return conn.execute(sql, params).fetchall()


# A row means a different thing in each list, so a total is only right if it is
# counted the way that list groups. None is the plain history: one row per play.
ROW_GROUPS = {
    'play': None,                                   # history_rows(order='recent')
    'track': "title, artist, album",                # history_rows(order='plays')
    'summary': "title, artist, album, show_name",   # summary_rows()
}


def count_rows(conn, rows_of='play', q=None, show=None, after=None):
    """Total rows the matching query would return; `rows_of` is a ROW_GROUPS key."""
    where, params = build_filter(q, show, after)
    group = ROW_GROUPS[rows_of]
    if group:
        sql = f"SELECT COUNT(*) FROM (SELECT 1 FROM plays{where} GROUP BY {group})"
    else:
        sql = f"SELECT COUNT(*) FROM plays{where}"

    return conn.execute(sql, params).fetchone()[0]


def service_cells(links, title, artist):
    """The id/url/uri triple per service, in SERVICE_COLUMNS order."""
    found = links.get(link_key(title, artist)) or {}
    cells = []
    for name in services.ORDER:
        entry = found.get(name) or {}
        cells += [entry.get('id') or '', entry.get('url') or '', entry.get('uri') or '']
    return cells


def history_csv_row(row, links=None):
    """Maps a history_rows() record onto HISTORY_HEADER."""
    # _play_count is shown in the web UI but stays out of the CSV, so the
    # original columns keep matching what existing downstream scripts expect.
    # The service columns are appended after them for the same reason.
    (_id, title, artist, album, show_name, played_at_et,
     played_at_utc, _cover, duration, _play_count) = row
    return ((played_at_et, played_at_utc, title, artist, album, show_name, duration) +
            tuple(service_cells(links or {}, title, artist)))


def summary_csv_row(row, links=None):
    """Maps a summary_rows() record onto SUMMARY_HEADER."""
    title, artist = row[0], row[1]
    return tuple(row[:5]) + tuple(service_cells(links or {}, title, artist))


# ==========================================
# Playlists
# ==========================================
def playlist_tracks(conn, q=None, show=None, after=None, limit=None, order='plays'):
    """
    Distinct tracks with their play history -- the shape a playlist is built
    from, as opposed to summary_rows(), which is the shape a chart is.

    Two differences from summary_rows() matter here. Grouping is on the same
    title+artist key the resolved ids are stored under, so a song that arrives
    under four different compilation names is one playlist entry rather than
    four; and the album is not part of the key at all, for the same reason.

    `order` is 'plays' (heaviest rotation first, the obvious playlist) or
    'recent' (most recently aired first, the "what has been on lately" one).
    """
    where, params = build_filter(q, show, after)
    sort = "last_played DESC" if order == 'recent' else "play_count DESC, last_played DESC"

    return conn.execute(f'''
        SELECT {_KEY_SQL.format('p')} AS track_key,
               MIN(p.title), MIN(p.artist),
               -- Any album from the group. They differ (the same recording
               -- arrives under a new compilation title every time it plays) and
               -- none is more correct than another; it is display only, and
               -- nothing is matched on it.
               MAX(p.album),
               GROUP_CONCAT(DISTINCT p.show_name),
               COUNT(*) AS play_count,
               MIN(p.played_at_et), MAX(p.played_at_et),
               MAX(p.played_at_utc) AS last_played
        FROM plays p{where}
        GROUP BY {_KEY_SQL.format('p')}
        HAVING COALESCE(MIN(p.title), '') <> ''
        ORDER BY {sort}
        {"LIMIT ?" if limit is not None else ""}
    ''', params + ([limit] if limit is not None else [])).fetchall()


def playlist_csv_row(row, links=None):
    """Maps a playlist_tracks() record onto PLAYLIST_HEADER."""
    _key, title, artist, album, shows, play_count, first_et, last_et, _last_utc = row
    found = (links or {}).get(link_key(title, artist)) or {}
    scores = [(found.get(name) or {}).get('score') or '' for name in services.ORDER]
    return ((title, artist, album, shows, play_count, first_et, last_et) +
            tuple(service_cells(links or {}, title, artist)) + tuple(scores))


def playlist_entries(rows, links, service=None, min_score=None):
    """
    Picks one playable link per track and drops the tracks that have none.

    With no `service` the first one in registry order that resolved wins, which
    makes a mixed export -- fine for M3U, wrong for an API call, so the playlist
    endpoints always name a service.

    `min_score` is the guard that separates a link from a playlist entry. A weak
    match on a search button costs a listener one glance; the same match in a
    playlist is a song they did not ask for, sitting in their library.
    """
    picked = []
    for row in rows:
        title, artist = row[1], row[2]
        found = links.get(link_key(title, artist)) or {}

        for name in ([service] if service else services.ORDER):
            entry = found.get(name)
            if not entry or not entry.get('id'):
                continue
            if min_score is not None and (entry.get('score') or 0) < min_score:
                continue
            picked.append({
                'service': name, 'id': entry['id'], 'url': entry.get('url'),
                'uri': entry.get('uri'), 'title': title, 'artist': artist,
                'playCount': row[5], 'score': entry.get('score'),
            })
            break
    return picked


def playlist_m3u(entries, name="WSWO-LP 97.3"):
    """
    An extended M3U, which is the one playlist format everything reads -- VLC,
    foobar, Plex, and every "import a playlist" converter.

    Durations are -1 because what is stored is the station's play duration, not
    the track's, and a wrong number here makes players show a wrong scrubber.
    """
    lines = ['#EXTM3U', f'#PLAYLIST:{name}']
    for entry in entries:
        label = ' - '.join(part for part in (entry.get('artist'), entry.get('title')) if part)
        lines.append(f"#EXTINF:-1,{label}")
        lines.append(entry.get('url') or entry.get('uri') or '')
    return '\n'.join(lines) + '\n'


def csv_text(header, rows):
    """A CSV file's text, header first."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()
