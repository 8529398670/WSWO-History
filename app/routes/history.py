"""The play history: the list the History screen shows, the play counts, the
archive's totals and what the background jobs are doing, the exports, and
playlists built from the archive. Anyone signed in may read all of it and
build a playlist; a viewer's playlist request is refused like any other write.

Each instance has its own archive and streaming keys (app/history/runner.py):
every route here reads the one its request is bound to, and control, which
has none, never reaches them (security.control_allowed).

Ported from _old/server.py. The queries are app/history/archive.py's, and the
work on a schedule is app/history/runner.py's.
"""
from __future__ import annotations

import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from typing import Annotated, Any, ClassVar, Literal

from msgspec import Meta
from starlette.requests import Request
from starlette.responses import Response

from app.apidocs import QUERY, SESSION_ONLY, Reply, route
from app.apidocs import Request as RequestType
from app.core import encryption, instances, sse
from app.core.logs import KIND_ADMIN
from app.core.security import decrypt_cookie, manager_from, open_scope, scope_of
from app.history import archive, services
from app.history.runner import History, NoHistory
from app.models import history_user_data  # noqa: F401  (registers what a copy leaves out)
from app.models import streaming
from app.models.sessions import load_session
from app.routes.helpers import Refused, error, get_config, get_store, run
from app.routes.logs import audit

PAGE_DEFAULT = 60
PAGE_MAX = 500
PLAYLIST_MAX = 1000
STATION = "WSWO-LP 97.3"

EXPORT_NOTE = "A file: GET it over HTTP with the same Authorization: Bearer header. The same rows come back as JSON from history_plays, history_summary and history_playlist."


def get_history(request: Request) -> History:
    """The archive of the instance this request is bound to."""
    try:
        return request.app.state.histories.for_store(get_store(request))
    except NoHistory:
        raise Refused(404, "not found") from None


def _today() -> str:
    return archive.to_eastern(datetime.now(timezone.utc)).strftime("%Y-%m-%d")


# -- request fields -----------------------------------------------------------

Search = Annotated[str, QUERY, Meta(max_length=200, description="Words to find in the title, artist or album.", extra={"error": "q is too long"})]
Show = Annotated[str, QUERY, Meta(max_length=200, description="Only plays from this show, by its name as status lists it.", extra={"error": "show is too long"})]
After = Annotated[str, QUERY, Meta(max_length=40, description="Only plays at or after this UTC time (ISO 8601).", extra={"error": "after is too long"})]
Limit = Annotated[int, QUERY, Meta(ge=1, le=PAGE_MAX, description="Rows to return. Default 60.", extra={"error": f"limit must be 1-{PAGE_MAX}"})]
Offset = Annotated[int, QUERY, Meta(ge=0, description="Rows to skip: the next value of the previous page.", extra={"error": "offset must be 0 or more"})]
ServiceName = Literal["apple", "spotify", "youtube"]


def _clean(value: str) -> str | None:
    value = (value or "").strip()
    return value or None


# -- shared reply pieces ---------------------------------------------------------


class ServiceLink(Reply):
    """A track's match on one streaming service."""

    api_name: ClassVar[str] = "ServiceLink"
    id: str
    url: str | None = None
    uri: str | None = None
    score: float | None = None


Links = Annotated[dict[str, ServiceLink], Meta(description="The track's match on each service that has one, by service: apple, spotify, youtube.")]


def _links(found: dict[str, dict[str, Any]] | None) -> dict[str, ServiceLink]:
    return {name: ServiceLink(id=str(entry["id"]), url=entry.get("url"), uri=entry.get("uri"), score=entry.get("score"))
            for name, entry in (found or {}).items() if entry.get("id")}


# -- plays ----------------------------------------------------------------------


class PlaysQuery(RequestType):
    q: Search = ""
    show: Show = ""
    after: After = ""
    order: Annotated[Literal["recent", "plays"], QUERY, Meta(description="recent: one row per play, newest first. plays: one row per track, most played first.", extra={"error": "order must be recent or plays"})] = "recent"
    limit: Limit = PAGE_DEFAULT
    offset: Offset = 0


