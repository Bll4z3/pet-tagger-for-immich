"""The one and only Immich API client.

Every call to Immich goes through ImmichClient._call(), which adds the API key,
retries transient failures and turns HTTP errors into readable messages.

Endpoints are declared once in ENDPOINTS (method, path, permission). The
permission names come from Immich's OpenAPI spec (`x-immich-permission`) and are
verified by tests/test_contract.py against the official spec.

Immich v3.2 deprecated the flat search fields (createdAfter, page, type, ...) in
favour of `filter` + `cursor`. The client detects the server version and uses
the modern form on >= 3.2 and the legacy form on older servers.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

import httpx

log = logging.getLogger("pet_tagger.immich")


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str  # relative to /api, exactly as written in the OpenAPI spec
    permission: str | None  # API key permission needed (None = any valid key)
    optional: bool = False  # feature degrades gracefully without it
    in_spec: bool = True  # False for the spec document itself


ENDPOINTS: dict[str, Endpoint] = {
    "openapi_spec": Endpoint("GET", "/spec.json", None, in_spec=False),
    "ping": Endpoint("GET", "/server/ping", None),
    "version": Endpoint("GET", "/server/version", None),
    "api_key_me": Endpoint("GET", "/api-keys/me", None),
    "me": Endpoint("GET", "/users/me", "user.read"),
    "search_metadata": Endpoint("POST", "/search/metadata", "asset.read"),
    "search_smart": Endpoint("POST", "/search/smart", "asset.read"),
    "search_statistics": Endpoint("POST", "/search/statistics", "asset.statistics", optional=True),
    "asset_get": Endpoint("GET", "/assets/{id}", "asset.read"),
    "asset_thumbnail": Endpoint("GET", "/assets/{id}/thumbnail", "asset.view"),
    "people_list": Endpoint("GET", "/people", "person.read"),
    "person_get": Endpoint("GET", "/people/{id}", "person.read"),
    "person_create": Endpoint("POST", "/people", "person.create"),
    "person_update": Endpoint("PUT", "/people/{id}", "person.update"),
    "person_delete": Endpoint("DELETE", "/people/{id}", "person.delete", optional=True),
    "person_thumbnail": Endpoint("GET", "/people/{id}/thumbnail", "person.read"),
    "faces_list": Endpoint("GET", "/faces", "face.read"),
    "face_create": Endpoint("POST", "/faces", "face.create"),
    "face_delete": Endpoint("DELETE", "/faces/{id}", "face.delete"),  # undo: only faces the tool created
    "tags_upsert": Endpoint("PUT", "/tags", "tag.create", optional=True),
    "tag_assets": Endpoint("PUT", "/tags/{id}/assets", "tag.asset", optional=True),
    "tag_unassign": Endpoint("DELETE", "/tags/{id}/assets", "tag.asset", optional=True),
    # auto albums
    "album_get": Endpoint("GET", "/albums/{id}", "album.read"),
    "album_create": Endpoint("POST", "/albums", "album.create"),
    "album_update": Endpoint("PATCH", "/albums/{id}", "album.update"),
    "album_delete": Endpoint("DELETE", "/albums/{id}", "album.delete", optional=True),
    "album_add": Endpoint("PUT", "/albums/{id}/assets", "albumAsset.create"),
    "album_remove": Endpoint("DELETE", "/albums/{id}/assets", "albumAsset.delete"),
    # video: the playback stream is the transcoded file if Immich made one, else the original
    "video_playback": Endpoint("GET", "/assets/{id}/video/playback", "asset.view"),
    "asset_original": Endpoint("GET", "/assets/{id}/original", "asset.download", optional=True),
}

REQUIRED_PERMISSIONS = sorted({e.permission for e in ENDPOINTS.values() if e.permission and not e.optional})
OPTIONAL_PERMISSIONS = sorted({e.permission for e in ENDPOINTS.values() if e.permission and e.optional})

RETRY_STATUS = {408, 429, 500, 502, 503, 504}


# ---------------------------------------------------------------- errors

class ImmichError(Exception):
    """Base error. str(e) is a message fit to show the user."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status


class ImmichConnectionError(ImmichError):
    pass


class ImmichAuthError(ImmichError):
    pass


