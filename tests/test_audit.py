"""Audit log + undo/redo, with Immich mocked."""

from __future__ import annotations

import sqlite3
import time

import pytest

from app import actions, audit, db, undo


def make_pet(immich, name="Chewbacca"):
    person = immich.create_person(name)
    pid = db.create_pet(name, "black cat", person["id"])
    return db.get_pet(pid)


def tag_some(immich, pet, n=3, source="scan"):
    assets = [immich.add_asset() for _ in range(n)]
    det = {"width": 1000, "height": 750}
    with audit.Batch(source, "test scan") as b:
        for a in assets:
            actions.tag_box(pet, a, det, [0.2, 0.2, 0.6, 0.8], 0.91)
    return b.id, assets


def test_tagging_records_face_ids(immich):
    pet = make_pet(immich)
    bid, assets = tag_some(immich, pet)
    acts = audit.get_actions(batch_id=bid)
    assert [a["action_type"] for a in acts] == ["face_created"] * 3
    assert all(a["immich_object_id"] in immich.faces for a in acts)
    assert acts[0]["details"]["image_width"] == 1000 and acts[0]["details"]["box"] == [0.2, 0.2, 0.6, 0.8]
    batch = audit.list_batches()[0]
    assert batch["summary"]["tagged"] == 3 and batch["summary"]["pets"] == 1


def test_empty_batches_are_dropped(immich):
    with audit.Batch("poller", "idle"):
        pass
    assert audit.list_batches() == []


def test_undo_batch_removes_faces_adds_negatives_and_blocks(immich, job):
    pet = make_pet(immich)
    bid, assets = tag_some(immich, pet)
    res = undo.undo(job, {"batch_id": bid}, add_negative=True)
    assert res == {"done": 3, "failed": 0, "total": 3, "errors": [], "redo": False}
    assert immich.faces == {}
    assert all(audit.is_blocked(a, pet["id"]) for a in assets)
    with db.connect() as c:
        per_pet_negs = c.execute("SELECT COUNT(*) FROM samples WHERE kind='neg' AND pet_id = ?", (pet["id"],)).fetchone()[0]
        tagged = c.execute("SELECT COUNT(*) FROM tagged").fetchone()[0]
    assert per_pet_negs == 3 and tagged == 0
    assert db.list_samples("neg") == []  # per-pet negatives don't show under global Not my pets
    assert audit.list_batches()[0]["undone_at"] is not None


def test_undo_is_idempotent(immich, job):
    pet = make_pet(immich)
    bid, _ = tag_some(immich, pet)
    undo.undo(job, {"batch_id": bid}, add_negative=False)
    again = undo.undo(job, {"batch_id": bid}, add_negative=False)
    assert again["total"] == 0


def test_redo_restores_and_unblocks(immich, job):
    pet = make_pet(immich)
    bid, assets = tag_some(immich, pet)
    undo.undo(job, {"batch_id": bid}, add_negative=True)
    res = undo.redo(job, {"batch_id": bid})
    assert res["done"] == 3 and res["failed"] == 0
    assert len(immich.faces) == 3
    assert not any(audit.is_blocked(a, pet["id"]) for a in assets)
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM samples WHERE kind='neg'").fetchone()[0] == 0  # auto-negatives removed
    live = audit.get_actions(batch_id=bid, state="live")
    assert all(a["immich_object_id"] in immich.faces for a in live if a["action_type"] == "face_created")


def test_partial_failure_is_recorded_and_retryable(immich, job):
    pet = make_pet(immich)
    bid, assets = tag_some(immich, pet, n=4)
    bad = audit.get_actions(batch_id=bid)[1]["immich_object_id"]
    immich.fail_delete_face.add(bad)
    res = undo.undo(job, {"batch_id": bid}, add_negative=False)
    assert res["done"] == 3 and res["failed"] == 1 and "boom" in res["errors"][0]["error"]
    failed = [a for a in audit.get_actions(batch_id=bid) if a["undo_error"]]
    assert len(failed) == 1 and failed[0]["undone_at"] is None
    immich.fail_delete_face.clear()
    retry = undo.undo(job, {"batch_id": bid}, add_negative=False)
    assert retry == {"done": 1, "failed": 0, "total": 1, "errors": [], "redo": False}


def test_already_removed_in_immich_counts_as_success(immich, job):
    pet = make_pet(immich)
    bid, _ = tag_some(immich, pet, n=2)
    immich.faces.clear()  # user deleted the boxes by hand
    res = undo.undo(job, {"batch_id": bid}, add_negative=False)
    assert res["done"] == 2 and res["failed"] == 0


def test_never_touches_faces_it_did_not_create(immich, job):
    pet = make_pet(immich)
    other = immich.add_asset()
    manual = immich.create_face(asset_id=other, person_id=pet["person_id"], image_width=10, image_height=10,
                                x=1, y=1, width=5, height=5)
    bid, _ = tag_some(immich, pet, n=2)
    undo.undo(job, {"batch_id": bid}, add_negative=False)
    assert manual in immich.faces and len(immich.faces) == 1


