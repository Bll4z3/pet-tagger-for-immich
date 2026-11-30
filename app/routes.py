"""HTTP API used by the web UI."""

from __future__ import annotations

import time
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from . import __version__, actions, db, features, suggest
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


class PetIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=200)


class PetPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=200)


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
    db.update_pet(pet_id, name=body.name.strip() if body.name else None,
                  description=body.description.strip() if body.description is not None else None)
    return _pet_or_404(pet_id)


@router.delete("/pets/{pet_id}")
def delete_pet(pet_id: int, immich: bool = False) -> dict:
    """immich=false: forget the pet in this tool only. immich=true: also delete the Immich person.
    Assets are never deleted."""
    pet = _pet_or_404(pet_id)
    person_deleted = False
    if immich and pet.get("person_id"):
        try:
            client.delete_person(pet["person_id"])
            person_deleted = True
        except ImmichNotFound:
            person_deleted = True
        except ImmichError as e:
            raise HTTPException(502, e.message)
    db.delete_pet(pet_id)
    return {"deleted": pet_id, "person_deleted": person_deleted}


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
    return db.list_low_conf()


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
def asset_crop(asset_id: str, box: str, size: int = Query(256, ge=64, le=768)) -> Response:
    try:
        b = [float(v) for v in box.split(",")]
        assert len(b) == 4
    except (ValueError, AssertionError):
        raise HTTPException(400, "box must be x1,y1,x2,y2")
    data = _immich(features.crop_jpeg, asset_id, b, size)
    return Response(data, media_type="image/jpeg", headers=IMG_CACHE)


@router.get("/assets/{asset_id}/detections")
def asset_detections(asset_id: str) -> dict:
    det = db.get_detection(asset_id)
    return det or {"width": 0, "height": 0, "boxes": []}


@router.get("/people/{person_id}/thumb")
def person_thumb(person_id: str) -> Response:
    try:
        data = client.person_thumbnail(person_id)
    except ImmichError:
        return Response(status_code=404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})
