"""Video support: sample frames, find pets in them, combine per pet, and tag.

Frames
- The video is streamed from Immich (playback stream = transcoded file if Immich made one,
  otherwise the original) into /data/tmp, VIDEO_FRAMES frames are pulled out with ffmpeg,
  evenly spread between 5% and 95% of the duration, and the temp file is deleted at once.
  Only small JPEG frames are kept (/data/frames/<asset>/<i>.jpg) for the review cards,
  hover previews and "use this frame as ref".
- Videos longer than VIDEO_MAX_DURATION_MIN only use Immich's preview thumbnail.
- Results are cached per asset id + checksum, so a video is never processed twice.

Combining
- A frame is a "hit" for a pet when one of its animals is classified as that pet with at
  least LOW_CONF_THRESHOLD. Tag when hits >= VIDEO_MIN_HITS and the best frame scores
  >= THRESHOLD; otherwise >= LOW_CONF_THRESHOLD goes to the review queue.

Tagging (checked against Immich's API and source)
- Immich accepts face boxes on video assets (POST /faces has no asset-type check, and
  Immich itself detects faces on a video's preview frame). Face coordinates are relative
  to the preview thumbnail, so a box is only placed when the pet is visible in the preview.
- Otherwise the video gets the tag "Pets/<name>" (needs tag.create + tag.asset).
- Either way it goes into the pet's auto album, and every change is audited.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from pathlib import Path

import numpy as np
from PIL import Image

from . import audit, db, features
from .config import settings
from .immich import ImmichError, client
from .jobs import UserError

log = logging.getLogger("pet_tagger.video")

EDGE = 0.05  # skip the first and last 5%


# ---------------------------------------------------------------- ffmpeg

_ffmpeg: str | None = None


def ffmpeg_exe() -> str:
    global _ffmpeg
    if _ffmpeg:
        return _ffmpeg
    exe = settings.ffmpeg_path or shutil.which("ffmpeg")
    if not exe:
        try:  # optional pip package with a bundled binary (handy outside Docker)
            import imageio_ffmpeg

            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = None
    if not exe:
        raise UserError("ffmpeg is not installed, so videos can't be scanned (set INCLUDE_VIDEOS=false to skip them).")
    _ffmpeg = exe
    return exe


def parse_duration_ms(value) -> int | None:
    """Immich 3.x sends milliseconds (int); older servers send 'H:MM:SS.ffffff'."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$", str(value).strip())
    if not m:
        try:
            return int(float(value))
        except ValueError:
            return None
    h, mi, se = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return int(round((h * 3600 + mi * 60 + se) * 1000))


def sample_times(duration_s: float, n: int) -> list[float]:
    """n timestamps evenly spread through the middle 90% of the video."""
    span = duration_s * (1 - 2 * EDGE)
    return [round(duration_s * EDGE + span * (i + 0.5) / n, 3) for i in range(n)]


def probe_duration_s(path: Path) -> float | None:
    """Read the duration from ffmpeg's header output (no ffprobe needed)."""
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def grab_frame(src: Path, t: float, dest: Path) -> tuple[int, int] | None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(src),
           "-frames:v", "1", "-vf", "scale='min(1440,iw)':-2", "-q:v", "3", "-y", str(dest)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        log.info("ffmpeg couldn't grab frame at %.2fs from %s: %s", t, src.name, r.stderr.strip()[:200])
        return None
    with Image.open(dest) as im:
        return im.size


# ---------------------------------------------------------------- cache

def cached(asset_id: str, checksum: str) -> dict | None:
    with db.connect() as c:
        row = c.execute("SELECT * FROM video_results WHERE asset_id = ?", (asset_id,)).fetchone()
    if not row or row["checksum"] != checksum:
        return None
    frames = json.loads(row["frames"])
    if any(not features.frame_path(asset_id, f["i"]).exists() for f in frames):
        return None
    return {"asset_id": asset_id, "duration_ms": row["duration_ms"], "frames": frames}


def _forget(asset_id: str) -> None:
    """Drop stale frames and caches (the video changed)."""
    shutil.rmtree(settings.frames_dir / asset_id, ignore_errors=True)
    with db.connect() as c:
        c.execute("DELETE FROM detections WHERE asset_id LIKE ?", (f"{asset_id}@%",))
        c.execute("DELETE FROM embeddings WHERE asset_id LIKE ?", (f"{asset_id}@%",))
        c.execute("DELETE FROM video_results WHERE asset_id = ?", (asset_id,))


def get_info(asset_id: str) -> dict | None:
    with db.connect() as c:
        row = c.execute("SELECT * FROM video_results WHERE asset_id = ?", (asset_id,)).fetchone()
    if not row:
        return None
    return {"asset_id": asset_id, "duration_ms": row["duration_ms"], "frames": json.loads(row["frames"])}


# ---------------------------------------------------------------- sampling (runs in VIDEO_WORKERS threads)

