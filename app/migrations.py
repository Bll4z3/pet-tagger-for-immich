"""Numbered, in-place schema migrations for /data/pet_tagger.db.

The schema version lives in `PRAGMA user_version`. Each migration runs in its
own transaction, so a failure leaves the database at the previous version.
Before upgrading an existing database we take a backup copy next to it
(pet_tagger.db.bak-v<old>), so nothing is ever lost and /data never has to be
deleted.

Databases from v1.0 (no version set) are version 0 and simply run every step;
step 1 uses CREATE ... IF NOT EXISTS so it is a no-op for them.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("pet_tagger.migrations")


def _m1_baseline(c: sqlite3.Connection) -> None:
    """The v1.0 schema."""
    stmts = [
        """CREATE TABLE IF NOT EXISTS pets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', person_id TEXT, created_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pet_id INTEGER REFERENCES pets(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK (kind IN ('ref', 'neg')),
            asset_id TEXT NOT NULL, box TEXT NOT NULL, embedding BLOB NOT NULL, created_at REAL NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS ix_samples_pet ON samples(pet_id, kind)",
        """CREATE TABLE IF NOT EXISTS detections (
            asset_id TEXT PRIMARY KEY, width INTEGER NOT NULL, height INTEGER NOT NULL, boxes TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS embeddings (
            asset_id TEXT NOT NULL, box_key TEXT NOT NULL, vec BLOB NOT NULL, PRIMARY KEY (asset_id, box_key))""",
        """CREATE TABLE IF NOT EXISTS low_conf (
            id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT NOT NULL, box TEXT NOT NULL,
            pet_id INTEGER REFERENCES pets(id) ON DELETE CASCADE, score REAL NOT NULL, created_at REAL NOT NULL,
            UNIQUE (asset_id, box))""",
        """CREATE TABLE IF NOT EXISTS tagged (
            asset_id TEXT NOT NULL, pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
            box TEXT NOT NULL, score REAL, created_at REAL NOT NULL, PRIMARY KEY (asset_id, pet_id))""",
        "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ]
    for s in stmts:
        c.execute(s)


def _m2_audit_log(c: sqlite3.Connection) -> None:
    """Audit log: batches of actions, each individually undoable."""
    c.execute("""CREATE TABLE batches (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        source      TEXT NOT NULL,
        label       TEXT NOT NULL DEFAULT '',
        started_at  REAL NOT NULL,
        finished_at REAL,
        summary     TEXT NOT NULL DEFAULT '{}',
        undone_at   REAL)""")
    c.execute("""CREATE TABLE actions (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at       REAL NOT NULL,
        batch_id         INTEGER REFERENCES batches(id) ON DELETE CASCADE,
        source           TEXT NOT NULL,
        action_type      TEXT NOT NULL,
        pet_id           INTEGER REFERENCES pets(id) ON DELETE SET NULL,
        asset_id         TEXT,
        immich_object_id TEXT,
        confidence       REAL,
        details          TEXT NOT NULL DEFAULT '{}',
        undone_at        REAL,
        undo_error       TEXT)""")
    c.execute("CREATE INDEX ix_actions_batch ON actions(batch_id)")
    c.execute("CREATE INDEX ix_actions_pet ON actions(pet_id, created_at)")
    c.execute("CREATE INDEX ix_actions_asset ON actions(asset_id, pet_id)")
    c.execute("CREATE INDEX ix_actions_created ON actions(created_at)")

    # Backfill tags made before the audit log existed, so they can be undone too.
    rows = c.execute("SELECT asset_id, pet_id, box, score, created_at FROM tagged ORDER BY created_at").fetchall()
    if rows:
        t0 = rows[0][4]
        cur = c.execute(
            "INSERT INTO batches(source, label, started_at, finished_at, summary) VALUES ('scan', ?, ?, ?, ?)",
            ("Tags from before history existed", t0, rows[-1][4],
             json.dumps({"tagged": len(rows), "pets": len({r[1] for r in rows})})))
        bid = cur.lastrowid
        c.executemany(
            """INSERT INTO actions(created_at, batch_id, source, action_type, pet_id, asset_id, confidence, details)
               VALUES (?, ?, 'scan', 'face_created', ?, ?, ?, ?)""",
            [(r[4], bid, r[1], r[0], r[3], json.dumps({"box": json.loads(r[2]), "legacy": True})) for r in rows])


def _m3_albums(c: sqlite3.Connection) -> None:
    """Per-pet auto albums. Existing pets start with auto album OFF (no surprise albums after
    an upgrade); new pets get it ON when created."""
    c.execute("ALTER TABLE pets ADD COLUMN album_enabled INTEGER NOT NULL DEFAULT 0")
    c.execute("ALTER TABLE pets ADD COLUMN album_name TEXT")
    c.execute("ALTER TABLE pets ADD COLUMN album_id TEXT")


def _m4_video(c: sqlite3.Connection) -> None:
    """Video support: per-video analysis cache, frame-aware samples and review entries."""
    c.execute("""CREATE TABLE video_results (
        asset_id     TEXT PRIMARY KEY,
        checksum     TEXT NOT NULL,
        duration_ms  INTEGER,
        frames       TEXT NOT NULL,          -- JSON [{t, w, h, boxes:[{box,conf,label}]}]
        processed_at REAL NOT NULL)""")
    c.execute("ALTER TABLE samples ADD COLUMN frame INTEGER")       # NULL = preview image
    c.execute("ALTER TABLE low_conf ADD COLUMN frame INTEGER")
    c.execute("ALTER TABLE low_conf ADD COLUMN hits INTEGER")
    c.execute("ALTER TABLE low_conf ADD COLUMN frames_total INTEGER")
    c.execute("ALTER TABLE low_conf ADD COLUMN media TEXT NOT NULL DEFAULT 'image'")


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "baseline schema", _m1_baseline),
    (2, "audit log", _m2_audit_log),
    (3, "auto albums", _m3_albums),
    (4, "video support", _m4_video),
]
LATEST = MIGRATIONS[-1][0]


def _has_tables(c: sqlite3.Connection) -> bool:
    return c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='pets'").fetchone()[0] > 0


def _backup(db_path: Path, version: int) -> Path:
    dest = db_path.with_name(f"{db_path.name}.bak-v{version}-{int(time.time())}")
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(dest)
        with dst:
            src.backup(dst)
        dst.close()
    finally:
        src.close()
    return dest


def migrate(db_path: Path) -> int:
    """Bring the database up to LATEST. Returns the final version."""
    c = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    try:
        c.execute("PRAGMA journal_mode = WAL")
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version > LATEST:
            raise RuntimeError(f"Database version {version} is newer than this app ({LATEST}). Update Pet Tagger.")
        if version == LATEST:
            return version
        if _has_tables(c):
            path = _backup(db_path, version)
            log.info("Backed up database (v%d) to %s before migrating", version, path.name)
        c.execute("PRAGMA foreign_keys = OFF")
        for number, name, step in MIGRATIONS:
            if number <= version:
                continue
            c.execute("BEGIN")
            try:
                step(c)
                c.execute(f"PRAGMA user_version = {number}")
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                log.exception("Migration %d (%s) failed; database left at version %d", number, name, version)
                raise
            version = number
            log.info("Database migrated to v%d (%s)", number, name)
        return version
    finally:
        c.close()