class Play(Reply):
    """One play, or under order=plays one track with its latest play."""

    api_name: ClassVar[str] = "Play"
    id: int
    title: str | None
    artist: str | None
    album: str | None
    show: str | None
    playedAtEt: str | None
    playedAtUtc: str | None
    cover: str | None
    duration: int | None
    playCount: Annotated[int, Meta(description="Times the track was played in the whole archive.")]
    services: Links


class PlaysReply(Reply):
    items: list[Play]
    total: int
    offset: int
    hasMore: bool


def _plays(history: History, body: PlaysQuery) -> PlaysReply:
    q, show, after = _clean(body.q), _clean(body.show), _clean(body.after)
    conn = history.connect()
    try:
        rows = archive.history_rows(conn, q=q, show=show, after=after, limit=body.limit, offset=body.offset, order=body.order)
        total = archive.count_rows(conn, "track" if body.order == "plays" else "play", q=q, show=show, after=after)
        links = archive.links_for(conn, [(row[1], row[2]) for row in rows])
    finally:
        conn.close()
    items = [Play(
        id=row[0], title=row[1], artist=row[2], album=row[3], show=row[4], playedAtEt=row[5], playedAtUtc=row[6],
        cover=row[7], duration=row[8], playCount=row[9], services=_links(links.get(archive.link_key(row[1], row[2]))),
    ) for row in rows]
    return PlaysReply(items=items, total=total, offset=body.offset, hasMore=body.offset + len(items) < total)


@route(
    "GET /api/history/plays", summary="List plays",
    tag="History",
    description="The logged plays, newest first, or one row per track by play count. Searchable and filterable by show.",
    mcp_note="hasMore says whether another page follows: ask again with offset + the rows you got.",
    mcp="history_plays", read_only=True,
)
def list_plays(request: Request, body: PlaysQuery) -> PlaysReply:
    return _plays(get_history(request), body)


# -- play counts ------------------------------------------------------------------


class SummaryQuery(RequestType):
    q: Search = ""
    show: Show = ""
    limit: Limit = PAGE_DEFAULT
    offset: Offset = 0


class TrackCount(Reply):
    """How often a track was played on one show."""

    api_name: ClassVar[str] = "TrackCount"
    title: str | None
    artist: str | None
    album: str | None
    show: str | None
    playCount: int
    lastPlayedUtc: str | None
    cover: str | None
    rank: int
    services: Links


class SummaryReply(Reply):
    items: list[TrackCount]
    total: int
    offset: int
    hasMore: bool


@route(
    "GET /api/history/summary", summary="Play counts",
    tag="History",
    description="Plays per track and show, most played first: the play-counts export as rows.",
    mcp="history_summary", read_only=True,
)
def play_counts(request: Request, body: SummaryQuery) -> SummaryReply:
    q, show = _clean(body.q), _clean(body.show)
    conn = get_history(request).connect()
    try:
        rows = archive.summary_rows(conn, q=q, show=show, limit=body.limit, offset=body.offset)
        total = archive.count_rows(conn, "summary", q=q, show=show)
        links = archive.links_for(conn, [(row[0], row[1]) for row in rows])
    finally:
        conn.close()
    items = [TrackCount(
        title=row[0], artist=row[1], album=row[2], show=row[3], playCount=row[4], lastPlayedUtc=row[5], cover=row[6],
        rank=body.offset + index + 1, services=_links(links.get(archive.link_key(row[0], row[1]))),
    ) for index, row in enumerate(rows)]
    return SummaryReply(items=items, total=total, offset=body.offset, hasMore=body.offset + len(items) < total)


# -- status -----------------------------------------------------------------------


class ShowCount(Reply):
    name: str
    playCount: int


