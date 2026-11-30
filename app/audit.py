"""Audit log: every change Pet Tagger makes is an action inside a batch.

A batch is one scan, one poller run or one manual bulk action, so "undo this
scan" is a single click. Actions are reverted by undo.py.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import threading
import time
from collections import Counter
from typing import Any

from . import db
from .config import settings

log = logging.getLogger("pet_tagger.audit")

SOURCES = ("scan", "poller", "manual", "review", "import", "album_sync")
ACTION_TYPES = ("face_created", "person_assigned", "tag_added", "album_added",
                "person_created", "ref_added", "negative_added")
# Informational only: never reverted by undo (deleting a person would break its pet).
NOT_UNDOABLE = ("person_created",)
# Undo order: album -> tag -> face -> local training data. Redo runs the reverse.
UNDO_ORDER = {"album_added": 0, "tag_added": 1, "face_created": 2, "person_assigned": 2,
              "ref_added": 3, "negative_added": 3}

_local = threading.local()


def current_batch() -> "Batch | None":
    return getattr(_local, "batch", None)


class Batch:
    """Context manager: `with Batch("scan", "Scan from 01/01/2024") as b: b.record(...)`.

    Empty batches are deleted on exit so idle poller runs don't clutter the history."""

    def __init__(self, source: str, label: str = "", keep_empty: bool = False):
        assert source in SOURCES, source
        self.source, self.label, self.keep_empty = source, label, keep_empty
        self.id: int | None = None
        self.count = 0
        self._prev: Batch | None = None

    def __enter__(self) -> "Batch":
        with db.connect() as c:
            cur = c.execute("INSERT INTO batches(source, label, started_at) VALUES (?, ?, ?)",
                            (self.source, self.label, time.time()))
            self.id = int(cur.lastrowid)
        self._prev = current_batch()
        _local.batch = self
        return self

    def __exit__(self, *exc) -> None:
        _local.batch = self._prev
        self.finish()

    def finish(self) -> None:
        with db.connect() as c:
            n = c.execute("SELECT COUNT(*) FROM actions WHERE batch_id = ?", (self.id,)).fetchone()[0]
            if n == 0 and not self.keep_empty:
                c.execute("DELETE FROM batches WHERE id = ?", (self.id,))
                return
            c.execute("UPDATE batches SET finished_at = ?, summary = ? WHERE id = ?",
                      (time.time(), json.dumps(summarise(c, self.id)), self.id))

    def record(self, action_type: str, *, pet_id: int | None = None, asset_id: str | None = None,
               obj: str | None = None, confidence: float | None = None, **details: Any) -> int:
        return record(action_type, batch_id=self.id, source=self.source, pet_id=pet_id, asset_id=asset_id,
                      obj=obj, confidence=confidence, **details)


