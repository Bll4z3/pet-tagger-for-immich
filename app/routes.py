"""HTTP API used by the web UI."""

from __future__ import annotations

import time
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from . import __version__, actions, audit, db, features, suggest, undo
from .config import settings
from .immich import ImmichError, ImmichNotFound, client
from .jobs import Busy, runner
from .poller import poller
from .scanner import get_scan_from, run_scan

router = APIRouter(prefix="/api")

IMG_CACHE = {"Cache-Control": "private, max-age=86400"}


def _start(kind: str, label: str, fn, *args, **kwargs) -> dict:
    try:
        job = runner.start(kind, label, fn, *args, **kwargs)
    except Busy as e:
        raise HTTPException(409, str(e))
    return job.to_dict()


def _immich(fn, *args, **kwargs):
    """Run an Immich call inside a request and map errors to HTTP responses."""
    try:
        return fn(*args, **kwargs)
    except ImmichNotFound as e:
        raise HTTPException(404, e.message)
    except ImmichError as e:
        raise HTTPException(502, e.message)


def _pet_or_404(pet_id: int) -> dict:
    pet = db.get_pet(pet_id)
    if not pet:
        raise HTTPException(404, "Pet not found")
    return pet


# ---------------------------------------------------------------- models

class Item(BaseModel):
    asset_id: str
    box: Annotated[list[float], Field(min_length=4, max_length=4)] | None = None
    score: float | None = None
    frame: int | None = Field(default=None, ge=0, le=64)  # video frame index (None = photo / preview)


class PetIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=200)


class PetPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=200)
    rename_album: bool = False


class AlbumPatch(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)


class SamplesIn(BaseModel):
    kind: str = Field(pattern="^(ref|neg)$")
    pet_id: int | None = None
    items: list[Item] = Field(min_length=1, max_length=500)


class TagIn(BaseModel):
    pet_id: int
    items: list[Item] = Field(min_length=1, max_length=500)


class ScanIn(BaseModel):
    scan_from: date | None = None


class SettingsIn(BaseModel):
    scan_from: date


class ImportIn(BaseModel):
    person_id: str


class ResolveIn(BaseModel):
    ids: list[int] = Field(min_length=1)
    action: str = Field(pattern="^(pet|negative|dismiss)$")
    pet_id: int | None = None


# ---------------------------------------------------------------- status

_health: dict = {"at": 0.0, "value": None}


def immich_health(force: bool = False) -> dict:
    if force or not _health["value"] or time.time() - _health["at"] > 60:
        _health["value"] = client.check()
        _health["at"] = time.time()
    return _health["value"]


@router.get("/ping")
def ping() -> dict:
    return {"ok": True, "version": __version__}


@router.get("/config")
def config() -> dict:
    return {
        "immich_external_url": settings.browser_immich_url,
        "threshold": settings.threshold,
        "low_conf_threshold": settings.low_conf_threshold,
        "poll_interval": settings.poll_interval,
        "tag_name": settings.tag_name,
        "version": __version__,
    }


@router.get("/health")
def health(force: bool = False) -> dict:
    return immich_health(force)


@router.get("/status")
def status() -> dict:
    cur = runner.current
    return {
        "job": cur.to_dict() if cur else None,
        "busy": runner.busy,
        "scan_from": get_scan_from().isoformat(),
        "last_scan": db.kv_get("last_scan"),
        "low_conf_count": db.count_low_conf(),
        "poller": poller.to_dict(),
        "immich": _health["value"],
    }


@router.get("/jobs/{job_id}")
def job_result(job_id: str) -> dict:
    job = runner.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found (the app may have restarted)")
    return {**job.to_dict(), "result": job.result}


@router.post("/jobs/stop")
def stop_job() -> dict:
    return {"stopped": runner.stop()}


# ---------------------------------------------------------------- settings / scan

@router.put("/settings")
def put_settings(body: SettingsIn) -> dict:
    db.kv_set("scan_from", body.scan_from.isoformat())
    return {"scan_from": body.scan_from.isoformat()}


