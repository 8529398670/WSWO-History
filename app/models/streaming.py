"""The streaming services' keys and tokens: one record per service, holding
the fields app/history/services.py names in CREDENTIALS. Stored through the
store like every other record, so they are encrypted at rest under the
instance's own keys, and never handed back out: the API says only which
fields are set. Each instance has its own.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any

from app.core.db import BUCKET_STREAMING, Store
from app.history import services
from app.models import to_iso, utc_now

VALUE_MAX = 4096


def load_all(store: Store) -> dict[str, dict[str, str]]:
    """Every service's stored fields, by service."""
    found: dict[str, dict[str, str]] = {}
    for key, record in store.all(BUCKET_STREAMING):
        fields = record.get("fields") if isinstance(record, dict) else None
        if isinstance(fields, dict):
            found[str(key)] = {name: value for name, value in fields.items() if isinstance(value, str)}
    return found


def credentials(store: Store) -> AbstractContextManager[None]:
    """A block in which app/history/services.py uses this instance's keys,
    and its cached tokens."""
    return services.using(store.scope, lambda: load_all(store))


def update(store: Store, service: str, changes: dict[str, Any]) -> list[str]:
    """Set or clear some of one service's fields: a string sets a field, an
    empty string or None clears it, and a field left out is kept. Returns the
    names of the fields that changed."""
    allowed = services.CREDENTIALS[service]
    current = dict(load_all(store).get(service) or {})
    changed: list[str] = []
    for name, value in changes.items():
        if name not in allowed:
            raise ValueError(f"unknown field {name!r} for {service}")
        value = (value or "").strip() if isinstance(value, str) or value is None else None
        if value is None:
            raise ValueError(f"{name} must be text")
        if len(value) > VALUE_MAX:
            raise ValueError(f"{name} is too long")
        if value:
            if current.get(name) != value:
                current[name] = value
                changed.append(name)
        elif name in current:
            del current[name]
            changed.append(name)
    if changed:
        store.put(BUCKET_STREAMING, service, {"service": service, "fields": current, "updated_at": to_iso(utc_now())})
        # A changed credential must not be answered by a token minted from the old one.
        services.forget_tokens(store.scope)
    return changed