def record(action_type: str, *, batch_id: int | None, source: str, pet_id: int | None = None,
           asset_id: str | None = None, obj: str | None = None, confidence: float | None = None,
           **details: Any) -> int:
    assert action_type in ACTION_TYPES, action_type
    with db.connect() as c:
        cur = c.execute(
            """INSERT INTO actions(created_at, batch_id, source, action_type, pet_id, asset_id,
                                   immich_object_id, confidence, details)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), batch_id, source, action_type, pet_id, asset_id, obj, confidence,
             json.dumps(details, default=str)))
        return int(cur.lastrowid)


def record_in_current(action_type: str, **kw: Any) -> int | None:
    """Record into the batch active on this thread (no-op outside one)."""
    b = current_batch()
    return b.record(action_type, **kw) if b else None


def summarise(c, batch_id: int) -> dict:
    rows = c.execute("SELECT action_type, pet_id, asset_id, undone_at, details FROM actions WHERE batch_id = ?",
                     (batch_id,)).fetchall()
    live = [r for r in rows if r["undone_at"] is None]
    types = Counter(r["action_type"] for r in live)
    tagged_assets = {(r["asset_id"], r["pet_id"]) for r in live if r["action_type"] in ("face_created", "person_assigned")}
    tag_only = {(r["asset_id"], r["pet_id"]) for r in live
                if r["action_type"] == "tag_added" and json.loads(r["details"] or "{}").get("pet_tag")}
    videos = {r["asset_id"] for r in live if json.loads(r["details"] or "{}").get("media") == "video"}
    return {
        "tagged": len(tagged_assets | tag_only),
        "pets": len({p for _, p in tagged_assets | tag_only if p}),
        "videos": len(videos),
        "album_added": types["album_added"],
        "tags": types["tag_added"],
        "refs": types["ref_added"],
        "negatives": types["negative_added"],
        "people": types["person_created"],
        "actions": len(rows),
        "undone": len(rows) - len(live),
    }


def refresh_batch(batch_ids: set[int]) -> None:
    """Recompute summaries and undone_at after undo/redo."""
    with db.connect() as c:
        for bid in batch_ids:
            if bid is None:
                continue
            s = summarise(c, bid)
            undoable = c.execute(
                f"SELECT COUNT(*) FROM actions WHERE batch_id = ? AND action_type NOT IN ({','.join('?' * len(NOT_UNDOABLE))})"
                " AND undone_at IS NULL AND json_extract(details, '$.from_action') IS NULL",
                (bid, *NOT_UNDOABLE)).fetchone()[0]
            c.execute("UPDATE batches SET summary = ?, undone_at = ? WHERE id = ?",
                      (json.dumps(s), None if undoable else time.time(), bid))


# ---------------------------------------------------------------- queries

def _filters(pet_id: int | None, source: str | None, start: float | None, end: float | None,
             only_undone: bool, prefix: str = "a.") -> tuple[str, list]:
    where, args = [], []
    if pet_id is not None:
        where.append(f"{prefix}pet_id = ?"); args.append(pet_id)
    if source:
        where.append(f"{prefix}source = ?"); args.append(source)
    if start is not None:
        where.append(f"{prefix}created_at >= ?"); args.append(start)
    if end is not None:
        where.append(f"{prefix}created_at < ?"); args.append(end)
    if only_undone:
        where.append(f"{prefix}undone_at IS NOT NULL")
    return (" AND ".join(where) or "1=1"), args


def list_batches(*, pet_id: int | None = None, source: str | None = None, start: float | None = None,
                 end: float | None = None, only_undone: bool = False, limit: int = 50, offset: int = 0) -> list[dict]:
    where, args = _filters(pet_id, source, start, end, only_undone)
    with db.connect() as c:
        rows = c.execute(
            f"""SELECT b.*, COUNT(a.id) AS matching,
                       SUM(CASE WHEN a.undone_at IS NOT NULL THEN 1 ELSE 0 END) AS matching_undone,
                       SUM(CASE WHEN a.undone_at IS NULL AND a.action_type NOT IN ('person_created')
                                 AND json_extract(a.details, '$.from_action') IS NULL THEN 1 ELSE 0 END) AS undoable,
                       SUM(CASE WHEN a.undone_at IS NOT NULL AND json_extract(a.details, '$.from_action') IS NULL
                                 THEN 1 ELSE 0 END) AS redoable,
                       SUM(CASE WHEN a.undo_error IS NOT NULL THEN 1 ELSE 0 END) AS errors,
                       group_concat(DISTINCT a.pet_id) AS pet_ids
                FROM batches b JOIN actions a ON a.batch_id = b.id
                WHERE {where}
                GROUP BY b.id ORDER BY b.started_at DESC, b.id DESC LIMIT ? OFFSET ?""",
            (*args, limit, offset)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["summary"] = json.loads(d["summary"] or "{}")
        d["pet_ids"] = [int(x) for x in (d["pet_ids"] or "").split(",") if x]
        out.append(d)
    return out


def get_actions(*, batch_id: int | None = None, ids: list[int] | None = None, pet_id: int | None = None,
                source: str | None = None, start: float | None = None, end: float | None = None,
                only_undone: bool = False, state: str | None = None) -> list[dict]:
    """state: None (all), 'live' (not undone), 'undone'."""
    where, args = _filters(pet_id, source, start, end, only_undone)
    if batch_id is not None:
        where += " AND a.batch_id = ?"; args.append(batch_id)
    if ids is not None:
        if not ids:
            return []
        where += f" AND a.id IN ({','.join('?' * len(ids))})"; args.extend(ids)
    if state == "live":
        where += " AND a.undone_at IS NULL"
    elif state == "undone":
        where += " AND a.undone_at IS NOT NULL"
    with db.connect() as c:
        rows = c.execute(
            f"""SELECT a.*, p.name AS pet_name FROM actions a LEFT JOIN pets p ON p.id = a.pet_id
                WHERE {where} ORDER BY a.id""", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d["details"] or "{}")
        out.append(d)
    return out


def set_undone(action_id: int, undone: bool, error: str | None = None, obj: str | None = "__keep__") -> None:
    with db.connect() as c:
        if obj != "__keep__":
            c.execute("UPDATE actions SET immich_object_id = ? WHERE id = ?", (obj, action_id))
        c.execute("UPDATE actions SET undone_at = ?, undo_error = ? WHERE id = ?",
                  (time.time() if undone else None, error, action_id))


def set_error(action_id: int, error: str) -> None:
    with db.connect() as c:
        c.execute("UPDATE actions SET undo_error = ? WHERE id = ?", (error, action_id))


def is_blocked(asset_id: str, pet_id: int) -> bool:
    """True if the user undid a tag of this pet on this asset (and didn't redo it):
    scans must not re-tag it."""
    with db.connect() as c:
        rows = c.execute(
            """SELECT undone_at FROM actions WHERE asset_id = ? AND pet_id = ?
               AND (action_type IN ('face_created', 'person_assigned')
                    OR (action_type = 'tag_added' AND json_extract(details, '$.pet_tag')))
               ORDER BY id DESC LIMIT 1""",
            (asset_id, pet_id)).fetchall()
    return bool(rows) and rows[0]["undone_at"] is not None


def export_csv() -> str:
    with db.connect() as c:
        rows = c.execute(
            """SELECT a.id, datetime(a.created_at, 'unixepoch') AS created_utc, a.batch_id, b.label AS batch,
                      a.source, a.action_type, p.name AS pet, a.pet_id, a.asset_id, a.immich_object_id,
                      a.confidence, datetime(a.undone_at, 'unixepoch') AS undone_utc, a.undo_error, a.details
               FROM actions a LEFT JOIN batches b ON b.id = a.batch_id LEFT JOIN pets p ON p.id = a.pet_id
               ORDER BY a.id""").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(rows[0].keys() if rows else ["id"])
    for r in rows:
        w.writerow(list(r))
    return buf.getvalue()


def prune() -> int:
    """AUDIT_RETENTION_DAYS > 0: delete UNDONE actions older than that (live history is kept)."""
    days = settings.audit_retention_days
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    with db.connect() as c:
        n = c.execute("DELETE FROM actions WHERE undone_at IS NOT NULL AND undone_at < ?", (cutoff,)).rowcount
        c.execute("DELETE FROM batches WHERE id NOT IN (SELECT DISTINCT batch_id FROM actions WHERE batch_id IS NOT NULL)")
    if n:
        log.info("Pruned %d undone audit entries older than %d days", n, days)
    return n