@router.post("/scan")
def scan(body: ScanIn) -> dict:
    if body.scan_from:
        db.kv_set("scan_from", body.scan_from.isoformat())
    return _start("scan", "Scanning", run_scan, mode="manual")


# ---------------------------------------------------------------- pets

@router.get("/pets")
def pets() -> list[dict]:
    return db.list_pets()


@router.post("/pets")
def create_pet(body: PetIn) -> dict:
    name = body.name.strip()
    person = _immich(client.create_person, name)
    pet_id = db.create_pet(name, body.description.strip(), person["id"])
    with audit.Batch("manual", f"Added pet {name}") as batch:
        batch.record("person_created", pet_id=pet_id, obj=person["id"], pet_name=name)
    return _pet_or_404(pet_id)


@router.patch("/pets/{pet_id}")
def update_pet(pet_id: int, body: PetPatch) -> dict:
    pet = _pet_or_404(pet_id)
    if body.name and body.name.strip() != pet["name"] and pet.get("person_id"):
        try:
            client.update_person(pet["person_id"], name=body.name.strip())
        except ImmichNotFound:
            pass  # person was deleted in Immich; a new one is created on next tag
        except ImmichError as e:
            raise HTTPException(502, e.message)
    album_renamed = None
    if body.name and body.name.strip() != pet["name"] and body.rename_album:
        from . import albums

        try:
            album_renamed = albums.rename(pet, body.name.strip())
        except ImmichError as e:
            raise HTTPException(502, e.message)
    db.update_pet(pet_id, name=body.name.strip() if body.name else None,
                  description=body.description.strip() if body.description is not None else None)
    return {**_pet_or_404(pet_id), "album_renamed": album_renamed}


@router.delete("/pets/{pet_id}")
def delete_pet(pet_id: int, immich: bool = False, album: bool = False) -> dict:
    """immich=false: forget the pet in this tool only. immich=true: also delete the Immich person.
    album=true: also delete the pet's album. Photos and videos are never deleted."""
    pet = _pet_or_404(pet_id)
    person_deleted = False
    album_deleted = False
    if album and pet.get("album_id"):
        from . import albums

        try:
            album_deleted = albums.delete(pet)
        except ImmichError as e:
            raise HTTPException(502, e.message)
    if immich and pet.get("person_id"):
        try:
            client.delete_person(pet["person_id"])
            person_deleted = True
        except ImmichNotFound:
            person_deleted = True
        except ImmichError as e:
            raise HTTPException(502, e.message)
    db.delete_pet(pet_id)
    return {"deleted": pet_id, "person_deleted": person_deleted, "album_deleted": album_deleted}


# ---------------------------------------------------------------- auto albums

@router.get("/pets/{pet_id}/album")
def pet_album(pet_id: int) -> dict:
    from . import albums

    return albums.album_info(_pet_or_404(pet_id))


@router.patch("/pets/{pet_id}/album")
def patch_pet_album(pet_id: int, body: AlbumPatch) -> dict:
    from . import albums

    pet = _pet_or_404(pet_id)
    if body.enabled is not None:
        db.update_pet(pet_id, album_enabled=int(body.enabled))
    if body.name and body.name.strip() != albums.album_name(pet):
        name = body.name.strip()
        db.update_pet(pet_id, album_name=name)
        if pet.get("album_id"):
            try:
                client.update_album(pet["album_id"], name=name)
            except ImmichNotFound:
                db.clear_pet_field(pet_id, "album_id")
            except ImmichError as e:
                raise HTTPException(502, e.message)
    return albums.album_info(_pet_or_404(pet_id))


@router.post("/pets/{pet_id}/album/sync")
def sync_pet_album(pet_id: int) -> dict:
    from . import albums

    pet = _pet_or_404(pet_id)
    return _start("album_sync", f"Syncing album for {pet['name']}", albums.sync, pet_id)


# ---------------------------------------------------------------- refs & negatives

@router.get("/pets/{pet_id}/refs")
def pet_refs(pet_id: int) -> list[dict]:
    _pet_or_404(pet_id)
    return db.list_samples("ref", pet_id)


