"""Settings changed in the UI (Settings modal). Stored in the kv table; env vars give the defaults."""

from __future__ import annotations

from typing import Any

from . import db
from .config import settings


def defaults() -> dict[str, Any]:
    return {
        "undo_adds_negative": settings.undo_adds_negative,
        "all_pets_album": settings.all_pets_album,
        "all_pets_album_name": settings.all_pets_album_name,
        "album_cover": settings.album_cover,
    }


def get_all() -> dict[str, Any]:
    stored = db.kv_get("prefs", {}) or {}
    return {**defaults(), **{k: v for k, v in stored.items() if k in defaults()}}


def get(key: str) -> Any:
    return get_all()[key]


def update(changes: dict[str, Any]) -> dict[str, Any]:
    stored = db.kv_get("prefs", {}) or {}
    for k, v in changes.items():
        if k in defaults() and v is not None:
            stored[k] = v
    db.kv_set("prefs", stored)
    return get_all()