class ImmichPermissionError(ImmichError):
    def __init__(self, message: str, permission: str | None):
        super().__init__(message, 403)
        self.permission = permission


class ImmichNotFound(ImmichError):
    pass


def _server_message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:300].strip()
    msg = data.get("message") if isinstance(data, dict) else data
    if isinstance(msg, list):
        msg = "; ".join(str(m) for m in msg)
    return str(msg or "").strip()


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------- client

class ImmichClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 30.0,
        retries: int = 3,
        backoff: float = 1.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.retries = retries
        self.backoff = backoff
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "pet-tagger-for-immich"},
        )
        self._version: tuple[int, int, int] | None = None
        self._version_lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------ core

    def _call(
        self,
        name: str,
        *,
        path_params: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: Any = None,
        raw: bool = False,
    ) -> Any:
        ep = ENDPOINTS[name]
        path = ep.path.format(**(path_params or {}))
        url = f"{self.base_url}/api{path}"
        label = f"{ep.method} /api{ep.path}"
        if not self.api_key and ep.permission is not None:
            raise ImmichAuthError("IMMICH_API_KEY is not set. Create an API key in Immich and put it in .env.")
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        if raw:
            headers["Accept"] = "application/octet-stream, image/*"

        resp: httpx.Response | None = None
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                time.sleep(self.backoff * (2 ** (attempt - 1)))
            try:
                resp = self._http.request(ep.method, url, params=params, json=json, headers=headers)
            except httpx.TimeoutException as e:
                last_exc = e
                log.warning("Immich timeout on %s (attempt %d)", label, attempt + 1)
                continue
            except httpx.TransportError as e:
                last_exc = e
                log.warning("Immich unreachable on %s (attempt %d): %s", label, attempt + 1, e)
                continue
            if resp.status_code in RETRY_STATUS and attempt < self.retries:
                log.warning("Immich returned %s on %s, retrying", resp.status_code, label)
                continue
            break

        if resp is None:
            if isinstance(last_exc, httpx.TimeoutException):
                raise ImmichConnectionError(
                    f"Immich at {self.base_url} timed out on {label} after {self.retries + 1} attempts."
                )
            raise ImmichConnectionError(
                f"Can't reach Immich at {self.base_url}. Check IMMICH_URL and that this container is on "
                f"the same Docker network as immich-server ({type(last_exc).__name__})."
            )

        return self._handle(resp, ep, label, raw)

    def download(self, name: str, dest, *, path_params: dict[str, str] | None = None,
                 max_bytes: int | None = None) -> int:
        """Stream an endpoint's body to a file (never held in memory). Same retries and error
        messages as _call(). Returns bytes written."""
        ep = ENDPOINTS[name]
        url = f"{self.base_url}/api{ep.path.format(**(path_params or {}))}"
        label = f"{ep.method} /api{ep.path}"
        if not self.api_key:
            raise ImmichAuthError("IMMICH_API_KEY is not set. Create an API key in Immich and put it in .env.")
        headers = {"x-api-key": self.api_key, "Accept": "*/*"}
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                time.sleep(self.backoff * (2 ** (attempt - 1)))
            try:
                with self._http.stream(ep.method, url, headers=headers,
                                       timeout=httpx.Timeout(120.0, connect=10.0)) as resp:
                    if resp.status_code in RETRY_STATUS and attempt < self.retries:
                        continue
                    if resp.status_code >= 300:
                        resp.read()
                        return self._handle(resp, ep, label, raw=True)
                    written = 0
                    with open(dest, "wb") as fh:
                        for chunk in resp.iter_bytes(1 << 20):
                            written += len(chunk)
                            if max_bytes and written > max_bytes:
                                raise ImmichError(f"{label}: file larger than {max_bytes // (1 << 20)} MB, skipped")
                            fh.write(chunk)
                    return written
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_exc = e
                log.warning("Download %s failed (attempt %d): %s", label, attempt + 1, e)
        raise ImmichConnectionError(f"Can't download from Immich at {self.base_url} ({type(last_exc).__name__}).")

    def download_video(self, asset_id: str, dest, max_bytes: int | None = None) -> int:
        """Prefer the playback stream (transcoded if available); fall back to the original file."""
        try:
            return self.download("video_playback", dest, path_params={"id": asset_id}, max_bytes=max_bytes)
        except (ImmichNotFound, ImmichPermissionError):
            raise
        except ImmichError as e:
            if "larger than" in e.message:
                raise
            log.info("Playback stream for %s failed (%s); trying the original", asset_id, e)
            return self.download("asset_original", dest, path_params={"id": asset_id}, max_bytes=max_bytes)

    def _handle(self, resp: httpx.Response, ep: Endpoint, label: str, raw: bool) -> Any:
        code = resp.status_code
        if code < 300:
            if raw:
                return resp.content
            if not resp.content:
                return None
            try:
                return resp.json()
            except ValueError:
                return resp.content
        msg = _server_message(resp)
        if code == 401:
            raise ImmichAuthError(f"Immich rejected the API key (401) on {label}. Check IMMICH_API_KEY. {msg}".strip(), 401)
        if code == 403:
            m = re.search(r"permission[s]?:?\s*([A-Za-z]+\.[A-Za-z.]+)", msg or "")
            perm = m.group(1) if m else ep.permission
            if perm:
                text = (f"API key missing permission {perm} (needed for {label}). "
                        f"Edit the key in Immich → Account Settings → API Keys.")
            else:
                text = f"Immich refused {label} (403): {msg}"
            raise ImmichPermissionError(text, perm)
        if code == 404:
            raise ImmichNotFound(f"Not found: {label} ({msg or 'no such item'})", 404)
        if code == 400:
            raise ImmichError(f"Immich rejected {label}: {msg}", 400)
        raise ImmichError(f"Immich error {code} on {label}: {msg}", code)

    # ------------------------------------------------------------ server

    def ping(self) -> bool:
        res = self._call("ping")
        return isinstance(res, dict) and res.get("res") == "pong"

    def version(self) -> tuple[int, int, int]:
        with self._version_lock:
            if self._version is None:
                v = self._call("version")
                self._version = (int(v["major"]), int(v["minor"]), int(v["patch"]))
            return self._version

    @property
    def modern_search(self) -> bool:
        """True when the server supports `filter` + `cursor` search (Immich >= 3.2)."""
        return self.version() >= (3, 2, 0)

    def me(self) -> dict:
        return self._call("me")

    def key_permissions(self) -> list[str] | None:
        try:
            res = self._call("api_key_me")
        except ImmichNotFound:
            return None  # very old server, or session token instead of key
        return list(res.get("permissions") or [])

    def check(self) -> dict:
        """Health summary for the UI. Never raises."""
        out: dict[str, Any] = {"url": self.base_url, "ok": False, "version": None, "user": None,
                               "missing_permissions": [], "missing_optional": [], "spec_problems": [], "error": None}
        try:
            self.ping()
            out["version"] = ".".join(map(str, self.version()))
            perms = self.key_permissions()
            if perms is not None and "all" not in perms:
                out["missing_permissions"] = [p for p in REQUIRED_PERMISSIONS if p not in perms]
                out["missing_optional"] = [p for p in OPTIONAL_PERMISSIONS if p not in perms]
            me = self.me()
            out["user"] = me.get("name") or me.get("email")
            out["spec_problems"] = self.verify_spec()
            required_gone = [p for p in out["spec_problems"] if "(required)" in p or "needs permission" in p]
            out["ok"] = not out["missing_permissions"] and not required_gone
            if out["missing_permissions"]:
                out["error"] = "API key missing permission " + ", ".join(out["missing_permissions"])
            elif required_gone:
                out["error"] = "This Immich version differs from what Pet Tagger expects: " + "; ".join(required_gone)
        except ImmichError as e:
            out["error"] = e.message
        return out

    # ------------------------------------------------------------ search

    def _filter(self, *, created_after: datetime | None, taken_after: datetime | None,
                person_id: str | None, album_id: str | None = None, media: str | None = "IMAGE") -> dict:
        flt: dict[str, Any] = {"visibility": {"in": ["timeline", "archive"]}}
        if media:
            flt["type"] = {"eq": media}
        if created_after:
            flt["createdAt"] = {"gt": iso(created_after)}
        if taken_after:
            flt["takenAt"] = {"gte": iso(taken_after)}
        if person_id:
            flt["personIds"] = {"any": [person_id]}
        if album_id:
            flt["albumIds"] = {"any": [album_id]}
        return flt

    def _legacy_filter(self, *, created_after: datetime | None, taken_after: datetime | None,
                       person_id: str | None, album_id: str | None = None, media: str | None = "IMAGE") -> dict:
        body: dict[str, Any] = {}
        if media:
            body["type"] = media
        if created_after:
            body["createdAfter"] = iso(created_after)
        if taken_after:
            body["takenAfter"] = iso(taken_after)
        if person_id:
            body["personIds"] = [person_id]
        if album_id:
            body["albumIds"] = [album_id]
        return body

    def iter_assets(
        self,
        *,
        created_after: datetime | None = None,
        taken_after: datetime | None = None,
        person_id: str | None = None,
        album_id: str | None = None,
        media: str | None = "IMAGE",
        with_people: bool = True,
        page_size: int = 250,
        newest_first: bool = False,
    ) -> Iterator[dict]:
        """Yield assets matching the filters, page by page. media: 'IMAGE', 'VIDEO' or None (all)."""
        kw = dict(created_after=created_after, taken_after=taken_after, person_id=person_id,
                  album_id=album_id, media=media)
        direction = "desc" if newest_first else "asc"
        if self.modern_search:
            body: dict[str, Any] = {
                "filter": self._filter(**kw),
                "orderBy": {"field": "fileCreatedAt", "direction": direction},
                "size": page_size,
                "withPeople": with_people,
            }
            while True:
                res = self._call("search_metadata", json=body)
                page = res["assets"]
                items = page.get("items") or []
                yield from items
                cursor = page.get("nextCursor")
                if not cursor or not items:
                    return
                body["cursor"] = cursor
        else:
            body = {**self._legacy_filter(**kw), "order": direction, "size": page_size,
                    "withPeople": with_people, "page": 1}
            while True:
                res = self._call("search_metadata", json=body)
                page = res["assets"]
                items = page.get("items") or []
                yield from items
                nxt = page.get("nextPage")
                if not nxt or not items:
                    return
                body["page"] = int(nxt)

    def count_assets(self, *, created_after: datetime | None = None, taken_after: datetime | None = None,
                     person_id: str | None = None, media: str | None = "IMAGE") -> int | None:
        """Total matching assets, or None if the server/key can't tell us (progress becomes indeterminate)."""
        kw = dict(created_after=created_after, taken_after=taken_after, person_id=person_id, media=media)
        body = {"filter": self._filter(**kw)} if self.modern_search else self._legacy_filter(**kw)
        try:
            return int(self._call("search_statistics", json=body)["total"])
        except (ImmichError, KeyError, TypeError, ValueError) as e:
            log.info("search/statistics unavailable: %s", e)
            return None

    def person_asset_ids(self, person_id: str) -> set[str]:
        """Every photo and video assigned to a person."""
        return {a["id"] for a in self.iter_assets(person_id=person_id, media=None, with_people=False, page_size=1000)}

    # ------------------------------------------------------------ albums

    def get_album(self, album_id: str) -> dict:
        return self._call("album_get", path_params={"id": album_id})

    def create_album(self, name: str, asset_ids: list[str] | None = None) -> dict:
        body: dict[str, Any] = {"albumName": name}
        if asset_ids:
            body["assetIds"] = asset_ids
        return self._call("album_create", json=body)

    def update_album(self, album_id: str, *, name: str | None = None, thumbnail_asset_id: str | None = None) -> dict:
        body: dict[str, Any] = {}
        if name:
            body["albumName"] = name
        if thumbnail_asset_id:
            body["albumThumbnailAssetId"] = thumbnail_asset_id
        return self._call("album_update", path_params={"id": album_id}, json=body)

    def delete_album(self, album_id: str) -> None:
        """Deletes the album only. Immich keeps every photo and video that was in it."""
        self._call("album_delete", path_params={"id": album_id})

    def album_asset_ids(self, album_id: str) -> set[str]:
        """Current contents of an album (GET /albums/{id} no longer lists assets in Immich 3.x)."""
        return {a["id"] for a in self.iter_assets(album_id=album_id, media=None, with_people=False, page_size=1000)}

    def add_to_album(self, album_id: str, asset_ids: list[str]) -> list[str]:
        """Add assets; returns the ids that were newly added (not 'duplicate' ones already there)."""
        if not asset_ids:
            return []
        res = self._call("album_add", path_params={"id": album_id}, json={"ids": asset_ids}) or []
        return [r["id"] for r in res if r.get("success")]

    def remove_from_album(self, album_id: str, asset_ids: list[str]) -> dict[str, str | None]:
        """Remove assets from an album (never deletes them). {asset_id: error or None}."""
        if not asset_ids:
            return {}
        res = self._call("album_remove", path_params={"id": album_id}, json={"ids": asset_ids}) or []
        return bulk_result(res, asset_ids)

    def smart_search(self, *, query: str | None = None, query_asset_id: str | None = None,
                     size: int = 200, media: str | None = "IMAGE") -> list[dict]:
        """CLIP search using Immich's own smart search (needs Immich machine learning enabled)."""
        body: dict[str, Any] = {"size": size}
        if query:
            body["query"] = query
        if query_asset_id:
            body["queryAssetId"] = query_asset_id
        if media and self.modern_search:
            body["filter"] = {"type": {"eq": media}}
        elif media:
            body["type"] = media
        res = self._call("search_smart", json=body)
        return res["assets"].get("items") or []

    # ------------------------------------------------------------ assets

    def get_asset(self, asset_id: str) -> dict:
        return self._call("asset_get", path_params={"id": asset_id})

    def thumbnail(self, asset_id: str, size: str = "preview") -> bytes:
        """size: 'thumbnail' (small webp) or 'preview' (~1440px jpeg)."""
        return self._call("asset_thumbnail", path_params={"id": asset_id}, params={"size": size}, raw=True)

    # ------------------------------------------------------------ people

    def list_people(self) -> list[dict]:
        people: list[dict] = []
        page = 1
        while True:
            res = self._call("people_list", params={"withHidden": "true", "size": 500, "page": page})
            batch = res.get("people") or []
            people.extend(batch)
            if not res.get("hasNextPage") or not batch:
                return people
            page += 1

    def get_person(self, person_id: str) -> dict:
        return self._call("person_get", path_params={"id": person_id})

    def create_person(self, name: str) -> dict:
        return self._call("person_create", json={"name": name})

    def update_person(self, person_id: str, *, name: str | None = None,
                      feature_face_asset_id: str | None = None) -> dict:
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if feature_face_asset_id:
            body["featureFaceAssetId"] = feature_face_asset_id
        return self._call("person_update", path_params={"id": person_id}, json=body)

    def delete_person(self, person_id: str) -> None:
        """Deletes the person only. Immich keeps every asset; the faces just become unassigned."""
        self._call("person_delete", path_params={"id": person_id}, json={})

    def person_thumbnail(self, person_id: str) -> bytes:
        return self._call("person_thumbnail", path_params={"id": person_id}, raw=True)

    # ------------------------------------------------------------ faces

    def list_faces(self, asset_id: str) -> list[dict]:
        return self._call("faces_list", params={"id": asset_id}) or []

    def create_face(self, *, asset_id: str, person_id: str, image_width: int, image_height: int,
                    x: int, y: int, width: int, height: int) -> str | None:
        """Draw a manual 'face' box (in image_width x image_height pixel space) and assign it to a person.

        Immich answers 201 with an empty body, so we find the new face's id by comparing the asset's
        faces before and after. Returns None only if Immich didn't list the new face."""
        before = {f["id"] for f in self.list_faces(asset_id)}
        self._call("face_create", json={
            "assetId": asset_id,
            "personId": person_id,
            "imageWidth": int(image_width),
            "imageHeight": int(image_height),
            "x": int(x),
            "y": int(y),
            "width": int(width),
            "height": int(height),
        })
        new = [f for f in self.list_faces(asset_id)
               if f["id"] not in before and (f.get("person") or {}).get("id") == person_id]
        return new[0]["id"] if new else None

    def find_face(self, asset_id: str, person_id: str, box: list[float]) -> str | None:
        """The face on asset_id assigned to person_id that best overlaps a normalised box."""
        best, best_iou = None, 0.0
        for f in self.list_faces(asset_id):
            if (f.get("person") or {}).get("id") != person_id or not f.get("imageWidth"):
                continue
            W, H = f["imageWidth"], f["imageHeight"]
            fb = [f["boundingBoxX1"] / W, f["boundingBoxY1"] / H, f["boundingBoxX2"] / W, f["boundingBoxY2"] / H]
            ix = max(0.0, min(fb[2], box[2]) - max(fb[0], box[0]))
            iy = max(0.0, min(fb[3], box[3]) - max(fb[1], box[1]))
            union = (fb[2] - fb[0]) * (fb[3] - fb[1]) + (box[2] - box[0]) * (box[3] - box[1]) - ix * iy
            score = ix * iy / union if union > 0 else 0.0
            if score > best_iou:
                best, best_iou = f["id"], score
        return best if best_iou > 0.3 else None

    def delete_face(self, face_id: str) -> None:
        """Hard-delete a face box. Only ever called for boxes Pet Tagger created itself."""
        self._call("face_delete", path_params={"id": face_id}, json={"force": True})

    # ------------------------------------------------------------ live spec

    def server_spec(self) -> dict:
        """The OpenAPI spec published by the connected Immich server at /api/spec.json."""
        return self._call("openapi_spec")

    def verify_spec(self) -> list[str]:
        """Compare ENDPOINTS with the connected server's own spec. Returns readable mismatches
        (empty = all good). Never raises."""
        try:
            spec = self.server_spec()
        except ImmichError as e:
            return [f"Couldn't read the server's API spec: {e.message}"]
        problems = []
        for name, ep in ENDPOINTS.items():
            if not ep.in_spec:
                continue
            op = (spec.get("paths", {}).get(ep.path) or {}).get(ep.method.lower())
            if op is None:
                level = "optional feature" if ep.optional else "required"
                problems.append(f"{ep.method} /api{ep.path} is missing on this Immich server ({level})")
            elif op.get("x-immich-permission") != ep.permission:
                problems.append(f"{ep.method} /api{ep.path} needs permission {op.get('x-immich-permission')!r} "
                                f"on this server, not {ep.permission!r}")
        return problems

    # ------------------------------------------------------------ tags

    def ensure_tag(self, name: str) -> str:
        res = self._call("tags_upsert", json={"tags": [name]}) or []
        for t in res:
            if t.get("value") == name or t.get("name") == name:
                return t["id"]
        if res:
            return res[-1]["id"]
        raise ImmichError(f"Immich didn't return the tag {name!r}")

    def tag_assets(self, tag_id: str, asset_ids: list[str]) -> list[str]:
        """Tag assets; returns the ids that were newly tagged (not ones that already had the tag)."""
        if not asset_ids:
            return []
        res = self._call("tag_assets", path_params={"id": tag_id}, json={"ids": asset_ids}) or []
        return [r["id"] for r in res if r.get("success")]

    def untag_assets(self, tag_id: str, asset_ids: list[str]) -> dict[str, str | None]:
        """Remove a tag. Returns {asset_id: error or None}; 'not_found' counts as success."""
        if not asset_ids:
            return {}
        res = self._call("tag_unassign", path_params={"id": tag_id}, json={"ids": asset_ids}) or []
        return bulk_result(res, asset_ids)


def bulk_result(res: list[dict], asset_ids: list[str]) -> dict[str, str | None]:
    """Map Immich BulkIdResponseDto[] to {id: error}. Already-gone items ('not_found') count as success."""
    out: dict[str, str | None] = {a: None for a in asset_ids}
    for r in res:
        if not r.get("success") and r.get("error") not in ("not_found", "duplicate"):
            out[r["id"]] = r.get("errorMessage") or r.get("error") or "failed"
    return out


def person_ids(asset: dict) -> set[str]:
    return {p["id"] for p in (asset.get("people") or []) if p.get("id")}


# Shared instance, built from settings at import time.
from .config import settings as _settings  # noqa: E402

client = ImmichClient(_settings.immich_url, _settings.immich_api_key)
