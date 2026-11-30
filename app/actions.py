"""Small operations shared by scans, suggestions and the API: tagging, adding refs."""

from __future__ import annotations

import logging
import threading

from . import db, features
from .config import settings
from .immich import ImmichError, ImmichNotFound, client, person_ids
from .jobs import Job, UserError

log = logging.getLogger("pet_tagger.actions")

_thumb_checked: set[str] = set()
_thumb_lock = threading.Lock()


def ensure_person(pet: dict) -> str:
    """Return the pet's Immich person id, creating the person if it's missing."""
    pid = pet.get("person_id")
    if pid:
        try:
            client.get_person(pid)
            return pid
        except ImmichNotFound:
            log.warning("Immich person %s for pet %s is gone, creating a new one", pid, pet["name"])
    person = client.create_person(pet["name"])
    db.update_pet(pet["id"], person_id=person["id"])
    pet["person_id"] = person["id"]
    return person["id"]


def _ensure_person_thumbnail(person_id: str, asset_id: str) -> None:
    """New people have no avatar until a feature face is set; use the first tagged photo."""
    with _thumb_lock:
        if person_id in _thumb_checked:
            return
        _thumb_checked.add(person_id)
    try:
        person = client.get_person(person_id)
        if not person.get("thumbnailPath"):
            client.update_person(person_id, feature_face_asset_id=asset_id)
    except ImmichError as e:
        log.info("Couldn't set thumbnail for person %s: %s", person_id, e)


def tag_box(pet: dict, asset_id: str, det: dict, box: list[float], score: float | None) -> None:
    """Create an Immich face box over the animal and assign it to the pet's person."""
    person_id = ensure_person(pet)
    px = features.box_to_pixels(det, box)
    client.create_face(asset_id=asset_id, person_id=person_id, **px)
    db.record_tag(asset_id, pet["id"], box, score)
    _ensure_person_thumbnail(person_id, asset_id)


def apply_review_tag(asset_ids: list[str]) -> None:
    if not settings.tag_name or not asset_ids:
        return
    try:
        tag_id = client.ensure_tag(settings.tag_name)
        client.tag_assets(tag_id, sorted(set(asset_ids)))
    except ImmichError as e:
        log.warning("Couldn't apply review tag %r: %s", settings.tag_name, e)


def _pick_box(det: dict, box: list[float] | None) -> list[float]:
    if box:
        return [float(v) for v in box]
    if det["boxes"]:
        return det["boxes"][0]["box"]
    return [0.0, 0.0, 1.0, 1.0]


def add_samples(job: Job, pet_id: int | None, kind: str, items: list[dict]) -> dict:
    """items: [{asset_id, box?}] → refs for pet_id (kind='ref') or negatives (kind='neg')."""
    if kind == "ref" and not db.get_pet(pet_id):
        raise UserError("That pet no longer exists.")
    added = 0
    job.update(total=len(items), message="Adding…")
    for i, it in enumerate(items):
        job.check_cancel()
        det = features.detect(it["asset_id"])
        box = _pick_box(det, it.get("box"))
        emb = features.embed_boxes(it["asset_id"], [box])[0]
        if db.add_sample(pet_id if kind == "ref" else None, kind, it["asset_id"], box, emb):
            added += 1
        job.update(done=i + 1)
    return {"added": added}


def tag_items(job: Job, pet_id: int, items: list[dict]) -> dict:
    """Manually tag selected photos (from a suggestion grid) as pet_id."""
    pet = db.get_pet(pet_id)
    if not pet:
        raise UserError("That pet no longer exists.")
    person_id = ensure_person(pet)
    tagged = already = 0
    done_assets = []
    job.update(total=len(items), message=f"Tagging {pet['name']}…")
    for i, it in enumerate(items):
        job.check_cancel()
        asset = client.get_asset(it["asset_id"])
        if person_id in person_ids(asset):
            already += 1
        else:
            det = features.detect(it["asset_id"])
            tag_box(pet, it["asset_id"], det, _pick_box(det, it.get("box")), it.get("score"))
            tagged += 1
            done_assets.append(it["asset_id"])
        job.update(done=i + 1)
    apply_review_tag(done_assets)
    return {"tagged": tagged, "already": already}


def resolve_low_conf(job: Job, ids: list[int], action: str, pet_id: int | None) -> dict:
    """action: 'pet' (tag as pet_id + keep as ref), 'negative' (Not a pet / not mine), 'dismiss'."""
    rows = db.get_low_conf(ids)
    pet = db.get_pet(pet_id) if pet_id else None
    if action == "pet" and not pet:
        raise UserError("Pick which pet this is.")
    job.update(total=len(rows), message="Saving review…")
    tagged_assets = []
    for i, r in enumerate(rows):
        job.check_cancel()
        if action in ("pet", "negative"):
            emb = features.embed_boxes(r["asset_id"], [r["box"]])[0]
            if action == "pet":
                asset = client.get_asset(r["asset_id"])
                if ensure_person(pet) not in person_ids(asset):
                    tag_box(pet, r["asset_id"], features.detect(r["asset_id"]), r["box"], r["score"])
                    tagged_assets.append(r["asset_id"])
                db.add_sample(pet["id"], "ref", r["asset_id"], r["box"], emb)
            else:
                db.add_sample(None, "neg", r["asset_id"], r["box"], emb)
        db.delete_low_conf([r["id"]])
        job.update(done=i + 1)
    apply_review_tag(tagged_assets)
    return {"resolved": len(rows)}
