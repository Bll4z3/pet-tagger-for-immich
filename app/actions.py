"""Operations shared by scans, suggestions and the API: tagging, adding refs.

Every change made in Immich (or to training data) is recorded in the audit log
batch that is active on the current thread (see audit.Batch), so it can be undone.
"""

from __future__ import annotations

import logging
import threading

from . import audit, db, features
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
    audit.record_in_current("person_created", pet_id=pet["id"], obj=person["id"], pet_name=pet["name"])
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


def tag_box(pet: dict, asset_id: str, det: dict, box: list[float], score: float | None,
            media: str = "image", **extra) -> None:
    """Create an Immich face box over the animal, assign it to the pet's person, and record it."""
    person_id = ensure_person(pet)
    px = features.box_to_pixels(det, box)
    face_id = client.create_face(asset_id=asset_id, person_id=person_id, **px)
    db.record_tag(asset_id, pet["id"], box, score)
    audit.record_in_current("face_created", pet_id=pet["id"], asset_id=asset_id, obj=face_id, confidence=score,
                            box=box, image_width=det["width"], image_height=det["height"],
                            person_id=person_id, pet_name=pet["name"], media=media, **extra)
    _ensure_person_thumbnail(person_id, asset_id)


def apply_review_tag(asset_ids: list[str]) -> None:
    """Optional TAG_NAME tag; only assets that didn't already have it are recorded (and undone)."""
    if not settings.tag_name or not asset_ids:
        return
    try:
        tag_id = client.ensure_tag(settings.tag_name)
        for aid in client.tag_assets(tag_id, sorted(set(asset_ids))):
            audit.record_in_current("tag_added", asset_id=aid, obj=tag_id, tag_name=settings.tag_name)
    except ImmichError as e:
        log.warning("Couldn't apply review tag %r: %s", settings.tag_name, e)


def _pick_box(det: dict, box: list[float] | None) -> list[float]:
    if box:
        return [float(v) for v in box]
    if det["boxes"]:
        return det["boxes"][0]["box"]
    return [0.0, 0.0, 1.0, 1.0]


def add_sample_recorded(pet_id: int | None, kind: str, asset_id: str, box: list[float],
                        frame: int | None = None, pet_name: str | None = None) -> int | None:
    key = f"{asset_id}@{frame}" if frame is not None else asset_id
    emb = features.embed_boxes(key, [box])[0]
    sid = db.add_sample(pet_id, kind, asset_id, box, emb, frame=frame)
    if sid:
        audit.record_in_current("ref_added" if kind == "ref" else "negative_added", pet_id=pet_id,
                                asset_id=asset_id, obj=str(sid), box=box, frame=frame, pet_name=pet_name,
                                per_pet=kind == "neg" and pet_id is not None)
    return sid


def add_samples(job: Job, pet_id: int | None, kind: str, items: list[dict]) -> dict:
    """items: [{asset_id, box?, frame?}] → refs for pet_id (kind='ref') or global negatives (kind='neg')."""
    pet = db.get_pet(pet_id) if pet_id else None
    if kind == "ref" and not pet:
        raise UserError("That pet no longer exists.")
    label = f"Added refs to {pet['name']}" if kind == "ref" else "Added to Not my pets"
    added = 0
    job.update(total=len(items), message="Adding…")
    with audit.Batch("manual", label) as batch:
        for i, it in enumerate(items):
            job.check_cancel()
            frame = it.get("frame")
            box = it.get("box")
            if not box:
                box = _pick_box(features.detect(features.frame_key(it["asset_id"], frame)), None)
            if add_sample_recorded(pet_id if kind == "ref" else None, kind, it["asset_id"], [float(v) for v in box],
                                   frame=frame, pet_name=(pet or {}).get("name")):
                added += 1
            job.update(done=i + 1)
    return {"added": added, "batch_id": batch.id}


def tag_items(job: Job, pet_id: int, items: list[dict]) -> dict:
    """Manually tag selected photos (from a suggestion grid) as pet_id."""
    pet = db.get_pet(pet_id)
    if not pet:
        raise UserError("That pet no longer exists.")
    tagged = already = 0
    done_assets = []
    job.update(total=len(items), message=f"Tagging {pet['name']}…")
    with audit.Batch("manual", f"Tagged {pet['name']} by hand") as batch:
        person_id = ensure_person(pet)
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
        after_tagging(done_assets, {pet["id"]: done_assets})
    return {"tagged": tagged, "already": already, "batch_id": batch.id}


def after_tagging(asset_ids: list[str], by_pet: dict[int, list[str]]) -> None:
    """Follow-up work once a run has tagged assets: review tag, then auto albums."""
    from . import albums

    apply_review_tag(asset_ids)
    albums.after_tagging(by_pet)


def resolve_low_conf(job: Job, ids: list[int], action: str, pet_id: int | None) -> dict:
    """action: 'pet' (tag as pet_id + keep as ref), 'negative' (Not a pet / not mine), 'dismiss'."""
    rows = db.get_low_conf(ids)
    pet = db.get_pet(pet_id) if pet_id else None
    if action == "pet" and not pet:
        raise UserError("Pick which pet this is.")
    job.update(total=len(rows), message="Saving review…")
    tagged_assets = []
    label = f"Review: confirmed {pet['name']}" if action == "pet" else "Review: not a pet"
    with audit.Batch("review", label) as batch:
        for i, r in enumerate(rows):
            job.check_cancel()
            frame = r.get("frame")
            if action == "pet":
                asset = client.get_asset(r["asset_id"])
                if ensure_person(pet) not in person_ids(asset):
                    tag_review_item(pet, r)
                    tagged_assets.append(r["asset_id"])
                add_sample_recorded(pet["id"], "ref", r["asset_id"], r["box"], frame=frame, pet_name=pet["name"])
            elif action == "negative":
                add_sample_recorded(None, "neg", r["asset_id"], r["box"], frame=frame)
            db.delete_low_conf([r["id"]])
            job.update(done=i + 1)
        if pet:
            after_tagging(tagged_assets, {pet["id"]: tagged_assets})
    return {"resolved": len(rows), "tagged": len(tagged_assets), "batch_id": batch.id}


def tag_review_item(pet: dict, row: dict) -> None:
    """Tag a confirmed low-confidence match. Videos get a face box only if the pet is in the preview."""
    if row.get("media") == "video":
        from . import video
        from .ml.classifier import get_classifier

        info = {"best": row["score"], "hits": row.get("hits") or 1, "frame": row.get("frame"), "t": None,
                "box": row["box"]}
        video.tag_video(pet, row["asset_id"], info, row.get("frames_total") or 1, get_classifier())
        return
    tag_box(pet, row["asset_id"], features.detect(row["asset_id"]), row["box"], row["score"])
