"""Upgrading a v1.0 database in place must keep every row."""

from __future__ import annotations

import json
import sqlite3

from app.migrations import LATEST, migrate

V1_SCHEMA = """
CREATE TABLE pets (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                   person_id TEXT, created_at REAL NOT NULL);
CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, pet_id INTEGER REFERENCES pets(id) ON DELETE CASCADE,
                      kind TEXT NOT NULL CHECK (kind IN ('ref', 'neg')), asset_id TEXT NOT NULL, box TEXT NOT NULL,
                      embedding BLOB NOT NULL, created_at REAL NOT NULL);
CREATE TABLE detections (asset_id TEXT PRIMARY KEY, width INTEGER NOT NULL, height INTEGER NOT NULL, boxes TEXT NOT NULL);
CREATE TABLE embeddings (asset_id TEXT NOT NULL, box_key TEXT NOT NULL, vec BLOB NOT NULL, PRIMARY KEY (asset_id, box_key));
CREATE TABLE low_conf (id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT NOT NULL, box TEXT NOT NULL,
                       pet_id INTEGER REFERENCES pets(id) ON DELETE CASCADE, score REAL NOT NULL, created_at REAL NOT NULL,
                       UNIQUE (asset_id, box));
CREATE TABLE tagged (asset_id TEXT NOT NULL, pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
                     box TEXT NOT NULL, score REAL, created_at REAL NOT NULL, PRIMARY KEY (asset_id, pet_id));
CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def make_v1(path):
    c = sqlite3.connect(path)
    c.executescript(V1_SCHEMA)
    c.execute("INSERT INTO pets(name, person_id, created_at) VALUES ('Rex', 'p1', 1)")
    c.execute("INSERT INTO samples(pet_id, kind, asset_id, box, embedding, created_at) VALUES (1,'ref','a1','[0,0,1,1]',x'00',1)")
    c.execute("INSERT INTO samples(pet_id, kind, asset_id, box, embedding, created_at) VALUES (NULL,'neg','a2','[0,0,1,1]',x'00',1)")
    c.execute("INSERT INTO tagged VALUES ('a3', 1, '[0.1,0.1,0.5,0.5]', 0.93, 100)")
    c.execute("INSERT INTO low_conf(asset_id, box, pet_id, score, created_at) VALUES ('a4','[0,0,1,1]',1,0.6,1)")
    c.execute("INSERT INTO kv VALUES ('poll_cursor', '\"2025-01-01T00:00:00+00:00\"')")
    c.commit()
    c.close()


def test_upgrade_from_v1_keeps_data_and_backs_up(tmp_path):
    db = tmp_path / "pet_tagger.db"
    make_v1(db)
    assert migrate(db) == LATEST
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == LATEST
    for table, n in (("pets", 1), ("samples", 2), ("tagged", 1), ("low_conf", 1), ("kv", 1)):
        assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == n, table
    # old tags become undoable history
    row = c.execute("SELECT source, action_type, pet_id, asset_id, confidence, details FROM actions").fetchone()
    assert row[:5] == ("scan", "face_created", 1, "a3", 0.93)
    assert json.loads(row[5]) == {"box": [0.1, 0.1, 0.5, 0.5], "legacy": True}
    # new columns with safe defaults
    assert c.execute("SELECT album_enabled, album_name, album_id FROM pets").fetchone() == (0, None, None)
    assert c.execute("SELECT frame FROM samples WHERE id = 1").fetchone() == (None,)
    assert c.execute("SELECT media FROM low_conf").fetchone() == ("image",)
    c.close()
    assert len(list(tmp_path.glob("pet_tagger.db.bak-v0-*"))) == 1


def test_migrate_is_idempotent_and_fresh_db_needs_no_backup(tmp_path):
    db = tmp_path / "pet_tagger.db"
    assert migrate(db) == LATEST
    assert migrate(db) == LATEST
    assert list(tmp_path.glob("*.bak-*")) == []


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    from app import migrations

    db = tmp_path / "pet_tagger.db"
    make_v1(db)

    def boom(c):
        c.execute("CREATE TABLE half_done (x)")
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:1] + [(2, "broken", boom)])
    try:
        migrate(db)
    except RuntimeError:
        pass
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='half_done'").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM pets").fetchone()[0] == 1
