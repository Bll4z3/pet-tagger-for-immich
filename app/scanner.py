"""Scan Immich photos, classify every animal crop and tag confident matches.

Manual scan: every image *taken* on/after the "Scan from" date.
Poll scan:   every image *uploaded* after the saved cursor. Uploads whose photo
             date is before "Scan from" are counted as "Out of range" and skipped.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone

import numpy as np

from . import actions, db, features
from .config import settings
from .immich import ImmichAuthError, ImmichConnectionError, ImmichError, ImmichPermissionError, client, person_ids
from .jobs import Job, UserError
from .ml.classifier import get_classifier

log = logging.getLogger("pet_tagger.scanner")

FATAL = (ImmichConnectionError, ImmichAuthError, ImmichPermissionError)


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def get_scan_from() -> date:
    raw = db.kv_get("scan_from")
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return date(date.today().year, 1, 1)


def photo_date(asset: dict) -> date | None:
    # localDateTime is the wall-clock time the photo was taken
    for key in ("localDateTime", "fileCreatedAt"):
        dt = parse_ts(asset.get(key))
        if dt:
            return dt.date()
    return None


def new_stats(mode: str) -> dict:
    return {"mode": mode, "tagged": 0, "low_conf": 0, "other": 0, "out_of_range": 0, "already": 0,
            "scanned": 0, "no_animals": 0, "errors": 0, "started": datetime.now(timezone.utc).isoformat(),
            "finished": None, "state": "running"}


def process_asset(asset: dict, clf, pets: dict[int, dict], stats: dict, tagged_assets: list[str]) -> None:
    asset_id = asset["id"]
    det, embs = features.analyze(asset_id)
    if not embs:
        stats["no_animals"] += 1
        return
    probs = clf.predict(np.stack(embs))
    existing = person_ids(asset)

    # best pet per crop, strongest first; a pet can only appear once per photo
    picks = []
    for i, row in enumerate(probs):
        j = int(np.argmax(row))
        picks.append((float(row[j]), clf.pet_ids[j], det["boxes"][i]["box"]))
    picks.sort(key=lambda t: t[0], reverse=True)
    seen: set[int] = set()

    for score, pet_id, box in picks:
        pet = pets.get(pet_id)
        if pet is None or score < settings.low_conf_threshold or pet_id in seen:
            stats["other"] += 1
            continue
        seen.add(pet_id)
        if (pet.get("person_id") and pet["person_id"] in existing) or db.is_tagged(asset_id, pet_id):
            stats["already"] += 1
            continue
        if score >= settings.threshold:
            actions.tag_box(pet, asset_id, det, box, score)
            stats["tagged"] += 1
            tagged_assets.append(asset_id)
        else:
            db.add_low_conf(asset_id, box, pet_id, score)
            stats["low_conf"] += 1


def run_scan(job: Job, mode: str = "manual") -> dict:
    clf = get_classifier()
    if clf.empty:
        raise UserError("Add reference photos to at least one pet before scanning.")
    pets = {p["id"]: p for p in db.list_pets()}
    scan_from = get_scan_from()
    scan_from_dt = datetime.combine(scan_from, time.min, tzinfo=timezone.utc)
    started_at = datetime.now(timezone.utc)

    cursor = parse_ts(db.kv_get("poll_cursor"))
    if mode == "poll":
        if cursor is None:
            cursor = started_at
            db.kv_set("poll_cursor", started_at.isoformat())
        query = {"created_after": cursor}
    else:
        query = {"taken_after": scan_from_dt}

    job.update(message="Loading models…")
    from .ml.detector import detector
    from .ml.embedder import embedder
    detector.load()
    embedder.load()

    job.update(message="Counting photos…")
    total = client.count_assets(**query)
    job.update(total=total, done=0, message="Scanning…")

    stats = new_stats(mode)
    tagged_assets: list[str] = []
    max_created = cursor
    try:
        for asset in client.iter_assets(**query, with_people=True):
            job.check_cancel()
            stats["scanned"] += 1
            created = parse_ts(asset.get("createdAt"))
            if created and (max_created is None or created > max_created):
                max_created = created
            pdate = photo_date(asset)
            if pdate and pdate < scan_from:
                stats["out_of_range"] += 1
            else:
                try:
                    process_asset(asset, clf, pets, stats, tagged_assets)
                except FATAL:
                    raise
                except ImmichError as e:
                    stats["errors"] += 1
                    log.warning("Asset %s: %s", asset.get("id"), e)
                except (OSError, ValueError) as e:  # unreadable image etc.
                    stats["errors"] += 1
                    log.warning("Asset %s: %s", asset.get("id"), e)
            job.update(done=stats["scanned"],
                       message=f"{stats['scanned']} photos · {stats['tagged']} tagged · {stats['low_conf']} low conf.")
            if stats["scanned"] % 10 == 0:
                db.kv_set("last_scan", stats)
        stats["state"] = "cancelled" if job.cancelled else "done"
    except BaseException:
        stats["state"] = "cancelled" if job.cancelled else "error"
        raise
    finally:
        actions.apply_review_tag(tagged_assets)
        stats["finished"] = datetime.now(timezone.utc).isoformat()
        db.kv_set("last_scan", stats)

    # Only move the cursor after a complete pass, so nothing is ever skipped.
    if stats["state"] == "done":
        new_cursor = max_created if mode == "poll" else started_at
        if new_cursor and (cursor is None or new_cursor > cursor):
            db.kv_set("poll_cursor", new_cursor.isoformat())
    return stats
