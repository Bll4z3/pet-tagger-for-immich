"""Video support, with Immich mocked (frame sampling uses a real ffmpeg if available)."""

from __future__ import annotations

import subprocess

import numpy as np
import pytest

from app import actions, audit, db, scanner, undo, video
from app.config import settings


# ---------------------------------------------------------------- helpers

def make_pet(immich, name="Rex"):
    person = immich.create_person(name)
    return db.get_pet(db.create_pet(name, "dog", person["id"], album_enabled=False))


class Clf:
    """Pet 1 is detected wherever the embedding's first value is > 0.5 (score = that value)."""

    def __init__(self, pet_id):
        self.pet_ids = [pet_id]

    def predict(self, X):
        return np.atleast_2d(X)[:, :1].astype(float)


def fake_analyze(monkeypatch, scores_by_key: dict[str, list[float]]):
    """features.analyze(key) -> one box per score, embedding[0] = score."""
    from app import features

    def analyze(key):
        scores = scores_by_key.get(key, [])
        det = {"width": 640, "height": 480,
               "boxes": [{"box": [0.1, 0.1, 0.5, 0.5], "conf": 0.9, "label": "dog"} for _ in scores]}
        embs = [np.array([s] + [0.0] * 511, np.float32) for s in scores]
        return det, embs

    monkeypatch.setattr(features, "analyze", analyze)


def ffmpeg_or_skip() -> str:
    try:
        return video.ffmpeg_exe()
    except Exception:
        pytest.skip("ffmpeg not available")


# ---------------------------------------------------------------- pure helpers

def test_parse_duration_both_formats():
    assert video.parse_duration_ms(12345) == 12345            # Immich 3.x: milliseconds
    assert video.parse_duration_ms("0:01:02.500000") == 62500  # older servers
    assert video.parse_duration_ms(None) is None


def test_sample_times_skip_first_and_last_5_percent():
    ts = video.sample_times(100.0, 8)
    assert len(ts) == 8 and ts[0] > 5 and ts[-1] < 95
    assert all(b > a for a, b in zip(ts, ts[1:]))


def test_decide_needs_min_hits():
    assert video.decide({"hits": 2, "best": 0.9}, 8) == "tag"
    assert video.decide({"hits": 1, "best": 0.95}, 8) == "low"   # one lucky frame isn't enough
    assert video.decide({"hits": 1, "best": 0.95}, 1) == "tag"   # preview-only video: 1 frame is all there is
    assert video.decide({"hits": 3, "best": 0.4}, 8) == "other"


# ---------------------------------------------------------------- sampling

def test_extract_samples_frames_deletes_temp_and_caches(immich, monkeypatch, tmp_path):
    exe = ffmpeg_or_skip()
    clip = tmp_path / "clip.mp4"
    subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc=duration=4:size=320x240:rate=10", "-pix_fmt", "yuv420p", str(clip)], check=True)
    downloads = []

    def download_video(asset_id, dest, max_bytes=None):
        downloads.append(asset_id)
        dest.write_bytes(clip.read_bytes())
        return clip.stat().st_size

    from app.immich import client
    monkeypatch.setattr(client, "download_video", download_video)
    object.__setattr__(settings, "video_frames", 4)
    try:
        asset = {"id": "vid1", "checksum": "abc", "duration": 4000}
        out = video.extract(asset)
        assert [f["i"] for f in out["frames"]] == [0, 1, 2, 3]
        assert all(0.2 <= f["t"] <= 3.8 for f in out["frames"])
        assert all((settings.frames_dir / "vid1" / f"{i}.jpg").exists() for i in range(4))
        assert list(settings.tmp_dir.iterdir()) == []  # the video itself is never kept
        video.extract(asset)
        assert downloads == ["vid1"]  # cached by asset id + checksum
        video.extract({**asset, "checksum": "changed"})
        assert downloads == ["vid1", "vid1"]  # re-sampled after the video changed
    finally:
        object.__setattr__(settings, "video_frames", 8)


def test_long_video_uses_preview_only(immich, monkeypatch):
    from app.immich import client

    monkeypatch.setattr(client, "download_video", lambda *a: pytest.fail("must not download"))
    out = video.extract({"id": "long", "checksum": "x", "duration": 31 * 60_000})
    assert out["frames"] == [] and out["too_long"] is True


# ---------------------------------------------------------------- analysis + tagging

def test_analyze_combines_frames(monkeypatch):
    fake_analyze(monkeypatch, {"v@0": [0.9], "v@1": [0.2], "v@2": [0.7, 0.95], "v@3": []})
    extracted = {"asset_id": "v", "frames": [{"i": i, "t": float(i)} for i in range(4)]}
    res = video.analyze(extracted, Clf(1))
    assert res["frames_total"] == 4
    assert res["pets"][1]["hits"] == 2           # frames 0 and 2
    assert res["pets"][1]["best"] == pytest.approx(0.95) and res["pets"][1]["frame"] == 2


