"""Auto albums: one Immich album per pet (plus an optional "All pets" album) kept in sync.

- Albums are linked by id (stored per pet), so renaming the album in Immich doesn't break it.
- If a stored album was deleted in Immich it is recreated (and logged), never a crash.
- Additions are de-duplicated against the album's current contents, then sent in batches
  (ALBUM_BATCH_SIZE, default 500). Only assets the tool actually added are recorded as
  `album_added`, so undo never removes photos you put in the album yourself.
- Albums are only ever created, renamed or (on request) deleted; assets are never deleted.
"""

from __future__ import annotations

import logging

from . import audit, db, prefs
from .config import settings
from .immich import ImmichError, ImmichNotFound, client
from .jobs import Job, UserError

log = logging.getLogger("pet_tagger.albums")

ALL_PETS_KEY = "all_pets_album_id"


def default_name(pet_name: str) -> str:
    try:
        return settings.album_name_template.format(name=pet_name)
    except (KeyError, IndexError, ValueError):
        return f"{pet_name} \U0001f43e"


def album_name(pet: dict) -> str:
    return pet.get("album_name") or default_name(pet["name"])


def _chunks(ids: list[str]):
    n = settings.album_batch_size
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


# ---------------------------------------------------------------- album lookup / creation

def ensure_album(pet: dict) -> str:
    """The pet's album id, creating (or re-creating) the album if needed."""
    aid = pet.get("album_id")
    if aid:
        try:
            client.get_album(aid)
            return aid
        except ImmichNotFound:
            log.warning("Album for %s (%s) was deleted in Immich; creating it again", pet["name"], aid)
    album = client.create_album(album_name(pet))
    db.update_pet(pet["id"], album_id=album["id"])
    pet["album_id"] = album["id"]
    log.info("Created album %r for %s", album_name(pet), pet["name"])
    return album["id"]


def ensure_all_pets_album() -> str:
    aid = db.kv_get(ALL_PETS_KEY)
    if aid:
        try:
            client.get_album(aid)
            return aid
        except ImmichNotFound:
            log.warning("All pets album (%s) was deleted in Immich; creating it again", aid)
    album = client.create_album(prefs.get("all_pets_album_name"))
    db.kv_set(ALL_PETS_KEY, album["id"])
    return album["id"]


def album_info(pet: dict) -> dict:
    """Album row for the UI: name, id, count, link. Does not create anything."""
    info = {"enabled": bool(pet.get("album_enabled")), "name": album_name(pet), "id": pet.get("album_id"),
            "count": None, "exists": False, "url": None}
    if pet.get("album_id"):
        try:
            a = client.get_album(pet["album_id"])
            info.update(exists=True, name=a.get("albumName") or info["name"], count=a.get("assetCount"),
                        url=f"{settings.browser_immich_url}/albums/{pet['album_id']}")
        except ImmichNotFound:
            info["id"] = None  # will be recreated on the next addition
        except ImmichError as e:
            info["error"] = e.message
    return info


# ---------------------------------------------------------------- additions

def _add(album_id: str, asset_ids: list[str], *, pet: dict | None, album_label: str, all_pets: bool) -> tuple[int, int]:
    """De-duplicate, add in batches and record what was new. Returns (added, already_there)."""
    wanted = list(dict.fromkeys(asset_ids))
    existing = client.album_asset_ids(album_id)
    todo = [a for a in wanted if a not in existing]
    added = 0
    for chunk in _chunks(todo):
        for aid in client.add_to_album(album_id, chunk):
            added += 1
            audit.record_in_current("album_added", pet_id=(pet or {}).get("id"), asset_id=aid, obj=album_id,
                                    album_name=album_label, all_pets=all_pets,
                                    pet_name=(pet or {}).get("name"))
    return added, len(wanted) - len(todo) + (len(todo) - added)


def add_for_pet(pet: dict, asset_ids: list[str]) -> tuple[int, int]:
    """Add tagged assets to the pet's album (if enabled) and the All pets album (if enabled)."""
    if not asset_ids:
        return 0, 0
    added = already = 0
    if pet.get("album_enabled"):
        aid = ensure_album(pet)
        added, already = _add(aid, asset_ids, pet=pet, album_label=album_name(pet), all_pets=False)
        maybe_set_cover(pet, aid)
    if prefs.get("all_pets_album"):
        _add(ensure_all_pets_album(), asset_ids, pet=pet, album_label=prefs.get("all_pets_album_name"), all_pets=True)
    return added, already


