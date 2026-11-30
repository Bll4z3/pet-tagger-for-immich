"""SQLite storage. One connection per call, serialised writes, WAL mode."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

import numpy as np

from .config import settings

_lock = threading.RLock()

# The schema lives in migrations.py.



def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    with _lock:
        conn = _connect()
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init() -> None:
    """Create or upgrade the database in place (see migrations.py). Never drops data."""
    from .migrations import migrate

    settings.ensure_dirs()
    migrate(settings.db_path)


# ---------------------------------------------------------------- helpers

def vec_to_blob(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float32).tobytes()


def blob_to_vec(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)


def box_key(box: list[float]) -> str:
    return ",".join(f"{v:.4f}" for v in box)


def kv_get(key: str, default: Any = None) -> Any:
    with connect() as c:
        row = c.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def kv_set(key: str, value: Any) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )


def now() -> float:
    return time.time()


# ---------------------------------------------------------------- pets

def list_pets() -> list[dict]:
    with connect() as c:
        rows = c.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM samples s WHERE s.pet_id = p.id AND s.kind = 'ref') AS ref_count
               FROM pets p ORDER BY lower(p.name)"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_pet(pet_id: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM pets WHERE id = ?", (pet_id,)).fetchone()
    return dict(row) if row else None


def create_pet(name: str, description: str, person_id: str | None, album_enabled: bool = True) -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO pets(name, description, person_id, created_at, album_enabled) VALUES (?, ?, ?, ?, ?)",
            (name, description, person_id, now(), int(album_enabled)),
        )
        return int(cur.lastrowid)


def update_pet(pet_id: int, **fields: Any) -> None:
    allowed = {k: v for k, v in fields.items()
               if k in ("name", "description", "person_id", "album_enabled", "album_name", "album_id") and v is not None}
    if not allowed:
        return
    sets = ", ".join(f"{k} = ?" for k in allowed)
    with connect() as c:
        c.execute(f"UPDATE pets SET {sets} WHERE id = ?", (*allowed.values(), pet_id))
    if {"name", "description", "person_id"} & allowed.keys():
        mark_model_dirty()


def clear_pet_field(pet_id: int, field_name: str) -> None:
    assert field_name in ("album_id", "album_name")
    with connect() as c:
        c.execute(f"UPDATE pets SET {field_name} = NULL WHERE id = ?", (pet_id,))


def best_tagged_asset(pet_id: int) -> str | None:
    """The pet's highest-confidence tagged photo (for the album cover)."""
    with connect() as c:
        row = c.execute("SELECT asset_id FROM tagged WHERE pet_id = ? AND score IS NOT NULL ORDER BY score DESC LIMIT 1",
                        (pet_id,)).fetchone()
    return row[0] if row else None


def delete_pet(pet_id: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM pets WHERE id = ?", (pet_id,))
    mark_model_dirty()


# ---------------------------------------------------------------- samples

def add_sample(pet_id: int | None, kind: str, asset_id: str, box: list[float], emb: np.ndarray,
               frame: int | None = None) -> int | None:
    """Insert a ref/negative; returns its id, or None if that exact crop is already stored.

    kind='ref': pet_id is the pet. kind='neg': pet_id NULL = "not any of my pets" (shown under
    Not my pets); pet_id set = "not THIS pet" (added when a tag is undone)."""
    with connect() as c:
        dup = c.execute(
            "SELECT id FROM samples WHERE kind = ? AND pet_id IS ? AND asset_id = ? AND box = ? AND frame IS ?",
            (kind, pet_id, asset_id, json.dumps(box), frame),
        ).fetchone()
        if dup:
            return None
        cur = c.execute(
            "INSERT INTO samples(pet_id, kind, asset_id, box, embedding, created_at, frame) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pet_id, kind, asset_id, json.dumps(box), vec_to_blob(emb), now(), frame),
        )
        sid = int(cur.lastrowid)
    mark_model_dirty()
    return sid


_SAMPLE_COLS = "id, pet_id, kind, asset_id, box, frame, created_at"


def _sample_rows(rows) -> list[dict]:
    out = []
    for r in rows:
        d = dict(r)
        d["box"] = json.loads(d["box"])
        out.append(d)
    return out


def list_samples(kind: str, pet_id: int | None = None) -> list[dict]:
    """kind='ref': that pet's refs. kind='neg': the global "Not my pets" list."""
    with connect() as c:
        if kind == "ref":
            rows = c.execute(f"SELECT {_SAMPLE_COLS} FROM samples WHERE kind = 'ref' AND pet_id = ? ORDER BY id DESC",
                             (pet_id,)).fetchall()
        else:
            rows = c.execute(f"SELECT {_SAMPLE_COLS} FROM samples WHERE kind = 'neg' AND pet_id IS NULL ORDER BY id DESC"
                             ).fetchall()
    return _sample_rows(rows)


def get_sample(sample_id: int) -> dict | None:
    with connect() as c:
        row = c.execute(f"SELECT {_SAMPLE_COLS} FROM samples WHERE id = ?", (sample_id,)).fetchone()
    return _sample_rows([row])[0] if row else None


def get_samples(sample_ids: list[int]) -> list[dict]:
    if not sample_ids:
        return []
    with connect() as c:
        rows = c.execute(f"SELECT {_SAMPLE_COLS} FROM samples WHERE id IN ({','.join('?' * len(sample_ids))})",
                         sample_ids).fetchall()
    return _sample_rows(rows)


def delete_samples(sample_ids: list[int]) -> None:
    with connect() as c:
        c.executemany("DELETE FROM samples WHERE id = ?", [(i,) for i in sample_ids])
    mark_model_dirty()


def clear_samples(kind: str, pet_id: int | None = None) -> list[int]:
    """Clear a pet's refs, or the global Not my pets list (per-pet negatives are kept)."""
    where = "kind='ref' AND pet_id = ?" if kind == "ref" else "kind='neg' AND pet_id IS NULL"
    args = (pet_id,) if kind == "ref" else ()
    with connect() as c:
        ids = [r[0] for r in c.execute(f"SELECT id FROM samples WHERE {where}", args)]
        c.execute(f"DELETE FROM samples WHERE {where}", args)
    mark_model_dirty()
    return ids


def training_data() -> list[tuple[str, int | None, np.ndarray]]:
    """[(kind, pet_id, embedding)]: ('ref', pet), ('neg', None) global, ('neg', pet) not-this-pet."""
    with connect() as c:
        rows = c.execute("SELECT pet_id, kind, embedding FROM samples").fetchall()
    return [(r["kind"], r["pet_id"], blob_to_vec(r["embedding"])) for r in rows]


def sample_asset_ids(pet_id: int | None = None) -> set[str]:
    """Asset ids already used as a ref for pet_id, or as any negative."""
    with connect() as c:
        rows = c.execute(
            "SELECT asset_id FROM samples WHERE kind = 'neg' OR (kind = 'ref' AND pet_id IS ?)", (pet_id,)
        ).fetchall()
    return {r[0] for r in rows}


def all_sample_asset_ids() -> set[str]:
    with connect() as c:
        return {r[0] for r in c.execute("SELECT asset_id FROM samples")}


def samples_version() -> str:
    with connect() as c:
        row = c.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM samples").fetchone()
        pets = c.execute("SELECT group_concat(id) FROM pets").fetchone()[0] or ""
    return f"{row[0]}:{row[1]}:{pets}:{kv_get('model_dirty', 0)}"


def mark_model_dirty() -> None:
    kv_set("model_dirty", int(time.time() * 1000))


# ---------------------------------------------------------------- caches

def get_detection(asset_id: str) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM detections WHERE asset_id = ?", (asset_id,)).fetchone()
    if not row:
        return None
    return {"width": row["width"], "height": row["height"], "boxes": json.loads(row["boxes"])}


def put_detection(asset_id: str, width: int, height: int, boxes: list[dict]) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO detections(asset_id, width, height, boxes) VALUES (?, ?, ?, ?)",
            (asset_id, width, height, json.dumps(boxes)),
        )