class StatusReply(Reply):
    totalPlays: int
    uniqueTracks: int
    uniqueArtists: int
    firstPlayedUtc: str | None
    lastPlayedUtc: str | None
    shows: list[ShowCount]
    services: Annotated[dict[str, Any], Meta(description="Per service: what it can do now (canResolve, canCreate, which fields are missing) and how far matching has got. Never a credential's value.")]
    links: Annotated[dict[str, Any], Meta(description="The link-matching job's last run.")]
    refresh: Annotated[dict[str, Any], Meta(description="The feed job's last read.")]
    listenUrl: str
    playlistLimit: int
    serverTimeUtc: str


@route(
    "GET /api/history/status", summary="Archive status",
    tag="History",
    description="The archive's totals, its shows, what each streaming service can do, and how the background "
    "feed and matching jobs last went.",
    mcp="history_status", read_only=True,
)
def status(request: Request) -> StatusReply:
    history = get_history(request)
    conn = history.connect()
    try:
        total, unique_tracks, unique_artists = conn.execute('''
            SELECT COUNT(*),
                   COUNT(DISTINCT COALESCE(title, '') || char(31) || COALESCE(artist, '')),
                   COUNT(DISTINCT artist)
            FROM plays
        ''').fetchone()
        first_played, last_played = conn.execute("SELECT MIN(played_at_utc), MAX(played_at_utc) FROM plays").fetchone()
        shows = [ShowCount(name=name, playCount=count) for name, count in conn.execute('''
            SELECT show_name, COUNT(*) AS play_count FROM plays
            WHERE show_name IS NOT NULL AND show_name <> ''
            GROUP BY show_name ORDER BY play_count DESC, show_name
        ''').fetchall()]
        progress = archive.link_counts(conn)
    finally:
        conn.close()

    history.apply_settings()
    with streaming.credentials(get_store(request)):
        catalogue = services.describe()
    resolver = history.links_status()
    for name, state in catalogue.items():
        state.update(progress.get(name) or {})
        state.update((resolver.get("services") or {}).get(name) or {})
    cfg = get_config(request).history
    return StatusReply(
        totalPlays=total, uniqueTracks=unique_tracks, uniqueArtists=unique_artists,
        firstPlayedUtc=first_played, lastPlayedUtc=last_played, shows=shows, services=catalogue,
        links={**(progress.get("apple") or {}), **resolver, "off": not cfg.resolve_links},
        refresh={**history.feed_status(), "interval": cfg.refresh_seconds},
        listenUrl=cfg.listen_url, playlistLimit=cfg.playlist_limit,
        serverTimeUtc=datetime.now(timezone.utc).isoformat(),
    )


# -- playlists --------------------------------------------------------------------

PlaylistLimit = Annotated[int, Meta(ge=1, le=PLAYLIST_MAX, description="Tracks in the playlist. Default history.playlist_limit.", extra={"error": f"limit must be 1-{PLAYLIST_MAX}"})]
MinScore = Annotated[float, Meta(ge=0, le=1, description="The weakest match to include, 0 to 1. Default 0.72.", extra={"error": "minScore must be 0-1"})]
PlaylistOrder = Annotated[Literal["plays", "recent"], Meta(description="plays: most played first. recent: most recently aired first.", extra={"error": "order must be plays or recent"})]


class PlaylistQuery(RequestType):
    q: Search = ""
    show: Show = ""
    after: After = ""
    order: Annotated[PlaylistOrder, QUERY] = "plays"
    limit: Annotated[PlaylistLimit, QUERY] | None = None
    minScore: Annotated[MinScore, QUERY] | None = None
    service: Annotated[ServiceName | Literal[""], QUERY, Meta(description="Only tracks matched on this service. Empty: the first service each track matched on.", extra={"error": "service must be apple, spotify or youtube"})] = ""


class PlaylistEntry(Reply):
    api_name: ClassVar[str] = "PlaylistEntry"
    service: str
    id: str
    url: str | None
    uri: str | None
    title: str | None
    artist: str | None
    playCount: int
    score: float | None