def after_tagging(by_pet: dict[int, list[str]]) -> None:
    """Called once per run with {pet_id: [newly tagged asset ids]}. Album problems never fail a scan."""
    for pet_id, ids in by_pet.items():
        pet = db.get_pet(pet_id)
        if not pet or not ids:
            continue
        try:
            add_for_pet(pet, ids)
        except ImmichError as e:
            log.warning("Couldn't update album for %s: %s", pet["name"], e)


def maybe_set_cover(pet: dict, album_id: str) -> None:
    if not prefs.get("album_cover"):
        return
    best = db.best_tagged_asset(pet["id"])
    if best:
        try:
            client.update_album(album_id, thumbnail_asset_id=best)
        except ImmichError as e:
            log.info("Couldn't set album cover for %s: %s", pet["name"], e)


def readd(album_id: str, actions: list[dict]) -> None:
    """Redo of album_added actions. Recreates the album if it was deleted meanwhile."""
    ids = [a["asset_id"] for a in actions]
    try:
        client.add_to_album(album_id, ids)
        return
    except ImmichNotFound:
        pass
    first = actions[0]
    if first["details"].get("all_pets"):
        new_id = ensure_all_pets_album()
    else:
        pet = db.get_pet(first["pet_id"]) if first["pet_id"] else None
        if not pet:
            raise UserError("The album and its pet were deleted")
        new_id = ensure_album(pet)
    client.add_to_album(new_id, ids)
    for a in actions:
        audit.set_undone(a["id"], False, obj=new_id)


def still_tagged_elsewhere(asset_id: str, pet_id: int | None) -> bool:
    """For the All pets album: keep the asset if another pet is still tagged on it."""
    with db.connect() as c:
        row = c.execute("SELECT 1 FROM tagged WHERE asset_id = ? AND pet_id IS NOT ?", (asset_id, pet_id)).fetchone()
    return row is not None


# ---------------------------------------------------------------- sync / rename / delete

def sync(job: Job, pet_id: int) -> dict:
    """Backfill the pet's album with every asset assigned to its Immich person."""
    pet = db.get_pet(pet_id)
    if not pet:
        raise UserError("That pet no longer exists.")
    if not pet.get("person_id"):
        raise UserError(f"{pet['name']} has no Immich person yet; tag a photo first.")
    job.update(message=f"Listing {pet['name']}'s photos…")
    ids = sorted(client.person_asset_ids(pet["person_id"]))
    job.update(total=len(ids), done=0, message=f"Syncing album for {pet['name']}…")
    with audit.Batch("album_sync", f"Synced album {album_name(pet)}") as batch:
        aid = ensure_album(pet)
        added, already = _add(aid, ids, pet=pet, album_label=album_name(pet), all_pets=False)
        if prefs.get("all_pets_album"):
            _add(ensure_all_pets_album(), ids, pet=pet, album_label=prefs.get("all_pets_album_name"), all_pets=True)
        maybe_set_cover(pet, aid)
        job.update(done=len(ids))
    return {"added": added, "already": already, "album": album_name(pet), "batch_id": batch.id}


def rename(pet: dict, new_pet_name: str) -> str | None:
    """Rename the pet's album to follow the new pet name. Returns the new album name."""
    if not pet.get("album_id"):
        return None
    new = default_name(new_pet_name) if not pet.get("album_name") else pet["album_name"].replace(pet["name"], new_pet_name)
    try:
        client.update_album(pet["album_id"], name=new)
    except ImmichNotFound:
        db.clear_pet_field(pet["id"], "album_id")
        return None
    if pet.get("album_name"):
        db.update_pet(pet["id"], album_name=new)
    return new


def delete(pet: dict) -> bool:
    """Delete the pet's album (never its photos). True if it was deleted or already gone."""
    if not pet.get("album_id"):
        return True
    try:
        client.delete_album(pet["album_id"])
    except ImmichNotFound:
        pass
    return True