def get_embedding(asset_id: str, box: list[float]) -> np.ndarray | None:
    with connect() as c:
        row = c.execute(
            "SELECT vec FROM embeddings WHERE asset_id = ? AND box_key = ?", (asset_id, box_key(box))
        ).fetchone()
    return blob_to_vec(row["vec"]) if row else None


def put_embedding(asset_id: str, box: list[float], vec: np.ndarray) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO embeddings(asset_id, box_key, vec) VALUES (?, ?, ?)",
            (asset_id, box_key(box), vec_to_blob(vec)),
        )


# ---------------------------------------------------------------- low confidence + tagged

def add_low_conf(asset_id: str, box: list[float], pet_id: int, score: float, *, frame: int | None = None,
                 hits: int | None = None, frames_total: int | None = None, media: str = "image") -> bool:
    with connect() as c:
        cur = c.execute(
            """INSERT OR IGNORE INTO low_conf(asset_id, box, pet_id, score, created_at, frame, hits, frames_total, media)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (asset_id, json.dumps(box), pet_id, score, now(), frame, hits, frames_total, media),
        )
        return cur.rowcount > 0


def list_low_conf() -> list[dict]:
    with connect() as c:
        rows = c.execute(
            """SELECT l.*, p.name AS pet_name, v.duration_ms, v.frames AS video_frames
               FROM low_conf l LEFT JOIN pets p ON p.id = l.pet_id
               LEFT JOIN video_results v ON v.asset_id = l.asset_id
               ORDER BY l.score DESC"""
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["box"] = json.loads(d["box"])
        out.append(d)
    return out


def count_low_conf() -> int:
    with connect() as c:
        return int(c.execute("SELECT COUNT(*) FROM low_conf").fetchone()[0])


def get_low_conf(ids: list[int]) -> list[dict]:
    if not ids:
        return []
    with connect() as c:
        q = f"SELECT * FROM low_conf WHERE id IN ({','.join('?' * len(ids))})"
        rows = c.execute(q, ids).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["box"] = json.loads(d["box"])
        out.append(d)
    return out


def delete_low_conf(ids: list[int]) -> None:
    with connect() as c:
        c.executemany("DELETE FROM low_conf WHERE id = ?", [(i,) for i in ids])


def delete_low_conf_for_asset(asset_id: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM low_conf WHERE asset_id = ?", (asset_id,))


def record_tag(asset_id: str, pet_id: int, box: list[float], score: float | None) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO tagged(asset_id, pet_id, box, score, created_at) VALUES (?, ?, ?, ?, ?)",
            (asset_id, pet_id, json.dumps(box), score, now()),
        )


def is_tagged(asset_id: str, pet_id: int) -> bool:
    with connect() as c:
        return c.execute(
            "SELECT 1 FROM tagged WHERE asset_id = ? AND pet_id = ?", (asset_id, pet_id)
        ).fetchone() is not None