class PlaylistReply(Reply):
    tracks: Annotated[int, Meta(description="Tracks the filters pick.")]
    playable: Annotated[int, Meta(description="Of those, how many have a good enough match.")]
    unresolved: int
    items: list[PlaylistEntry]
    services: dict[str, Any]
    youtubeInstantUrl: Annotated[str | None, Meta(description="A YouTube page that plays up to 50 of the matched videos, with no account.")]


def _playlist(request: Request, q: str, show: str, after: str, order: str, limit: int | None, min_score: float | None, service: str | None,
              default_limit: int | None = -1) -> tuple[list[Any], list[dict[str, Any]], dict[str, Any]]:
    """The tracks the filters pick, the entries a playlist would hold, and
    their links. default_limit -1 is history.playlist_limit; None is no limit
    (the CSV, which is the whole archive like the other exports)."""
    if default_limit == -1:
        default_limit = get_config(request).history.playlist_limit
    chosen = limit if limit is not None else default_limit
    conn = get_history(request).connect()
    try:
        rows = archive.playlist_tracks(conn, q=_clean(q), show=_clean(show), after=_clean(after), limit=chosen, order=order)
        links = archive.links_for(conn, [(row[1], row[2]) for row in rows])
    finally:
        conn.close()
    entries = archive.playlist_entries(rows, links, service=service or None,
                                       min_score=services.GOOD_MATCH if min_score is None else min_score)
    return rows, entries, links


@route(
    "GET /api/history/playlist", summary="Preview a playlist",
    tag="History",
    description="What a playlist built from these filters would hold, and how many tracks have no good match yet.",
    mcp="history_playlist", read_only=True,
)
def preview_playlist(request: Request, body: PlaylistQuery) -> PlaylistReply:
    rows, entries, _ = _playlist(request, body.q, body.show, body.after, body.order, body.limit, body.minScore, body.service)
    get_history(request).apply_settings()
    video_ids = [entry["id"] for entry in entries if entry["service"] == "youtube"]
    with streaming.credentials(get_store(request)):
        catalogue = services.describe()
    return PlaylistReply(
        tracks=len(rows), playable=len(entries), unresolved=len(rows) - len(entries),
        items=[PlaylistEntry(**entry) for entry in entries], services=catalogue,
        youtubeInstantUrl=services.youtube_anonymous_playlist(video_ids),
    )


class CreatePlaylist(RequestType):
    service: Annotated[ServiceName, Meta(description="Where to create it.", extra={"error": "service must be apple, spotify or youtube"})]
    name: Annotated[str, Meta(max_length=150, description="The playlist's name. Default: the station and today's date.", extra={"error": "name is too long"})] = ""
    description: Annotated[str, Meta(max_length=300, extra={"error": "description is too long"})] = ""
    public: bool = False
    q: Annotated[str, Meta(max_length=200, extra={"error": "q is too long"})] = ""
    show: Annotated[str, Meta(max_length=200, extra={"error": "show is too long"})] = ""
    after: Annotated[str, Meta(max_length=40, extra={"error": "after is too long"})] = ""
    order: PlaylistOrder = "plays"
    limit: PlaylistLimit | None = None
    minScore: MinScore | None = None


class CreatedPlaylist(Reply):
    service: str
    id: str | None
    url: str | None
    added: int
    skipped: int


@route(
    "POST /api/history/playlist/create", summary="Create a playlist",
    tag="History", errors=(409,),
    description="Creates the playlist in the account whose tokens are set on the Streaming services card. "
    "409 while that service's playlist keys are missing, or when the service refuses, with its reason.",
    mcp="history_create_playlist",
)
def create_playlist(request: Request, body: CreatePlaylist) -> CreatedPlaylist:
    get_history(request).apply_settings()
    # This instance's keys: the playlist lands in its listener's account.
    with streaming.credentials(get_store(request)):
        result = _create_playlist(request, body)
    audit(request, KIND_ADMIN, "playlist created", {"service": body.service, "added": result.get("added")})
    return CreatedPlaylist(**result)


