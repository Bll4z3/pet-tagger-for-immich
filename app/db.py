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

SCHEMA = """
CREATE TABLE IF NOT EXISTS pets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    person_id   TEXT,
    created_at  REAL NOT NULL
);

-- kind = 'ref' (pet_id set) or 'neg' (pet_id NULL, "Not my pets")
CREATE TABLE IF NOT EXISTS samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id     INTEGER REFERENCES pets(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('ref', 'neg')),
    asset_id   TEXT NOT NULL,
    box        TEXT NOT NULL,          -- JSON [x1,y1,x2,y2] normalised 0..1
    embedding  BLOB NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_samples_pet ON samples(pet_id, kind);

-- YOLO results per asset preview (so we never re-detect)
CREATE TABLE IF NOT EXISTS detections (
    asset_id TEXT PRIMARY KEY,
    width    INTEGER NOT NULL,
    height   INTEGER NOT NULL,
    boxes    TEXT NOT NULL             -- JSON [{box:[..], conf, label}]
);

-- CLIP embedding per (asset, box)
CREATE TABLE IF NOT EXISTS embeddings (
    asset_id TEXT NOT NULL,
    box_key  TEXT NOT NULL,
    vec      BLOB NOT NULL,
    PRIMARY KEY (asset_id, box_key)
);

CREATE TABLE IF NOT EXISTS low_conf (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id   TEXT NOT NULL,
    box        TEXT NOT NULL,
    pet_id     INTEGER REFERENCES pets(id) ON DELETE CASCADE,
    score      REAL NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (asset_id, box)
);

CREATE TABLE IF NOT EXISTS tagged (
    asset_id   TEXT NOT NULL,
    pet_id     INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    box        TEXT NOT NULL,
    score      REAL,
    created_at REAL NOT NULL,
    PRIMARY KEY (asset_id, pet_id)
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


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
    settings.ensure_dirs()
    with connect() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)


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


def create_pet(name: str, description: str, person_id: str | None) -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO pets(name, description, person_id, created_at) VALUES (?, ?, ?, ?)",
            (name, description, person_id, now()),
        )
        return int(cur.lastrowid)


def update_pet(pet_id: int, **fields: Any) -> None:
    allowed = {k: v for k, v in fields.items() if k in ("name", "description", "person_id") and v is not None}
    if not allowed:
        return
    sets = ", ".join(f"{k} = ?" for k in allowed)
    with connect() as c:
        c.execute(f"UPDATE pets SET {sets} WHERE id = ?", (*allowed.values(), pet_id))
    mark_model_dirty()


def delete_pet(pet_id: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM pets WHERE id = ?", (pet_id,))
    mark_model_dirty()


# ---------------------------------------------------------------- samples

def add_sample(pet_id: int | None, kind: str, asset_id: str, box: list[float], emb: np.ndarray) -> int | None:
    """Insert a ref/negative; returns its id, or None if that exact crop is already stored."""
    with connect() as c:
        dup = c.execute(
            "SELECT id FROM samples WHERE kind = ? AND pet_id IS ? AND asset_id = ? AND box = ?",
            (kind, pet_id, asset_id, json.dumps(box)),
        ).fetchone()
        if dup:
            return None
        cur = c.execute(
            "INSERT INTO samples(pet_id, kind, asset_id, box, embedding, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (pet_id, kind, asset_id, json.dumps(box), vec_to_blob(emb), now()),
        )
        sid = int(cur.lastrowid)
    mark_model_dirty()
    return sid


def list_samples(kind: str, pet_id: int | None = None) -> list[dict]:
    with connect() as c:
        if kind == "ref":
            rows = c.execute(
                "SELECT id, pet_id, asset_id, box, created_at FROM samples WHERE kind = 'ref' AND pet_id = ? ORDER BY id DESC",
                (pet_id,),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT id, pet_id, asset_id, box, created_at FROM samples WHERE kind = 'neg' ORDER BY id DESC"
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["box"] = json.loads(d["box"])
        out.append(d)
    return out


def get_sample(sample_id: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT id, pet_id, kind, asset_id, box FROM samples WHERE id = ?", (sample_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["box"] = json.loads(d["box"])
    return d


def delete_samples(sample_ids: list[int]) -> None:
    with connect() as c:
        c.executemany("DELETE FROM samples WHERE id = ?", [(i,) for i in sample_ids])
    mark_model_dirty()


def clear_samples(kind: str, pet_id: int | None = None) -> list[int]:
    with connect() as c:
        if kind == "ref":
            ids = [r[0] for r in c.execute("SELECT id FROM samples WHERE kind='ref' AND pet_id = ?", (pet_id,))]
            c.execute("DELETE FROM samples WHERE kind='ref' AND pet_id = ?", (pet_id,))
        else:
            ids = [r[0] for r in c.execute("SELECT id FROM samples WHERE kind='neg'")]
            c.execute("DELETE FROM samples WHERE kind='neg'")
    mark_model_dirty()
    return ids


def training_data() -> list[tuple[int | None, np.ndarray]]:
    """[(pet_id or None for negatives, embedding)]"""
    with connect() as c:
        rows = c.execute("SELECT pet_id, kind, embedding FROM samples").fetchall()
    return [(r["pet_id"] if r["kind"] == "ref" else None, blob_to_vec(r["embedding"])) for r in rows]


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

def add_low_conf(asset_id: str, box: list[float], pet_id: int, score: float) -> bool:
    with connect() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO low_conf(asset_id, box, pet_id, score, created_at) VALUES (?, ?, ?, ?, ?)",
            (asset_id, json.dumps(box), pet_id, score, now()),
        )
        return cur.rowcount > 0


def list_low_conf() -> list[dict]:
    with connect() as c:
        rows = c.execute(
            """SELECT l.*, p.name AS pet_name FROM low_conf l LEFT JOIN pets p ON p.id = l.pet_id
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
