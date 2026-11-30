"""Scan Immich photos, classify every animal crop and tag confident matches.

Manual scan: every image *taken* on/after the "Scan from" date.
Poll scan:   every image *uploaded* after the saved cursor. Uploads whose photo
             date is before "Scan from" are counted as "Out of range" and skipped.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone

import numpy as np

from . import actions, audit, db, features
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
            "finished": None, "state": "running",
            "videos_total": 0, "videos_checked": 0, "videos_tagged": 0, "videos_low": 0, "photos_total": None}


def process_asset(asset: dict, clf, pets: dict[int, dict], stats: dict, tagged: dict[int, list[str]]) -> None:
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
        if audit.is_blocked(asset_id, pet_id):
            stats["other"] += 1  # you undid this tag before: never re-tag it
            continue
        if (pet.get("person_id") and pet["person_id"] in existing) or db.is_tagged(asset_id, pet_id):
            stats["already"] += 1
            continue
        if score >= settings.threshold:
            actions.tag_box(pet, asset_id, det, box, score)
            stats["tagged"] += 1
            tagged.setdefault(pet_id, []).append(asset_id)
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
    job.update(total=total, done=0, message="Scanning photos…")

    stats = new_stats(mode)
    stats["photos_total"] = total
    tagged: dict[int, list[str]] = {}
    max_created = cursor
    label = "Auto-scan of new uploads" if mode == "poll" else f"Scan from {scan_from:%d/%m/%Y}"
    batch = audit.Batch("poller" if mode == "poll" else "scan", label)
    batch.__enter__()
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
                    process_asset(asset, clf, pets, stats, tagged)
                except FATAL:
                    raise
                except ImmichError as e:
                    stats["errors"] += 1
                    log.warning("Asset %s: %s", asset.get("id"), e)
                except (OSError, ValueError) as e:  # unreadable image etc.
                    stats["errors"] += 1
                    log.warning("Asset %s: %s", asset.get("id"), e)
            job.update(done=stats["scanned"], message=_progress(stats))
            if stats["scanned"] % 10 == 0:
                db.kv_set("last_scan", stats)
        # Videos are slow: always after the photos.
        if settings.include_videos and not job.cancelled:
            created = _scan_videos(job, query, scan_from, clf, pets, stats, tagged)
            if created and (max_created is None or created > max_created):
                max_created = created
        stats["state"] = "cancelled" if job.cancelled else "done"
    except BaseException:
        stats["state"] = "cancelled" if job.cancelled else "error"
        raise
    finally:
        all_tagged = sorted({a for ids in tagged.values() for a in ids})
        try:
            actions.after_tagging(all_tagged, tagged)
        finally:
            batch.__exit__(None, None, None)
        stats["finished"] = datetime.now(timezone.utc).isoformat()
        stats["batch_id"] = batch.id if all_tagged else None  # empty batches are deleted
        db.kv_set("last_scan", stats)

    # Only move the cursor after a complete pass, so nothing is ever skipped.
    if stats["state"] == "done":
        new_cursor = max_created if mode == "poll" else started_at
        if new_cursor and (cursor is None or new_cursor > cursor):
            db.kv_set("poll_cursor", new_cursor.isoformat())
    return stats


def _progress(stats: dict) -> str:
    photos = f"Photos {stats['scanned']}" + (f"/{stats['photos_total']}" if stats.get("photos_total") else "")
    bits = [photos, f"{stats['tagged']} tagged", f"{stats['low_conf']} low conf."]
    if stats.get("videos_total"):
        bits.insert(1, f"Videos {stats['videos_checked']}/{stats['videos_total']}")
    return " · ".join(bits)


def process_video(asset: dict, extracted: dict, clf, pets: dict[int, dict], stats: dict,
                  tagged: dict[int, list[str]]) -> None:
    from . import video

    asset_id = asset["id"]
    result = video.analyze(extracted, clf)
    stats["videos_checked"] += 1
    existing = person_ids(asset)
    for pet_id, info in sorted(result["pets"].items(), key=lambda kv: -kv[1]["best"]):
        pet = pets.get(pet_id)
        if pet is None:
            continue
        if audit.is_blocked(asset_id, pet_id):
            stats["other"] += 1
            continue
        if (pet.get("person_id") and pet["person_id"] in existing) or db.is_tagged(asset_id, pet_id):
            stats["already"] += 1
            continue
        verdict = video.decide(info, result["frames_total"])
        if verdict == "tag":
            video.tag_video(pet, asset_id, info, result["frames_total"], clf)
            stats["tagged"] += 1
            stats["videos_tagged"] += 1
            tagged.setdefault(pet_id, []).append(asset_id)
        elif verdict == "low":
            db.add_low_conf(asset_id, info["box"] or [0, 0, 1, 1], pet_id, info["best"], frame=info["frame"],
                            hits=info["hits"], frames_total=result["frames_total"], media="video")
            stats["low_conf"] += 1
            stats["videos_low"] += 1
        else:
            stats["other"] += 1


def _scan_videos(job: Job, query: dict, scan_from, clf, pets, stats, tagged) -> datetime | None:
    """Sample frames in VIDEO_WORKERS threads (download + ffmpeg), classify in this thread."""
    from concurrent.futures import ThreadPoolExecutor

    from . import video

    try:
        video.ffmpeg_exe()
    except UserError as e:
        log.warning("%s", e)
        stats["video_error"] = str(e)
        return None
    max_created = None
    todo = []
    for asset in client.iter_assets(**query, media="VIDEO", with_people=True):
        created = parse_ts(asset.get("createdAt"))
        if created and (max_created is None or created > max_created):
            max_created = created
        pdate = photo_date(asset)
        if pdate and pdate < scan_from:
            stats["out_of_range"] += 1
            continue
        todo.append(asset)
    stats["videos_total"] = len(todo)
    job.update(message=_progress(stats))
    if not todo:
        return max_created
    window = max(2, settings.video_workers * 2)
    with ThreadPoolExecutor(max_workers=settings.video_workers, thread_name_prefix="video") as pool:
        futures = [pool.submit(video.extract, a) for a in todo[:window]]
        nxt = window
        for i, asset in enumerate(todo):
            job.check_cancel()
            fut = futures[i]
            try:
                extracted = fut.result()
                process_video(asset, extracted, clf, pets, stats, tagged)
            except FATAL:
                raise
            except (ImmichError, OSError, ValueError, UserError) as e:
                stats["errors"] += 1
                log.warning("Video %s: %s", asset.get("id"), e)
            finally:
                if nxt < len(todo):
                    futures.append(pool.submit(video.extract, todo[nxt]))
                    nxt += 1
            job.update(message=_progress(stats))
            db.kv_set("last_scan", stats)
    return max_created
