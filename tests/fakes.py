"""In-memory stand-in for the Immich client, used to test core logic without a server.

It patches the methods of the shared `app.immich.client` instance, so every
module that imported `client` sees the fake.
"""

from __future__ import annotations

import itertools
import uuid

import numpy as np

from app.immich import ImmichError, ImmichNotFound

_ids = itertools.count(1)


def uid() -> str:
    return str(uuid.uuid4())


class FakeImmich:
    def __init__(self):
        self.people: dict[str, dict] = {}
        self.faces: dict[str, dict] = {}          # face_id -> {asset, person, box(px), w, h}
        self.tags: dict[str, dict] = {}           # tag_id -> {name, assets:set}
        self.albums: dict[str, dict] = {}         # album_id -> {name, assets:set, thumb}
        self.assets: dict[str, dict] = {}
        self.fail_delete_face: set[str] = set()   # face ids whose delete raises
        self.calls: list[str] = []

    # -- people
    def create_person(self, name):
        pid = uid(); self.people[pid] = {"id": pid, "name": name, "thumbnailPath": ""}; return dict(self.people[pid])

    def get_person(self, pid):
        if pid not in self.people:
            raise ImmichNotFound("Not found: person", 404)
        return dict(self.people[pid])

    def update_person(self, pid, name=None, feature_face_asset_id=None):
        self.get_person(pid)
        if name:
            self.people[pid]["name"] = name
        return dict(self.people[pid])

    def delete_person(self, pid):
        self.get_person(pid); del self.people[pid]

    # -- assets
    def add_asset(self, asset_id=None, type_="IMAGE", **kw):
        aid = asset_id or uid()
        self.assets[aid] = {"id": aid, "type": type_, "people": [], "checksum": "c" + aid[:6],
                            "createdAt": "2025-06-01T10:00:00.000Z", "localDateTime": "2025-06-01T10:00:00.000Z",
                            "fileCreatedAt": "2025-06-01T10:00:00.000Z", "duration": kw.get("duration")}
        return aid

    def get_asset(self, aid):
        if aid not in self.assets:
            raise ImmichNotFound("Not found: asset", 404)
        a = dict(self.assets[aid])
        a["people"] = [{"id": f["person"]} for f in self.faces.values() if f["asset"] == aid and f["person"]]
        return a

    # -- faces
    def list_faces(self, aid):
        return [{"id": fid, "imageWidth": f["w"], "imageHeight": f["h"], "boundingBoxX1": f["box"][0],
                 "boundingBoxY1": f["box"][1], "boundingBoxX2": f["box"][2], "boundingBoxY2": f["box"][3],
                 "person": {"id": f["person"]} if f["person"] else None}
                for fid, f in self.faces.items() if f["asset"] == aid]

    def create_face(self, *, asset_id, person_id, image_width, image_height, x, y, width, height):
        if person_id not in self.people:
            raise ImmichError("Person not found", 400)
        fid = uid()
        self.faces[fid] = {"asset": asset_id, "person": person_id, "w": image_width, "h": image_height,
                           "box": [x, y, x + width, y + height]}
        self.calls.append(f"create_face {asset_id}")
        return fid

    def find_face(self, asset_id, person_id, box):
        for fid, f in self.faces.items():
            if f["asset"] == asset_id and f["person"] == person_id:
                return fid
        return None

    def delete_face(self, fid):
        self.calls.append(f"delete_face {fid}")
        if fid in self.fail_delete_face:
            raise ImmichError("Immich error 500 on DELETE /api/faces/{id}: boom", 500)
        if fid not in self.faces:
            raise ImmichNotFound("Not found: face", 404)
        del self.faces[fid]

    # -- tags
    def ensure_tag(self, name):
        for tid, t in self.tags.items():
            if t["name"] == name:
                return tid
        tid = uid(); self.tags[tid] = {"name": name, "assets": set()}; return tid

    def tag_assets(self, tid, ids):
        new = [i for i in ids if i not in self.tags[tid]["assets"]]
        self.tags[tid]["assets"].update(ids)
        return new

    def untag_assets(self, tid, ids):
        if tid not in self.tags:
            raise ImmichNotFound("Not found: tag", 404)
        self.tags[tid]["assets"].difference_update(ids)
        self.calls.append(f"untag {len(ids)}")
        return {i: None for i in ids}

    # -- albums
    def create_album(self, name, asset_ids=None):
        aid = uid(); self.albums[aid] = {"id": aid, "albumName": name, "assets": set(asset_ids or []), "thumb": None}
        return self.album_json(aid)

    def album_json(self, aid):
        a = self.albums[aid]
        return {"id": aid, "albumName": a["albumName"], "assetCount": len(a["assets"]),
                "albumThumbnailAssetId": a["thumb"]}

    def get_album(self, aid):
        if aid not in self.albums:
            raise ImmichNotFound("Not found: album", 404)
        return self.album_json(aid)

    def update_album(self, aid, name=None, thumbnail_asset_id=None):
        self.get_album(aid)
        if name:
            self.albums[aid]["albumName"] = name
        if thumbnail_asset_id:
            self.albums[aid]["thumb"] = thumbnail_asset_id
        return self.album_json(aid)

    def delete_album(self, aid):
        self.get_album(aid); del self.albums[aid]

    def album_asset_ids(self, aid):
        self.get_album(aid)
        return set(self.albums[aid]["assets"])

    def add_to_album(self, aid, ids):
        self.get_album(aid)
        new = [i for i in ids if i not in self.albums[aid]["assets"]]
        self.albums[aid]["assets"].update(ids)
        self.calls.append(f"album_add {len(ids)}")
        return new

    def remove_from_album(self, aid, ids):
        if aid not in self.albums:
            raise ImmichNotFound("Not found: album", 404)
        self.albums[aid]["assets"].difference_update(ids)
        return {i: None for i in ids}

    def person_asset_ids(self, pid):
        return {f["asset"] for f in self.faces.values() if f["person"] == pid}

    # -- install
    METHODS = ("create_person", "get_person", "update_person", "delete_person", "get_asset", "list_faces",
               "create_face", "find_face", "delete_face", "ensure_tag", "tag_assets", "untag_assets",
               "create_album", "get_album", "update_album", "delete_album", "album_asset_ids", "add_to_album",
               "remove_from_album", "person_asset_ids")

    def install(self, monkeypatch, client):
        for m in self.METHODS:
            if hasattr(type(client), m) or hasattr(client, m):
                monkeypatch.setattr(client, m, getattr(self, m), raising=False)


def fake_features(monkeypatch):
    """Deterministic detection + embeddings so no images or models are needed."""
    from app import features

    def detect(asset_id):
        return {"width": 1000, "height": 750, "boxes": [{"box": [0.2, 0.2, 0.6, 0.8], "conf": 0.9, "label": "cat"}]}

    def embed_boxes(key, boxes):
        rng = np.random.default_rng(abs(hash(key)) % (2 ** 32))
        out = []
        for _ in boxes:
            v = rng.normal(size=512).astype(np.float32)
            out.append(v / np.linalg.norm(v))
        return out

    monkeypatch.setattr(features, "detect", detect)
    monkeypatch.setattr(features, "embed_boxes", embed_boxes)
