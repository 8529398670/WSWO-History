"""The Import / export screen: the whole archive as one history.db to
download, and a history.db or "Every play" CSV merged in. The merge itself is
app/history/transfer.py's.

The file to import arrives as an ordinary upload (POST /api/files and its
pieces), so it is never one request over the body limit; this route then reads
that upload, merges it, and deletes it.

The archive is the instance's own (app/history/runner.py), so the screen is
for whoever runs that instance: the owner, or its instance admin (spec
INST-29). Control has no archive and answers 404.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from msgspec import Meta
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import FileResponse, Response

from app.apidocs import INSTANCE_ADMIN, Reply, route
from app.apidocs import Request as RequestType
from app.core.logs import KIND_ADMIN
from app.core.security import actor_from
from app.history import transfer
from app.models import files as file_models
from app.routes.helpers import Refused, get_store, run
from app.routes.history import _today, get_history
from app.routes.logs import audit


def _work_dir(request: Request) -> Path:
    # Beside the archive, so a copy is a rename on the same disk and the
    # scratch file is as private as the archive itself.
    path = get_history(request).db_path.parent / "transfer"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _remove(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


@route(
    "GET /api/owner/history/export/history.db", summary="Download the whole archive",
    tag="Owner", role=INSTANCE_ADMIN, reply_type="application/vnd.sqlite3",
    reply_description="history.db: every play and every streaming-service match, as one SQLite file",
    description="A consistent copy of the archive, safe while the feed is being read. Import it on another "
    "server with POST /api/owner/history/import.",
)
async def export_archive(request: Request) -> Response:
    scratch = Path(tempfile.mkdtemp(dir=_work_dir(request)))
    dest = scratch / "history.db"
    try:
        await run(transfer.export_db, get_history(request).db_path, dest)
    except Exception:
        _remove(scratch)
        raise
    audit(request, KIND_ADMIN, "history exported", {"size": dest.stat().st_size})
    return FileResponse(
        dest, media_type="application/vnd.sqlite3", filename=f"wswo-lp-history-{_today()}.db",
        headers={"Cache-Control": "private, no-store"}, background=BackgroundTask(_remove, scratch),
    )


class ImportBody(RequestType):
    fileId: Annotated[str, Meta(min_length=1, max_length=100, description="The uploaded file to import, from POST /api/files once finished.", extra={"error": "fileId is required"})]


class ImportReply(Reply):
    kind: Annotated[Literal["sqlite", "csv"], Meta(description="What the file was: a history.db, or an \"Every play\" CSV.")]
    plays: Annotated[int, Meta(description="Plays in the file.")]
    added: Annotated[int, Meta(description="Plays this archive did not have, now added.")]
    skipped: Annotated[int, Meta(description="Plays already here, or rows that were not a play; left as they are.")]
    links: Annotated[int, Meta(description="Streaming-service matches filled in for tracks that had none.")]
    total: Annotated[int, Meta(description="Plays in the archive now.")]


def _import(request: Request, file_id: str) -> dict[str, int | str]:
    """In a worker thread: decrypt the upload to a scratch file, merge it, and
    remove both the scratch file and the upload."""
    store = get_store(request)
    me = actor_from(request).user.id
    file = file_models.get_file(store, file_id)
    if file is None or file.deleted or file.user_id != me or file.state != file_models.READY:
        raise Refused(404, "no such file: upload it first")
    history = get_history(request)
    scratch = Path(tempfile.mkdtemp(dir=_work_dir(request)))
    try:
        source = scratch / "upload"
        try:
            reader = file_models.FileReader(store, file)
        except file_models.FileMissingError:
            raise Refused(404, "the uploaded file is missing on disk") from None
        with source.open("wb") as out:
            for piece in reader:
                out.write(piece)
        try:
            result = transfer.import_file(history.db_path, source, scratch)
        except transfer.ImportBusyError:
            raise Refused(409, "an import is already running") from None
        except transfer.ImportError_ as refusal:
            raise Refused(400, str(refusal)) from None
    finally:
        _remove(scratch)
    file_models.delete_file(store, file.id, me)
    conn = history.connect()
    try:
        result["total"] = conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0]
    finally:
        conn.close()
    # Open History screens refresh, and the matcher picks up new tracks.
    history.new_plays(int(result["added"]))
    return result


@route(
    "POST /api/owner/history/import", summary="Merge a history file into the archive",
    tag="Owner", role=INSTANCE_ADMIN, errors=(409,),
    description="Merges an uploaded history.db (this app's or the original app's) or an \"Every play\" CSV "
    "into the archive. Plays already here are kept as they are and never duplicated; a streaming-service "
    "match fills only a track that has none. The upload is deleted afterwards. Upload the file first with "
    "POST /api/files, its pieces, and .../finish.",
)
async def import_archive(request: Request, body: ImportBody) -> ImportReply:
    result = await run(_import, request, body.fileId)
    audit(request, KIND_ADMIN, "history imported", {k: result[k] for k in ("kind", "plays", "added", "links")})
    return ImportReply(**result)  # type: ignore[arg-type]
