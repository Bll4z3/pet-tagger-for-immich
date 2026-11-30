"""Auto albums, with Immich mocked."""

from __future__ import annotations

import pytest

from app import actions, albums, audit, db, prefs, undo
from app.config import settings


def make_pet(immich, name="Chewbacca", album=True):
    person = immich.create_person(name)
    pid = db.create_pet(name, "", person["id"], album_enabled=album)
    return db.get_pet(pid)


def scan_tag(immich, pet, n=3, assets=None):
    """Tag n assets in a batch and run the post-tagging hook, like a scan does."""
    assets = assets or [immich.add_asset() for _ in range(n)]
    det = {"width": 1000, "height": 750}
    with audit.Batch("scan", "scan") as b:
        for a in assets:
            actions.tag_box(pet, a, det, [0.2, 0.2, 0.6, 0.8], 0.9)
        actions.after_tagging(assets, {pet["id"]: assets})
    return b.id, assets


def album_of(immich, pet):
    pet = db.get_pet(pet["id"])
    return immich.albums[pet["album_id"]]


def test_tagging_creates_album_with_template_name_and_records_additions(immich):
    pet = make_pet(immich)
    bid, assets = scan_tag(immich, pet)
    alb = album_of(immich, pet)
    assert alb["albumName"] == "Chewbacca \U0001f43e"
    assert alb["assets"] == set(assets)
    added = [a for a in audit.get_actions(batch_id=bid) if a["action_type"] == "album_added"]
    assert len(added) == 3 and all(a["immich_object_id"] == db.get_pet(pet["id"])["album_id"] for a in added)


def test_album_disabled_means_no_album(immich):
    pet = make_pet(immich, album=False)
    scan_tag(immich, pet)
    assert immich.albums == {} and db.get_pet(pet["id"])["album_id"] is None


def test_deduplicates_and_never_records_user_added_photos(immich, job):
    pet = make_pet(immich)
    mine = immich.add_asset()
    aid = albums.ensure_album(pet)
    immich.albums[aid]["assets"].add(mine)  # I put this one in the album by hand
    bid, assets = scan_tag(immich, pet, assets=[mine, immich.add_asset()])
    added = [a["asset_id"] for a in audit.get_actions(batch_id=bid) if a["action_type"] == "album_added"]
    assert added == [assets[1]]
    undo.undo(job, {"batch_id": bid}, add_negative=False)
    assert immich.albums[aid]["assets"] == {mine}  # my photo stays


def test_additions_are_batched(immich, monkeypatch):
    object.__setattr__(settings, "album_batch_size", 2)
    try:
        pet = make_pet(immich)
        scan_tag(immich, pet, n=5)
        assert [c for c in immich.calls if c.startswith("album_add")] == ["album_add 2", "album_add 2", "album_add 1"]
    finally:
        object.__setattr__(settings, "album_batch_size", 500)


def test_deleted_album_is_recreated(immich):
    pet = make_pet(immich)
    scan_tag(immich, pet, n=1)
    old = db.get_pet(pet["id"])["album_id"]
    del immich.albums[old]  # deleted in Immich
    scan_tag(immich, db.get_pet(pet["id"]), n=1)
    new = db.get_pet(pet["id"])["album_id"]
    assert new != old and len(immich.albums[new]["assets"]) == 1


def test_undoing_one_tag_removes_it_from_the_album(immich, job):
    pet = make_pet(immich)
    bid, assets = scan_tag(immich, pet, n=3)
    face = next(a for a in audit.get_actions(batch_id=bid)
                if a["action_type"] == "face_created" and a["asset_id"] == assets[0])
    res = undo.undo(job, {"action_ids": [face["id"]]}, add_negative=False)
    assert res["done"] == 2  # face + album entry
    assert album_of(immich, pet)["assets"] == set(assets[1:])


def test_all_pets_album_keeps_asset_tagged_with_another_pet(immich, job):
    prefs.update({"all_pets_album": True})
    a, b = make_pet(immich, "A"), make_pet(immich, "B")
    shared = immich.add_asset()
    bid_a, _ = scan_tag(immich, a, assets=[shared])
    scan_tag(immich, b, assets=[shared])
    allp = immich.albums[db.kv_get(albums.ALL_PETS_KEY)]
    assert allp["albumName"] == "All Pets \U0001f43e" and allp["assets"] == {shared}
    undo.undo(job, {"batch_id": bid_a}, add_negative=False)
    assert allp["assets"] == {shared}  # B is still tagged on it
    assert album_of(immich, a)["assets"] == set()


def test_sync_backfills_from_person(immich, job):
    pet = make_pet(immich)
    _, assets = scan_tag(immich, pet, n=2)
    extra = immich.add_asset()  # tagged as the person directly in Immich
    immich.create_face(asset_id=extra, person_id=pet["person_id"], image_width=10, image_height=10,
                       x=0, y=0, width=5, height=5)
    res = albums.sync(job, pet["id"])
    assert res["added"] == 1 and res["already"] == 2
    assert album_of(immich, pet)["assets"] == set(assets) | {extra}
    assert audit.list_batches()[0]["source"] == "album_sync"


def test_rename_and_delete_album_never_deletes_assets(immich):
    pet = make_pet(immich)
    _, assets = scan_tag(immich, pet, n=2)
    pet = db.get_pet(pet["id"])
    assert albums.rename(pet, "Chewie") == "Chewie \U0001f43e"
    assert album_of(immich, pet)["albumName"] == "Chewie \U0001f43e"
    albums.delete(pet)
    assert immich.albums == {} and all(a in immich.assets for a in assets)


def test_redo_readds_and_recreates_deleted_album(immich, job):
    pet = make_pet(immich)
    bid, assets = scan_tag(immich, pet, n=2)
    undo.undo(job, {"batch_id": bid}, add_negative=False)
    del immich.albums[db.get_pet(pet["id"])["album_id"]]
    res = undo.redo(job, {"batch_id": bid})
    assert res["failed"] == 0
    assert album_of(immich, pet)["assets"] == set(assets)


def test_cover_is_highest_confidence_photo(immich):
    prefs.update({"album_cover": True})
    pet = make_pet(immich)
    a1, a2 = immich.add_asset(), immich.add_asset()
    det = {"width": 1000, "height": 750}
    with audit.Batch("scan", "s"):
        actions.tag_box(pet, a1, det, [0.1, 0.1, 0.5, 0.5], 0.81)
        actions.tag_box(pet, a2, det, [0.1, 0.1, 0.5, 0.5], 0.97)
        actions.after_tagging([a1, a2], {pet["id"]: [a1, a2]})
    assert album_of(immich, pet)["thumb"] == a2


def test_preview_lists_album_removals(immich):
    pet = make_pet(immich)
    bid, _ = scan_tag(immich, pet, n=2)
    lines = undo.preview(undo.select({"batch_id": bid}, redo=False))["lines"]
    assert lines == ["Remove 2 photos from Chewbacca", "Remove 2 photos from album 'Chewbacca \U0001f43e'"]