@router.delete("/pets/{pet_id}/refs")
def clear_refs(pet_id: int) -> dict:
    _pet_or_404(pet_id)
    return {"removed": len(db.clear_samples("ref", pet_id))}


@router.get("/negatives")
def negatives() -> list[dict]:
    return db.list_samples("neg")


@router.delete("/negatives")
def clear_negatives() -> dict:
    return {"removed": len(db.clear_samples("neg"))}


@router.delete("/samples/{sample_id}")
def delete_sample(sample_id: int) -> dict:
    db.delete_samples([sample_id])
    return {"deleted": sample_id}


@router.post("/samples")
def add_samples(body: SamplesIn) -> dict:
    if body.kind == "ref":
        _pet_or_404(body.pet_id or 0)
    items = [i.model_dump() for i in body.items]
    label = "Adding refs" if body.kind == "ref" else "Adding to Not my pets"
    return _start("samples", label, actions.add_samples, body.pet_id, body.kind, items)


@router.post("/tag")
def tag(body: TagIn) -> dict:
    pet = _pet_or_404(body.pet_id)
    items = [i.model_dump() for i in body.items]
    return _start("tag", f"Tagging {pet['name']}", actions.tag_items, body.pet_id, items)


# ---------------------------------------------------------------- suggestions

@router.post("/pets/{pet_id}/find-references")
def find_references(pet_id: int) -> dict:
    pet = _pet_or_404(pet_id)
    return _start("suggest", f"Finding photos of {pet['name']}", suggest.find_references, pet_id)


@router.post("/find-candidates")
def find_candidates() -> dict:
    return _start("suggest", "Finding photos of other animals", suggest.find_candidates)


@router.get("/immich/people")
def immich_people() -> list[dict]:
    people = _immich(client.list_people)
    taken = {p["person_id"] for p in db.list_pets() if p.get("person_id")}
    return [{"id": p["id"], "name": p.get("name") or "", "is_hidden": p.get("isHidden", False),
             "imported": p["id"] in taken} for p in people]


@router.post("/import")
def import_person(body: ImportIn) -> dict:
    return _start("import", "Importing from Immich", suggest.import_person, body.person_id)


# ---------------------------------------------------------------- low confidence review

@router.get("/lowconf")
def low_conf() -> list[dict]:
    import json as _json

    rows = db.list_low_conf()
    for r in rows:
        frames = _json.loads(r.pop("video_frames") or "[]")
        r["frame_ids"] = [f["i"] for f in frames]
    return rows


@router.post("/lowconf/resolve")
def resolve(body: ResolveIn) -> dict:
    if body.action == "dismiss":
        db.delete_low_conf(body.ids)
        return {"resolved": len(body.ids)}
    return _start("review", "Saving review", actions.resolve_low_conf, body.ids, body.action, body.pet_id)


# ---------------------------------------------------------------- images (proxied so the API key stays server-side)

@router.get("/assets/{asset_id}/thumb")
def asset_thumb(asset_id: str, size: str = Query("preview", pattern="^(thumbnail|preview)$")) -> Response:
    data = _immich(client.thumbnail, asset_id, size)
    return Response(data, media_type="image/jpeg" if size == "preview" else "image/webp", headers=IMG_CACHE)


@router.get("/assets/{asset_id}/crop")
def asset_crop(asset_id: str, box: str, size: int = Query(256, ge=64, le=768),
               frame: int | None = Query(None, ge=0, le=64)) -> Response:
    try:
        b = [float(v) for v in box.split(",")]
        assert len(b) == 4
    except (ValueError, AssertionError):
        raise HTTPException(400, "box must be x1,y1,x2,y2")
    try:
        data = _immich(features.crop_jpeg, features.frame_key(asset_id, frame), b, size)
    except FileNotFoundError:
        raise HTTPException(404, "That video frame isn't cached")
    return Response(data, media_type="image/jpeg", headers=IMG_CACHE)


@router.get("/assets/{asset_id}/detections")
def asset_detections(asset_id: str) -> dict:
    det = db.get_detection(asset_id)
    return det or {"width": 0, "height": 0, "boxes": []}