def _create_playlist(request: Request, body: CreatePlaylist) -> dict[str, Any]:
    if not services.can_create(body.service):
        state = services.describe()[body.service]
        raise Refused(409, f"{state['label']} playlist creation is not set up yet.", missing=state["missingForCreate"])
    _, entries, _ = _playlist(request, body.q, body.show, body.after, body.order, body.limit, body.minScore, body.service)
    if not entries:
        raise Refused(400, "No tracks have a good match on that service yet.")
    name = body.name.strip() or f"{STATION} · {_today()}"
    try:
        result = services.create_playlist(body.service, name, [entry["id"] for entry in entries],
                                          description=body.description or None, public=body.public)
    except services.NotConfigured as refusal:
        raise Refused(409, str(refusal)) from None
    except services.ServiceError as refusal:
        # The token may have expired mid-call: mint a fresh one next time.
        services.forget_tokens()
        print(f"[history] {body.service} playlist creation failed: {refusal}", flush=True)
        raise Refused(409, str(refusal)) from None
    return result


# -- exports ----------------------------------------------------------------------


class ExportQuery(RequestType):
    q: Search = ""
    show: Show = ""


def _file(body: str, media_type: str, filename: str) -> Response:
    return Response(body, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@route(
    "GET /api/history/export/history.csv", summary="Export every play",
    tag="History", reply_type="text/csv", reply_description="Every play, newest first, as CSV",
    mcp_http=EXPORT_NOTE,
)
def export_history(request: Request, body: ExportQuery) -> Response:
    conn = get_history(request).connect()
    try:
        source = archive.history_rows(conn, q=_clean(body.q), show=_clean(body.show))
        links = archive.links_for(conn, [(row[1], row[2]) for row in source])
    finally:
        conn.close()
    rows = [archive.history_csv_row(row, links) for row in source]
    return _file(archive.csv_text(archive.HISTORY_HEADER, rows), "text/csv; charset=utf-8", f"wswo-lp-history-{_today()}.csv")


@route(
    "GET /api/history/export/summary.csv", summary="Export play counts",
    tag="History", reply_type="text/csv", reply_description="Plays per track and show, as CSV",
    mcp_http=EXPORT_NOTE,
)
def export_summary(request: Request, body: ExportQuery) -> Response:
    conn = get_history(request).connect()
    try:
        source = archive.summary_rows(conn, q=_clean(body.q), show=_clean(body.show))
        links = archive.links_for(conn, [(row[0], row[1]) for row in source])
    finally:
        conn.close()
    rows = [archive.summary_csv_row(row, links) for row in source]
    return _file(archive.csv_text(archive.SUMMARY_HEADER, rows), "text/csv; charset=utf-8", f"wswo-lp-play-counts-{_today()}.csv")


@route(
    "GET /api/history/export/playlist.csv", summary="Export the playlist sheet",
    tag="History", reply_type="text/csv", reply_description="One row per track with every service id, as CSV",
    mcp_http=EXPORT_NOTE,
)
def export_playlist_sheet(request: Request, body: PlaylistQuery) -> Response:
    rows, _, links = _playlist(request, body.q, body.show, body.after, body.order, body.limit, body.minScore, body.service, default_limit=None)
    sheet = [archive.playlist_csv_row(row, links) for row in rows]
    return _file(archive.csv_text(archive.PLAYLIST_HEADER, sheet), "text/csv; charset=utf-8", f"wswo-lp-playlist-{_today()}.csv")


@route(
    "GET /api/history/export/playlist.m3u8", summary="Download a playlist file",
    tag="History", reply_type="audio/x-mpegurl", reply_description="An extended M3U playlist of the matched tracks",
    mcp_http=EXPORT_NOTE,
)
def export_m3u(request: Request, body: PlaylistQuery) -> Response:
    _, entries, _ = _playlist(request, body.q, body.show, body.after, body.order, body.limit, body.minScore, body.service)
    name = f"{STATION} {(body.show or '').strip()}".strip() + f" {_today()}"
    # audio/x-mpegurl, not the HLS type: this is a plain playlist file, and
    # application/vnd.apple.mpegurl makes browsers try to stream it.
    return _file(archive.playlist_m3u(entries, name), "audio/x-mpegurl; charset=utf-8", f"wswo-lp-playlist-{_today()}.m3u8")


# -- live updates -----------------------------------------------------------------


@route(
    "GET /api/history/events", summary="New plays as they arrive",
    tag="History", access=SESSION_ONLY, reply_type="text/event-stream",
    description="Server-sent events: a plays event whenever the feed brings new plays. The History screen "
    "then fetches what is new.",
)
async def history_events(request: Request) -> Response:
    if request.method == "HEAD":
        return Response(headers=sse.HEADERS)
    cfg, store, manager = get_config(request), get_store(request), manager_from(request)
    get_history(request)  # 404 where there is no archive
    credential = decrypt_cookie(cfg, request.cookies.get(cfg.session_cookie_name, ""))
    # This instance's hub only: another instance's new plays are not news here.
    hubs: sse.Hubs = request.app.state.history_hubs
    hub = hubs.for_key(store.scope)
    client = hub.join()
    if client is None:
        return error(503, "too many live streams")

    def still_signed_in() -> bool:
        # The request's database is given back when the stream starts, so
        # each tick borrows the session's own scope again, as the Logs
        # screen's stream does (security.still_reads_logs).
        scope = scope_of(credential)
        if scope is None:
            return False
        try:
            scoped, release = open_scope(manager, scope)
        except instances.InstanceError:
            return False
        try:
            return scoped.scope == store.scope and load_session(scoped, credential) is not None
        finally:
            release()

    async def allowed() -> bool:
        return await run(still_signed_in)

    return sse.EventStream(hub, client, allowed, opening=(sse.retry(sse.RETRY_MS),))


# -- album art ----------------------------------------------------------------------

# The feed's covers live on the station's CDN. The page may only load
# same-origin images (the CSP and Cross-Origin-Embedder-Policy say so), so they
# come through here, fetched once and kept in <storage>/history/covers. Only
# this host is fetched, so the route cannot be pointed anywhere else.
COVER_HOSTS = ("cdnrf.securenetsystems.net",)
COVER_MAX_BYTES = 2 * 1024 * 1024
COVER_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}


