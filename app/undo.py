"""Undo / redo of audited actions.

Rules
- Order: remove from album -> remove tag -> delete the face box the tool created.
  Local training data (refs / negatives) last. Redo runs in reverse order.
- Only objects Pet Tagger created are touched: actions are only recorded for
  faces it created, album additions / tags that were new, and samples it added.
  `person_created` is informational and never undone (it would break the pet).
- Idempotent and partial-failure safe: each action succeeds or records
  `undo_error` and the rest carry on. Something already removed in Immich
  (404 / not_found) counts as success.
- Undoing a tag adds that crop to the pet's own negatives (UNDO_ADDS_NEGATIVE)
  and blocks the pair from being re-tagged by later scans. Redo removes both.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict

from . import audit, db
from .immich import ImmichError, ImmichNotFound, client
from .jobs import Job, UserError

log = logging.getLogger("pet_tagger.undo")

CONFIRM_OVER = 25


# ---------------------------------------------------------------- selection

def select(scope: dict, *, redo: bool) -> list[dict]:
    """scope: {action_ids:[...]} | {batch_id:n} | {start, end, pet_id?, source?}"""
    state = "undone" if redo else "live"
    if scope.get("action_ids"):
        acts = audit.get_actions(ids=[int(i) for i in scope["action_ids"]], state=state)
        acts += _related(acts, state)
    elif scope.get("batch_id") is not None:
        acts = audit.get_actions(batch_id=int(scope["batch_id"]), state=state,
                                 pet_id=scope.get("pet_id"))
    elif scope.get("start") is not None or scope.get("end") is not None:
        acts = audit.get_actions(start=scope.get("start"), end=scope.get("end"), pet_id=scope.get("pet_id"),
                                 source=scope.get("source"), state=state)
    else:
        raise UserError("Nothing selected to undo.")
    # person_created is never reverted; auto-negatives are managed by their parent action's redo
    return [a for a in acts if a["action_type"] not in audit.NOT_UNDOABLE and not a["details"].get("from_action")]


def _related(acts: list[dict], state: str) -> list[dict]:
    """Undoing one tag also undoes the album additions made for that asset and pet."""
    seen = {a["id"] for a in acts}
    out = []
    for a in acts:
        if a["action_type"] not in ("face_created", "person_assigned") and not a["details"].get("pet_tag"):
            continue
        for r in audit.get_actions(pet_id=a["pet_id"], state=state):
            if r["id"] not in seen and r["asset_id"] == a["asset_id"] and r["action_type"] == "album_added":
                seen.add(r["id"])
                out.append(r)
    return out


def preview(actions: list[dict], *, redo: bool = False) -> dict:
    """Human-readable description of what will change, for the confirmation modal."""
    verb = "Re-add" if redo else "Remove"
    photos: Counter = Counter()
    albums: Counter = Counter()
    tags: Counter = Counter()
    refs = negs = 0
    for a in actions:
        t, d = a["action_type"], a["details"]
        if t in ("face_created", "person_assigned") or (t == "tag_added" and d.get("pet_tag")):
            photos[a["pet_name"] or d.get("pet_name") or "deleted pet"] += 1
        elif t == "album_added":
            albums[d.get("album_name") or "album"] += 1
        elif t == "tag_added":
            tags[d.get("tag_name") or "tag"] += 1
        elif t == "ref_added":
            refs += 1
        elif t == "negative_added":
            negs += 1
    if redo:
        lines = [f"Re-tag {n} photo{'s' * (n != 1)} as {name}" for name, n in photos.most_common()]
    else:
        lines = [f"Remove {n} photo{'s' * (n != 1)} from {name}" for name, n in photos.most_common()]
    lines += [f"{verb} {n} photo{'s' * (n != 1)} {'to' if redo else 'from'} album '{name}'" for name, n in albums.most_common()]
    lines += [f"{verb} tag '{name}' {'on' if redo else 'from'} {n} photo{'s' * (n != 1)}" for name, n in tags.most_common()]
    if refs:
        lines.append(f"{'Restore' if redo else 'Delete'} {refs} reference photo{'s' * (refs != 1)}")
    if negs:
        lines.append(f"{'Restore' if redo else 'Delete'} {negs} 'not my pet' example{'s' * (negs != 1)}")
    return {"count": len(actions), "lines": lines, "confirm": len(actions) > CONFIRM_OVER}


# ---------------------------------------------------------------- helpers

def _embedding(asset_key: str, box: list[float]):
    from . import features

    return features.embed_boxes(asset_key, [box])[0]


def _sample_key(a: dict) -> str:
    """Cache key for the image a sample was cut from (video frames are '<asset>@<frame>')."""
    f = a["details"].get("frame")
    return f"{a['asset_id']}@{f}" if f is not None else a["asset_id"]


def _person_for(a: dict) -> str | None:
    pet = db.get_pet(a["pet_id"]) if a["pet_id"] else None
    return (pet or {}).get("person_id") or a["details"].get("person_id")


# ---------------------------------------------------------------- undo handlers

def _undo_face(a: dict, add_negative: bool) -> None:
    face_id = a["immich_object_id"]
    box = a["details"].get("box")
    if not face_id and box:
        person = _person_for(a)
        face_id = client.find_face(a["asset_id"], person, box) if person else None
    if face_id:
        try:
            client.delete_face(face_id)
        except ImmichNotFound:
            pass  # already removed in Immich
    with db.connect() as c:
        c.execute("DELETE FROM tagged WHERE asset_id = ? AND pet_id = ?", (a["asset_id"], a["pet_id"]))
    if add_negative and a["pet_id"] and box:
        try:
            sid = db.add_sample(a["pet_id"], "neg", a["asset_id"], box, _embedding(_sample_key(a), box),
                                frame=a["details"].get("frame"))
        except Exception as e:  # learning from the mistake is a bonus, never block the undo
            log.info("Couldn't add negative for action %s: %s", a["id"], e)
            sid = None
        if sid:
            audit.record("negative_added", batch_id=a["batch_id"], source=a["source"], pet_id=a["pet_id"],
                         asset_id=a["asset_id"], obj=str(sid), box=box, frame=a["details"].get("frame"),
                         from_action=a["id"], pet_name=a["pet_name"])


def _pet_tag_side_effects(a: dict, redo: bool, add_negative: bool) -> None:
    """A 'Pets/<name>' tag is how a video is assigned to a pet when it can't get a face box:
    keep the `tagged` table and the learn-from-undo negative in step with it."""
    box = a["details"].get("box") or [0, 0, 1, 1]
    if redo:
        db.record_tag(a["asset_id"], a["pet_id"], box, a["confidence"])
        for n in audit.get_actions(batch_id=a["batch_id"], state="live"):
            if n["action_type"] == "negative_added" and n["details"].get("from_action") == a["id"]:
                _undo_sample(n)
                audit.set_undone(n["id"], True)
        return
    with db.connect() as c:
        c.execute("DELETE FROM tagged WHERE asset_id = ? AND pet_id = ?", (a["asset_id"], a["pet_id"]))
    if add_negative and a["pet_id"] and a["details"].get("box"):
        try:
            sid = db.add_sample(a["pet_id"], "neg", a["asset_id"], box, _embedding(_sample_key(a), box),
                                frame=a["details"].get("frame"))
        except Exception as e:
            log.info("Couldn't add negative for action %s: %s", a["id"], e)
            sid = None
        if sid:
            audit.record("negative_added", batch_id=a["batch_id"], source=a["source"], pet_id=a["pet_id"],
                         asset_id=a["asset_id"], obj=str(sid), box=box, frame=a["details"].get("frame"),
                         from_action=a["id"], pet_name=a["pet_name"], media="video")


def _undo_sample(a: dict) -> None:
    if a["immich_object_id"]:
        db.delete_samples([int(a["immich_object_id"])])


def _undo_grouped(kind: str, acts: list[dict]) -> dict[int, str | None]:
    """Album / tag removals, batched per album or tag. Returns {action_id: error}."""
    by_obj: dict[str, list[dict]] = defaultdict(list)
    for a in acts:
        by_obj[a["immich_object_id"]].append(a)
    errors: dict[int, str | None] = {}
    if kind == "album_added":
        from . import albums

        # All pets album: keep the asset while another pet is still tagged on it
        for a in acts:
            if a["details"].get("all_pets") and albums.still_tagged_elsewhere(a["asset_id"], a["pet_id"]):
                errors[a["id"]] = None
        by_obj = {o: [a for a in g if a["id"] not in errors] for o, g in by_obj.items()}
    for obj, group in by_obj.items():
        ids = [a["asset_id"] for a in group]
        if not ids:
            continue
        try:
            if kind == "tag_added":
                res = client.untag_assets(obj, ids)
            else:
                res = client.remove_from_album(obj, ids)
        except ImmichNotFound:
            res = {i: None for i in ids}  # the tag / album itself is gone
        except ImmichError as e:
            res = {i: e.message for i in ids}
        for a in group:
            errors[a["id"]] = res.get(a["asset_id"])
    return errors


# ---------------------------------------------------------------- redo handlers

def _redo_face(a: dict) -> str | None:
    from . import actions as ops

    pet = db.get_pet(a["pet_id"]) if a["pet_id"] else None
    if not pet:
        raise UserError("The pet was deleted")
    d = a["details"]
    if not d.get("box"):
        raise UserError("Not enough detail recorded to redo this tag")
    from .features import box_to_pixels, detect

    if d.get("image_width"):
        det = {"width": d["image_width"], "height": d["image_height"]}
    else:  # tags from v1.0 didn't store the preview size; the detection cache has it
        det = detect(a["asset_id"])

    face_id = client.create_face(asset_id=a["asset_id"], person_id=ops.ensure_person(pet),
                                 **box_to_pixels(det, d["box"]))
    db.record_tag(a["asset_id"], pet["id"], d["box"], a["confidence"])
    # drop the negative example the undo added
    for n in audit.get_actions(batch_id=a["batch_id"], state="live"):
        if n["action_type"] == "negative_added" and n["details"].get("from_action") == a["id"]:
            _undo_sample(n)
            audit.set_undone(n["id"], True)
    return face_id


def _redo_sample(a: dict) -> str | None:
    d = a["details"]
    kind = "ref" if a["action_type"] == "ref_added" else "neg"
    sid = db.add_sample(a["pet_id"] if (kind == "ref" or d.get("per_pet")) else None, kind, a["asset_id"],
                        d["box"], _embedding(_sample_key(a), d["box"]), frame=d.get("frame"))
    return str(sid) if sid else a["immich_object_id"]


def _redo_grouped(kind: str, acts: list[dict]) -> dict[int, str | None]:
    by_obj: dict[str, list[dict]] = defaultdict(list)
    for a in acts:
        by_obj[a["immich_object_id"]].append(a)
    errors: dict[int, str | None] = {}
    for obj, group in by_obj.items():
        ids = [a["asset_id"] for a in group]
        try:
            if kind == "tag_added":
                client.tag_assets(obj, ids)
            else:
                from . import albums

                albums.readd(obj, group)
            res = {i: None for i in ids}
        except ImmichError as e:
            res = {i: e.message for i in ids}
        for a in group:
            errors[a["id"]] = res.get(a["asset_id"])
    return errors


# ---------------------------------------------------------------- runners

def _run(job: Job, actions: list[dict], *, redo: bool, add_negative: bool) -> dict:
    if not actions:
        return {"done": 0, "failed": 0, "total": 0, "errors": []}
    order = sorted(actions, key=lambda a: (audit.UNDO_ORDER.get(a["action_type"], 9) * (-1 if redo else 1), -a["id"]))
    job.update(total=len(order), done=0, message="Redoing…" if redo else "Undoing…")
    errors: dict[int, str | None] = {}

    # grouped Immich calls first (album, tag), in the right order relative to faces
    phases = (["face_created", "person_assigned", "ref_added", "negative_added"], ["tag_added"], ["album_added"]) \
        if redo else (["album_added"], ["tag_added"], ["face_created", "person_assigned", "ref_added", "negative_added"])
    done = 0
    for phase in phases:
        group = [a for a in order if a["action_type"] in phase]
        if not group:
            continue
        job.check_cancel()
        if phase[0] in ("album_added", "tag_added"):
            errs = (_redo_grouped if redo else _undo_grouped)(phase[0], group)
            for a in group:
                errors[a["id"]] = errs.get(a["id"])
                if not errs.get(a["id"]) and a["details"].get("pet_tag"):
                    _pet_tag_side_effects(a, redo, add_negative)
                _finish(a, errs.get(a["id"]), redo)
            done += len(group)
            job.update(done=done)
            continue
        for a in group:
            job.check_cancel()
            err = None
            new_obj = "__keep__"
            try:
                if a["action_type"] in ("face_created", "person_assigned"):
                    if redo:
                        new_obj = _redo_face(a)
                    else:
                        _undo_face(a, add_negative)
                elif redo:
                    new_obj = _redo_sample(a)
                else:
                    _undo_sample(a)
            except ImmichNotFound:
                err = None if not redo else "Not found in Immich"
            except (ImmichError, UserError) as e:
                err = str(e)
            except Exception as e:  # pragma: no cover - unexpected
                log.exception("Undo of action %s failed", a["id"])
                err = f"{type(e).__name__}: {e}"
            errors[a["id"]] = err
            _finish(a, err, redo, new_obj)
            done += 1
            job.update(done=done)

    audit.refresh_batch({a["batch_id"] for a in actions})
    failed = [{"id": i, "error": e} for i, e in errors.items() if e]
    return {"done": len(actions) - len(failed), "failed": len(failed), "total": len(actions),
            "errors": failed[:20], "redo": redo}


def _finish(a: dict, err: str | None, redo: bool, new_obj="__keep__") -> None:
    if err:
        audit.set_error(a["id"], err)
    else:
        audit.set_undone(a["id"], not redo, None, obj=new_obj if new_obj is not None else a["immich_object_id"])


def undo(job: Job, scope: dict, add_negative: bool) -> dict:
    return _run(job, select(scope, redo=False), redo=False, add_negative=add_negative)


def redo(job: Job, scope: dict) -> dict:
    return _run(job, select(scope, redo=True), redo=True, add_negative=False)