def extract(asset: dict) -> dict:
    """Frames for a video asset: from cache, or download + ffmpeg. Never keeps the video file."""
    asset_id = asset["id"]
    checksum = asset.get("checksum") or ""
    hit = cached(asset_id, checksum)
    if hit:
        return hit
    _forget(asset_id)
    duration_ms = parse_duration_ms(asset.get("duration"))
    frames: list[dict] = []
    too_long = duration_ms is not None and duration_ms > settings.video_max_duration_min * 60_000
    if not too_long:
        tmp = settings.tmp_dir / f"{asset_id}.video"
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            client.download_video(asset_id, tmp, max_bytes=settings.video_max_mb << 20 if settings.video_max_mb > 0 else None)
            dur_s = duration_ms / 1000 if duration_ms else probe_duration_s(tmp)
            if dur_s:
                duration_ms = duration_ms or int(dur_s * 1000)
                if duration_ms > settings.video_max_duration_min * 60_000:
                    too_long = True
                else:
                    for i, t in enumerate(sample_times(dur_s, settings.video_frames)):
                        size = grab_frame(tmp, t, features.frame_path(asset_id, i))
                        if size:
                            frames.append({"i": i, "t": t, "w": size[0], "h": size[1]})
        finally:
            tmp.unlink(missing_ok=True)
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO video_results(asset_id, checksum, duration_ms, frames, processed_at) "
                  "VALUES (?, ?, ?, ?, ?)", (asset_id, checksum, duration_ms, json.dumps(frames), time.time()))
    return {"asset_id": asset_id, "duration_ms": duration_ms, "frames": frames, "too_long": too_long}


# ---------------------------------------------------------------- analysis (ML, job thread)

def analyze(extracted: dict, clf) -> dict:
    """Combine per-frame classification per pet.

    Returns {frames_total, preview_only, pets: {pet_id: {hits, best, frame, t, box}}}."""
    asset_id = extracted["asset_id"]
    frames = extracted["frames"]
    keys = [(f["i"], f["t"], features.frame_key(asset_id, f["i"])) for f in frames] or [(None, None, asset_id)]
    pets: dict[int, dict] = {}
    for idx, t, key in keys:
        det, embs = features.analyze(key)
        if not embs:
            continue
        probs = clf.predict(np.stack(embs))
        seen_here: set[int] = set()
        for row_i, row in enumerate(probs):
            j = int(np.argmax(row))
            pid, score = clf.pet_ids[j], float(row[j])
            if score < settings.low_conf_threshold:
                continue
            p = pets.setdefault(pid, {"hits": 0, "best": 0.0, "frame": None, "t": None, "box": None})
            if pid not in seen_here:
                p["hits"] += 1
                seen_here.add(pid)
            if score > p["best"]:
                p.update(best=score, frame=idx, t=t, box=det["boxes"][row_i]["box"])
    return {"frames_total": len(keys), "preview_only": not frames, "pets": pets}


def decide(info: dict, frames_total: int) -> str:
    need = min(settings.video_min_hits, frames_total)
    if info["hits"] >= need and info["best"] >= settings.threshold:
        return "tag"
    if info["best"] >= settings.low_conf_threshold:
        return "low"
    return "other"


def preview_box(asset_id: str, pet_id: int, clf) -> tuple[dict, list[float]] | None:
    """The pet's box in the video's preview thumbnail, if it's visible there."""
    det, embs = features.analyze(asset_id)
    if not embs:
        return None
    probs = clf.predict(np.stack(embs))
    best = None
    for i, row in enumerate(probs):
        j = int(np.argmax(row))
        if clf.pet_ids[j] == pet_id and row[j] >= settings.low_conf_threshold and (best is None or row[j] > best[0]):
            best = (float(row[j]), det["boxes"][i]["box"])
    return (det, best[1]) if best else None


def pet_tag_name(pet: dict) -> str:
    return f"Pets/{pet['name']}"


def tag_video(pet: dict, asset_id: str, info: dict, frames_total: int, clf) -> str:
    """Assign a pet to a video. Returns 'face' or 'tag'."""
    from . import actions

    stats = {"hits": info["hits"], "frames_total": frames_total, "best_frame": info["frame"], "frame_t": info["t"]}
    pv = preview_box(asset_id, pet["id"], clf)
    if pv:  # face box on the preview thumbnail (box/frame in the details refer to the preview)
        det, box = pv
        actions.tag_box(pet, asset_id, det, box, info["best"], media="video", **stats)
        return "face"
    try:
        tag_id = client.ensure_tag(pet_tag_name(pet))
        if asset_id in client.tag_assets(tag_id, [asset_id]):
            # box/frame refer to the best sampled frame (used for "not this pet" on undo)
            audit.record_in_current("tag_added", pet_id=pet["id"], asset_id=asset_id, obj=tag_id,
                                    confidence=info["best"], tag_name=pet_tag_name(pet), pet_tag=True,
                                    pet_name=pet["name"], box=info["box"], frame=info["frame"], media="video",
                                    **stats)
    except ImmichError as e:
        log.warning("Couldn't tag video %s as %s (the tag permissions may be missing): %s", asset_id, pet["name"], e)
    db.record_tag(asset_id, pet["id"], info["box"] or [0, 0, 1, 1], info["best"])
    return "tag"
