"""Suggestion jobs: Find references, Find candidates, Import from Immich."""

from __future__ import annotations

import logging
import random
import re
from datetime import datetime

import numpy as np

from . import db, features
from .config import settings
from .immich import ImmichError, client, person_ids
from .jobs import Job, UserError
from .ml.classifier import get_classifier, similarity_score
from .ml.embedder import embedder

log = logging.getLogger("pet_tagger.suggest")

MAX_RESULTS = 60
MAX_POOL = 400
IMPORT_REFS = 20

SPECIES = ["cat", "kitten", "dog", "puppy", "rabbit", "bunny", "bird", "parrot", "budgie", "hamster",
           "guinea pig", "horse", "pony", "ferret", "rat", "mouse", "tortoise", "turtle", "lizard",
           "snake", "chicken", "duck", "goat", "sheep", "cow", "pig", "fish"]


def _smart(pool: dict[str, dict], **kw) -> bool:
    try:
        for a in client.smart_search(**kw):
            pool.setdefault(a["id"], a)
        return True
    except ImmichError as e:
        log.info("Smart search %s failed: %s", kw, e)
        return False


def _fallback_recent(pool: dict[str, dict], limit: int = 300) -> None:
    for i, a in enumerate(client.iter_assets(newest_first=True, with_people=False, page_size=250)):
        pool.setdefault(a["id"], a)
        if i + 1 >= limit:
            break


def _species_words(texts: list[str]) -> list[str]:
    found = []
    for t in texts:
        for s in SPECIES:
            if re.search(rf"\b{s}s?\b", t.lower()) and s not in found:
                found.append(s)
    return found


def _card(asset: dict, box: list[float], score: float, n_boxes: int) -> dict:
    return {"asset_id": asset["id"], "box": box, "score": round(float(score), 4), "animals": n_boxes,
            "date": asset.get("localDateTime") or asset.get("fileCreatedAt")}


def _person_asset_ids(person_id: str | None) -> set[str]:
    if not person_id:
        return set()
    try:
        return {a["id"] for a in client.iter_assets(person_id=person_id, with_people=False, page_size=1000)}
    except ImmichError as e:
        log.info("Couldn't list assets for person %s: %s", person_id, e)
        return set()


def _load_models(job: Job) -> None:
    job.update(message="Loading models…")
    from .ml.detector import detector

    detector.load()
    embedder.load()


# ---------------------------------------------------------------- find references

def find_references(job: Job, pet_id: int) -> dict:
    pet = db.get_pet(pet_id)
    if not pet:
        raise UserError("That pet no longer exists.")
    _load_models(job)
    clf = get_classifier()
    has_model = clf.has_pet(pet_id)
    text = (pet["description"] or "").strip() or "a pet animal"
    text_vec = embedder.embed_texts([f"a photo of a {text}"])[0]

    job.update(message="Searching Immich…")
    pool: dict[str, dict] = {}
    ok = _smart(pool, query=text, size=250)
    refs = db.list_samples("ref", pet_id)
    for r in random.sample(refs, min(5, len(refs))):
        ok = _smart(pool, query_asset_id=r["asset_id"], size=100) or ok
    if not ok:
        job.update(message="Smart search unavailable, checking recent photos…")
        _fallback_recent(pool)

    exclude = db.sample_asset_ids(pet_id) | _person_asset_ids(pet.get("person_id"))
    candidates = [a for a in pool.values() if a["id"] not in exclude][:MAX_POOL]
    job.update(total=len(candidates), done=0, message="Checking photos…")

    cards = []
    for i, asset in enumerate(candidates):
        job.check_cancel()
        try:
            det, embs = features.analyze(asset["id"])
        except (ImmichError, OSError, ValueError) as e:
            log.info("Skip %s: %s", asset["id"], e)
            continue
        finally:
            job.update(done=i + 1)
        if not embs:
            continue
        X = np.stack(embs)
        scores = clf.pet_scores(X, pet_id) if has_model else similarity_score(X @ text_vec, 0.24, 50.0)
        k = int(np.argmax(scores))
        if scores[k] >= 0.15:
            cards.append(_card(asset, det["boxes"][k]["box"], scores[k], len(embs)))

    cards.sort(key=lambda c: c["score"], reverse=True)
    return {"mode": "refs", "pet_id": pet_id, "pet_name": pet["name"], "items": cards[:MAX_RESULTS],
            "checked": len(candidates)}


# ---------------------------------------------------------------- find candidates (negatives)