@router.get("/assets/{asset_id}/frames/{index}")
def video_frame(asset_id: str, index: int) -> Response:
    from fastapi.responses import FileResponse

    path = features.frame_path(asset_id, index)
    if "/" in asset_id or "\\" in asset_id or ".." in asset_id or not path.exists():
        raise HTTPException(404, "Frame not found")
    return FileResponse(path, media_type="image/jpeg", headers=IMG_CACHE)


@router.get("/assets/{asset_id}/video")
def video_info(asset_id: str) -> dict:
    """Sampled frames of a video with their animal boxes (for hover previews and 'use this frame as ref')."""
    from . import video

    info = video.get_info(asset_id)
    if not info:
        return {"asset_id": asset_id, "duration_ms": None, "frames": []}
    for f in info["frames"]:
        det = db.get_detection(features.frame_key(asset_id, f["i"]))
        f["boxes"] = det["boxes"] if det else []
    return info


@router.get("/people/{person_id}/thumb")
def person_thumb(person_id: str) -> Response:
    try:
        data = client.person_thumbnail(person_id)
    except ImmichError:
        return Response(status_code=404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


# ---------------------------------------------------------------- preferences (Settings modal)

@router.get("/prefs")
def get_prefs() -> dict:
    from . import prefs

    return prefs.get_all()


@router.patch("/prefs")
def patch_prefs(body: dict) -> dict:
    from . import prefs

    return prefs.update(body)


# ---------------------------------------------------------------- history / undo

def _ts(d: date | None, end: bool = False) -> float | None:
    """A calendar date (local to the browser, sent as YYYY-MM-DD) → epoch; end dates are inclusive."""
    if d is None:
        return None
    import datetime as _dt

    day = _dt.datetime.combine(d, _dt.time.min).astimezone()
    return (day + _dt.timedelta(days=1 if end else 0)).timestamp()


class UndoScope(BaseModel):
    action_ids: list[int] | None = None
    batch_id: int | None = None
    start: date | None = None
    end: date | None = None
    pet_id: int | None = None
    source: str | None = None
    dry_run: bool = False


def _scope(body: UndoScope) -> dict:
    return {"action_ids": body.action_ids, "batch_id": body.batch_id, "pet_id": body.pet_id,
            "source": body.source, "start": _ts(body.start), "end": _ts(body.end, end=True)}


@router.get("/history")
def history(pet_id: int | None = None, source: str | None = None, start: date | None = None,
            end: date | None = None, only_undone: bool = False, limit: int = Query(50, le=200),
            offset: int = 0) -> list[dict]:
    return audit.list_batches(pet_id=pet_id, source=source or None, start=_ts(start), end=_ts(end, end=True),
                              only_undone=only_undone, limit=limit, offset=offset)


@router.get("/history/batches/{batch_id}")
def history_batch(batch_id: int, pet_id: int | None = None) -> list[dict]:
    return audit.get_actions(batch_id=batch_id, pet_id=pet_id)


@router.get("/history/export.csv")
def history_csv() -> Response:
    return Response(audit.export_csv(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="pet-tagger-history.csv"'})


def _undo_or_redo(body: UndoScope, redo: bool) -> dict:
    from . import prefs

    try:
        acts = undo.select(_scope(body), redo=redo)
    except Exception as e:
        raise HTTPException(400, str(e))
    if body.dry_run:
        return undo.preview(acts, redo=redo)
    if not acts:
        return {"count": 0, "message": "Nothing to " + ("redo" if redo else "undo")}
    if redo:
        return _start("undo", f"Redoing {len(acts)} changes", undo.redo, _scope(body))
    return _start("undo", f"Undoing {len(acts)} changes", undo.undo, _scope(body),
                  prefs.get("undo_adds_negative"))


@router.post("/history/undo")
def history_undo(body: UndoScope) -> dict:
    return _undo_or_redo(body, redo=False)


@router.post("/history/redo")
def history_redo(body: UndoScope) -> dict:
    return _undo_or_redo(body, redo=True)