def test_video_gets_face_box_when_pet_is_in_preview(immich, monkeypatch):
    pet = make_pet(immich)
    vid = immich.add_asset(type_="VIDEO")
    fake_analyze(monkeypatch, {vid: [0.9]})  # the preview thumbnail shows the dog
    with audit.Batch("scan", "s") as b:
        how = video.tag_video(pet, vid, {"best": 0.92, "hits": 5, "frame": 3, "t": 2.0, "box": [0, 0, 1, 1]}, 8, Clf(pet["id"]))
    assert how == "face" and len(immich.faces) == 1
    act = audit.get_actions(batch_id=b.id)[0]
    assert act["action_type"] == "face_created" and act["details"]["media"] == "video"
    assert act["details"]["hits"] == 5 and act["details"]["frames_total"] == 8


def test_video_gets_pet_tag_when_not_in_preview_and_undo_redo(immich, monkeypatch, job):
    pet = make_pet(immich)
    vid = immich.add_asset(type_="VIDEO")
    fake_analyze(monkeypatch, {vid: []})  # nothing in the preview
    from tests.fakes import fake_features
    with audit.Batch("scan", "s") as b:
        how = video.tag_video(pet, vid, {"best": 0.9, "hits": 4, "frame": 2, "t": 1.0, "box": [0.1, 0.1, 0.5, 0.5]},
                              8, Clf(pet["id"]))
    assert how == "tag" and immich.faces == {}
    tid = immich.ensure_tag("Pets/Rex")
    assert immich.tags[tid]["assets"] == {vid}
    assert db.is_tagged(vid, pet["id"])

    fake_features(monkeypatch)  # embeddings for the learn-from-undo negative
    res = undo.undo(job, {"batch_id": b.id}, add_negative=True)
    assert res["failed"] == 0 and immich.tags[tid]["assets"] == set()
    assert not db.is_tagged(vid, pet["id"]) and audit.is_blocked(vid, pet["id"])
    with db.connect() as c:
        neg = c.execute("SELECT frame FROM samples WHERE kind='neg' AND pet_id = ?", (pet["id"],)).fetchall()
    assert [r[0] for r in neg] == [2]  # learned from the frame the pet was found in

    undo.redo(job, {"batch_id": b.id})
    assert immich.tags[tid]["assets"] == {vid} and db.is_tagged(vid, pet["id"])


def test_scan_puts_uncertain_videos_in_review(immich, monkeypatch):
    pet = make_pet(immich)
    vid = immich.add_asset(type_="VIDEO", duration=8000)
    keys = {f"{vid}@{i}": [0.7] for i in range(3)}  # seen, but never confidently
    fake_analyze(monkeypatch, keys)
    extracted = {"asset_id": vid, "frames": [{"i": i, "t": float(i)} for i in range(3)]}
    stats = scanner.new_stats("manual")
    tagged = {}
    scanner.process_video(immich.get_asset(vid), extracted, Clf(pet["id"]), {pet["id"]: pet}, stats, tagged)
    assert stats["videos_checked"] == 1 and stats["videos_low"] == 1 and tagged == {}
    row = db.list_low_conf()[0]
    assert row["media"] == "video" and row["hits"] == 3 and row["frames_total"] == 3 and row["frame"] == 0


def test_scan_tags_confident_videos_once(immich, monkeypatch):
    pet = make_pet(immich)
    vid = immich.add_asset(type_="VIDEO", duration=8000)
    keys = {f"{vid}@{i}": [0.93] for i in range(4)}
    keys[vid] = [0.9]  # also visible in the preview -> face box
    fake_analyze(monkeypatch, keys)
    extracted = {"asset_id": vid, "frames": [{"i": i, "t": float(i)} for i in range(4)]}
    stats = scanner.new_stats("manual")
    tagged = {}
    with audit.Batch("scan", "s"):
        scanner.process_video(immich.get_asset(vid), extracted, Clf(pet["id"]), {pet["id"]: pet}, stats, tagged)
        scanner.process_video(immich.get_asset(vid), extracted, Clf(pet["id"]), {pet["id"]: pet}, stats, tagged)
    assert stats["videos_tagged"] == 1 and stats["already"] == 1 and tagged == {pet["id"]: [vid]}


def test_frame_can_be_used_as_reference(immich, monkeypatch, job):
    from tests.fakes import fake_features

    fake_features(monkeypatch)
    pet = make_pet(immich)
    res = actions.add_samples(job, pet["id"], "ref", [{"asset_id": "vid9", "frame": 5, "box": [0.1, 0.2, 0.6, 0.9]}])
    assert res["added"] == 1
    s = db.list_samples("ref", pet["id"])[0]
    assert s["frame"] == 5 and s["asset_id"] == "vid9"
    act = audit.get_actions(batch_id=res["batch_id"])[0]
    assert act["action_type"] == "ref_added" and act["details"]["frame"] == 5