def find_candidates(job: Job) -> dict:
    _load_models(job)
    clf = get_classifier()
    pets = db.list_pets()
    words = _species_words([p["description"] for p in pets]) or ["cat", "dog"]

    job.update(message="Searching Immich…")
    pool: dict[str, dict] = {}
    ok = False
    for w in words[:4]:
        ok = _smart(pool, query=f"a photo of a {w}", size=200) or ok
    ok = _smart(pool, query="an animal", size=150) or ok
    if not ok:
        job.update(message="Smart search unavailable, checking recent photos…")
        _fallback_recent(pool)

    exclude = db.all_sample_asset_ids()
    with db.connect() as c:
        exclude |= {r[0] for r in c.execute("SELECT asset_id FROM tagged")}
    my_people = {p["person_id"] for p in pets if p.get("person_id")}
    candidates = [a for a in pool.values()
                  if a["id"] not in exclude and not (person_ids(a) & my_people)][:MAX_POOL]
    job.update(total=len(candidates), done=0, message="Checking photos…")

    cards = []
    for i, asset in enumerate(candidates):
        job.check_cancel()
        try:
            det, embs = features.analyze(asset["id"])
        except (ImmichError, OSError, ValueError) as e:
            log.info("Skip %s: %s", asset["id"], e)
            continue
        finally:
            job.update(done=i + 1)
        if not embs:
            continue
        X = np.stack(embs)
        mine = clf.predict(X).max(axis=1) if not clf.empty else np.zeros(len(embs))
        k = int(np.argmin(mine))
        if mine[k] < settings.low_conf_threshold:
            cards.append(_card(asset, det["boxes"][k]["box"], 1.0 - mine[k], len(embs)))

    cards.sort(key=lambda c: c["score"], reverse=True)
    return {"mode": "candidates", "items": cards[:MAX_RESULTS], "checked": len(candidates)}


# ---------------------------------------------------------------- import from Immich

def _slot_order(n: int, slots: int) -> list[list[int]]:
    """Split range(n) into `slots` equal spans; each span lists its indices centre-outwards."""
    out = []
    for k in range(min(slots, n)):
        lo, hi = int(k * n / slots), max(int(k * n / slots) + 1, int((k + 1) * n / slots))
        mid = (lo + hi - 1) // 2
        span = sorted(range(lo, hi), key=lambda i: abs(i - mid))
        out.append(span)
    return out


def _face_box(asset_id: str, person_id: str) -> list[float] | None:
    try:
        for f in client.list_faces(asset_id):
            if (f.get("person") or {}).get("id") == person_id and f.get("imageWidth") and f.get("imageHeight"):
                W, H = f["imageWidth"], f["imageHeight"]
                return [f["boundingBoxX1"] / W, f["boundingBoxY1"] / H, f["boundingBoxX2"] / W, f["boundingBoxY2"] / H]
    except ImmichError as e:
        log.info("Faces for %s unavailable: %s", asset_id, e)
    return None


def _choose_box(asset_id: str, det: dict, person_id: str) -> list[float] | None:
    boxes = [b["box"] for b in det["boxes"]]
    if len(boxes) == 1:
        return boxes[0]
    face = _face_box(asset_id, person_id)
    if face is None:
        return None
    if not boxes:
        return face  # YOLO missed it but Immich has a box for this person
    best = max(boxes, key=lambda b: features.iou(b, face))
    return best if features.iou(best, face) > 0.2 else None


def import_person(job: Job, person_id: str) -> dict:
    if any(p.get("person_id") == person_id for p in db.list_pets()):
        raise UserError("That Immich person is already one of your pets.")
    person = client.get_person(person_id)
    name = (person.get("name") or "").strip() or "Unnamed pet"
    _load_models(job)

    job.update(message=f"Listing {name}'s photos…")
    assets = list(client.iter_assets(person_id=person_id, with_people=True, page_size=1000))
    if not assets:
        raise UserError(f"{name} has no photos in Immich.")
    single = [a for a in assets if len(person_ids(a)) <= 1] or assets
    single.sort(key=lambda a: a.get("fileCreatedAt") or "")

    pet_id = db.create_pet(name, "", person_id)
    pet_dir = {"id": pet_id, "name": name}
    slots = _slot_order(len(single), IMPORT_REFS)
    job.update(total=len(slots), done=0, message=f"Picking reference photos for {name}…")
    added = 0
    for k, span in enumerate(slots):
        for idx in span[:6]:
            job.check_cancel()
            asset = single[idx]
            try:
                det = features.detect(asset["id"])
                box = _choose_box(asset["id"], det, person_id)
                if box is None:
                    continue
                emb = features.embed_boxes(asset["id"], [box])[0]
            except (ImmichError, OSError, ValueError) as e:
                log.info("Skip %s: %s", asset["id"], e)
                continue
            if db.add_sample(pet_id, "ref", asset["id"], box, emb):
                added += 1
                break
        job.update(done=k + 1, message=f"{added} refs for {name}")
    return {"pet_id": pet_dir["id"], "name": name, "added": added, "photos": len(assets),
            "finished": datetime.now().isoformat()}