def test_undo_single_action_and_person_created_is_kept(immich, job):
    pet = make_pet(immich)
    with audit.Batch("manual", "add pet") as b:
        b.record("person_created", pet_id=pet["id"], obj=pet["person_id"])
    bid, _ = tag_some(immich, pet, n=3)
    one = audit.get_actions(batch_id=bid)[0]
    undo.undo(job, {"action_ids": [one["id"]]}, add_negative=False)
    assert len(immich.faces) == 2
    assert undo.select({"batch_id": b.id}, redo=False) == []  # person_created never undone
    assert pet["person_id"] in immich.people


def test_review_tag_only_records_new_tags(immich, job, monkeypatch):
    from app import config

    object.__setattr__(config.settings, "tag_name", "Pet Tagger")
    try:
        a1, a2 = immich.add_asset(), immich.add_asset()
        tid = immich.ensure_tag("Pet Tagger")
        immich.tags[tid]["assets"].add(a1)  # user had already tagged a1
        with audit.Batch("scan", "t") as b:
            actions.apply_review_tag([a1, a2])
        acts = audit.get_actions(batch_id=b.id)
        assert [(a["action_type"], a["asset_id"]) for a in acts] == [("tag_added", a2)]
        undo.undo(job, {"batch_id": b.id}, add_negative=False)
        assert immich.tags[tid]["assets"] == {a1}  # the user's own tag survives
    finally:
        object.__setattr__(config.settings, "tag_name", "")


def test_legacy_actions_without_face_id_are_found_and_undone(immich, job):
    pet = make_pet(immich)
    asset = immich.add_asset()
    fid = immich.create_face(asset_id=asset, person_id=pet["person_id"], image_width=1000, image_height=750,
                             x=200, y=150, width=400, height=450)
    db.record_tag(asset, pet["id"], [0.2, 0.2, 0.6, 0.8], 0.9)
    with audit.Batch("scan", "legacy") as b:
        b.record("face_created", pet_id=pet["id"], asset_id=asset, box=[0.2, 0.2, 0.6, 0.8], legacy=True)
    res = undo.undo(job, {"batch_id": b.id}, add_negative=False)
    assert res["done"] == 1 and fid not in immich.faces


def test_preview_describes_changes_and_asks_over_25(immich):
    pet = make_pet(immich)
    bid, _ = tag_some(immich, pet, n=30)
    p = undo.preview(undo.select({"batch_id": bid}, redo=False))
    assert p["count"] == 30 and p["confirm"] is True
    assert p["lines"] == ["Remove 30 photos from Chewbacca"]


def test_date_range_and_pet_filters(immich, job):
    a, b = make_pet(immich, "A"), make_pet(immich, "B")
    tag_some(immich, a, n=2)
    tag_some(immich, b, n=2)
    now = time.time()
    sel = undo.select({"start": now - 60, "end": now + 60, "pet_id": a["id"]}, redo=False)
    assert len(sel) == 2 and all(x["pet_id"] == a["id"] for x in sel)


def test_scan_skips_blocked_pairs(immich, job):
    import numpy as np

    from app import scanner

    pet = make_pet(immich)
    bid, assets = tag_some(immich, pet, n=1)
    undo.undo(job, {"batch_id": bid}, add_negative=False)

    class Clf:
        pet_ids = [pet["id"]]

        def predict(self, X):
            return np.array([[0.99]])

    stats = scanner.new_stats("manual")
    tagged = {}
    scanner.process_asset(immich.get_asset(assets[0]), Clf(), {pet["id"]: pet}, stats, tagged)
    assert stats["tagged"] == 0 and stats["other"] == 1 and tagged == {}


def test_csv_export_and_prune(immich, job):
    from app import config

    pet = make_pet(immich)
    bid, _ = tag_some(immich, pet, n=2)
    undo.undo(job, {"batch_id": bid}, add_negative=False)
    csv_text = audit.export_csv()
    assert csv_text.splitlines()[0].startswith("id,created_utc,batch_id") and len(csv_text.splitlines()) == 3
    with db.connect() as c:
        c.execute("UPDATE actions SET undone_at = undone_at - 40 * 86400")
    object.__setattr__(config.settings, "audit_retention_days", 30)
    try:
        assert audit.prune() == 2
        assert audit.list_batches() == []
    finally:
        object.__setattr__(config.settings, "audit_retention_days", 0)


def test_per_pet_negative_only_affects_that_pet():
    import numpy as np

    from app.ml.classifier import PetClassifier

    rng = np.random.default_rng(3)

    def vecs(c, n):
        v = c + rng.normal(scale=0.5, size=(n, 512))
        return [(x / np.linalg.norm(x)).astype(np.float32) for x in v]

    ca, cb = rng.normal(size=512), rng.normal(size=512)
    tricky = vecs(cb, 1)[0]  # looks like B
    data = [("ref", 1, v) for v in vecs(ca, 10)] + [("ref", 2, v) for v in vecs(cb, 10)]
    data.append(("neg", 1, tricky))  # "not pet 1": must not teach pet 2 anything
    clf = PetClassifier().fit(data)
    p = clf.predict(tricky)[0]
    assert p[1] > 0.8  # still recognised as pet 2