class CoverQuery(RequestType):
    src: Annotated[str, QUERY, Meta(max_length=500, description="The cover's address, as a play's cover field gives it.", extra={"error": "src must be a cover address"})] = ""


def _cover_file(history: History, src: str) -> tuple[Path, str] | None:
    """The cached copy of a cover, fetched first if need be: its path and type."""
    folder = history.db_path.parent / "covers"
    # Not a secret: a stable file name for an address, nothing more.
    name = encryption.sha256_hex(src)
    for media_type, extension in COVER_TYPES.items():
        cached = folder / (name + extension)
        if cached.is_file():
            return cached, media_type
    request = urllib.request.Request(src, headers={"User-Agent": "WSWO-History"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            media_type = (response.headers.get_content_type() or "").lower()
            body = response.read(COVER_MAX_BYTES + 1)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if media_type not in COVER_TYPES or len(body) > COVER_MAX_BYTES or not body:
        return None
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / (name + COVER_TYPES[media_type])
    partial = target.with_suffix(target.suffix + ".part")
    partial.write_bytes(body)
    partial.replace(target)
    return target, media_type


@route(
    "GET /api/history/cover", summary="Album art",
    tag="History", reply_type="image/jpeg", reply_description="The cover image, from the station's CDN, cached",
    errors=(404,),
    mcp_http="Image bytes: MCP messages are JSON. A play's cover field is the image's own address.",
)
def cover(request: Request, body: CoverQuery) -> Response:
    parts = urlsplit(body.src)
    if parts.scheme != "https" or parts.hostname not in COVER_HOSTS:
        raise Refused(404, "not found")
    found = _cover_file(get_history(request), body.src)
    if found is None:
        raise Refused(404, "not found")
    path, media_type = found
    return Response(path.read_bytes(), media_type=media_type, headers={"Cache-Control": "private, max-age=2592000, immutable"})
