"""The Streaming services card: the keys and tokens the history uses to match
tracks to Apple Music, Spotify and YouTube and to create playlists. They
replace the WSWO_* environment variables of _old/.env. A value goes in and
never comes back out: the reply says only which fields are set.

Each instance has its own keys, in its own database, so the card belongs to
whoever runs that instance: the owner, or its instance admin (spec INST-29).
Control holds no instance's keys and answers 404.
"""
from __future__ import annotations

from typing import Annotated, Any

from msgspec import Meta
from starlette.requests import Request

from app.apidocs import INSTANCE_ADMIN, Reply, route
from app.apidocs import Request as RequestType
from app.core import instances
from app.core.db import Store
from app.core.logs import KIND_ADMIN
from app.core.security import scope_from
from app.history import services
from app.models import streaming
from app.history.runner import apply_settings
from app.routes.helpers import Refused, get_config, get_store
from app.routes.logs import audit


class StreamingReply(Reply):
    services: Annotated[dict[str, Any], Meta(description="Per service: its label, which fields are set (true/false, never the value), and what it can do now.")]


def _store(request: Request) -> Store:
    if scope_from(request) == instances.CONTROL_SCOPE:
        raise Refused(404, "not found")
    return get_store(request)


def _reply(request: Request) -> StreamingReply:
    apply_settings(get_config(request).history)
    with streaming.credentials(_store(request)):
        return StreamingReply(services=services.describe())


@route("GET /api/owner/streaming", summary="Streaming service keys", tag="Owner", role=INSTANCE_ADMIN)
def get_streaming(request: Request) -> StreamingReply:
    return _reply(request)


Value = Annotated[str, Meta(max_length=streaming.VALUE_MAX, extra={"error": "a value is too long"})] | None


class SetStreaming(RequestType):
    service: Annotated[str, Meta(description="apple, spotify or youtube.", extra={"error": "service must be apple, spotify or youtube"})]
    fields: Annotated[dict[str, Value], Meta(description="Field to new value. An empty string or null clears it; a field left out is kept.", extra={"error": "fields must be an object of text"})]


@route(
    "POST /api/owner/streaming", summary="Set streaming service keys", tag="Owner", role=INSTANCE_ADMIN,
    description="Sets or clears some of one service's keys and tokens. Values are stored encrypted and never returned.",
)
def set_streaming(request: Request, body: SetStreaming) -> StreamingReply:
    if body.service not in services.CREDENTIALS:
        raise Refused(400, "service must be apple, spotify or youtube")
    try:
        changed = streaming.update(_store(request), body.service, dict(body.fields))
    except ValueError as refusal:
        raise Refused(400, str(refusal)) from None
    if changed:
        audit(request, KIND_ADMIN, "streaming keys changed", {"service": body.service, "fields": changed})
    return _reply(request)
