"""Check the Immich client against Immich's official OpenAPI spec.

1. Every endpoint in ENDPOINTS exists with that method, and the permission we
   document matches the spec's `x-immich-permission`.
2. We drive every client method through a mock transport that validates each
   real request (path, method, query params, JSON body: field names, types,
   enums, required fields and date/uuid patterns) against the spec, for both the
   modern (>= 3.2, filter + cursor) and legacy search styles.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from app.immich import ENDPOINTS, ImmichClient

# ---------------------------------------------------------------- mini OpenAPI validator


def resolve(spec: dict, schema: dict) -> dict:
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = spec["components"]["schemas"][name]
    return schema


def validate(spec: dict, value, schema: dict, where: str, errors: list[str]) -> None:
    schema = resolve(spec, schema)
    if "allOf" in schema:
        for s in schema["allOf"]:
            validate(spec, value, s, where, errors)
        return
    if value is None:
        if not schema.get("nullable"):
            errors.append(f"{where}: null not allowed")
        return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{where}: {value!r} not in enum {schema['enum']}")
    t = schema.get("type")
    if t == "object" or "properties" in schema:
        if not isinstance(value, dict):
            errors.append(f"{where}: expected object, got {type(value).__name__}")
            return
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                errors.append(f"{where}: missing required field {k!r}")
        for k, v in value.items():
            if k not in props:
                if schema.get("additionalProperties") is True or isinstance(schema.get("additionalProperties"), dict):
                    continue
                errors.append(f"{where}: unknown field {k!r} (allowed: {sorted(props)})")
                continue
            if props[k].get("deprecated") or props[k].get("x-immich-state") == "Deprecated":
                pass  # allowed, used on purpose for older servers
            validate(spec, v, props[k], f"{where}.{k}", errors)
    elif t == "array":
        if not isinstance(value, list):
            errors.append(f"{where}: expected array")
            return
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{where}: needs at least {schema['minItems']} items")
        for i, v in enumerate(value):
            validate(spec, v, schema.get("items", {}), f"{where}[{i}]", errors)
    elif t == "string":
        if not isinstance(value, str):
            errors.append(f"{where}: expected string, got {value!r}")
        elif "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{where}: {value!r} doesn't match pattern")
    elif t == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            errors.append(f"{where}: expected integer, got {value!r}")
        else:
            if "minimum" in schema and value < schema["minimum"]:
                errors.append(f"{where}: {value} < minimum {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                errors.append(f"{where}: {value} > maximum {schema['maximum']}")
    elif t == "boolean" and not isinstance(value, bool):
        errors.append(f"{where}: expected boolean")


def match_path(spec: dict, path: str) -> tuple[str, dict] | None:
    for template, ops in spec["paths"].items():
        rx = "^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(template)) + "$"
        if re.match(rx, path):
            return template, ops
    return None


def coerce_query(value: str, schema: dict):
    t = schema.get("type")
    if t == "integer":
        return int(value)
    if t == "boolean":
        assert value in ("true", "false"), f"boolean query param must be true/false, got {value!r}"
        return value == "true"
    return value


# ---------------------------------------------------------------- fake Immich

U = lambda: str(uuid.uuid4())  # noqa: E731
ASSET_ID, PERSON_ID, TAG_ID, FACE_ID, USER_ID, ALBUM_ID = U(), U(), U(), U(), U(), U()


def album(name="Chewbacca"):
    return {"id": ALBUM_ID, "albumName": name, "albumThumbnailAssetId": None, "albumUsers": [], "assetCount": 1,
            "createdAt": "x", "description": "", "hasSharedLink": False, "isActivityEnabled": True,
            "shared": False, "updatedAt": "x"}


def person(pid=PERSON_ID, name="Chewbacca"):
    return {"id": pid, "name": name, "birthDate": None, "isHidden": False, "thumbnailPath": "",
            "otherPeople": [], "sharedBy": [], "sharedWith": []}


def asset(aid=None):
    return {"id": aid or U(), "type": "IMAGE", "createdAt": "2025-06-01T10:00:00.000Z",
            "fileCreatedAt": "2025-05-30T09:00:00.000Z", "localDateTime": "2025-05-30T11:00:00.000Z",
            "width": 4000, "height": 3000, "people": [person()]}


class FakeImmich:
    def __init__(self, spec: dict, version: tuple[int, int, int]):
        self.spec = spec
        self.version = version
        self.errors: list[str] = []
        self.seen: list[str] = []
        self.search_calls = 0
        self.people_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith("/api/"), request.url.path
        path = request.url.path[len("/api"):]
        if path == "/spec.json":  # the live spec document itself (Immich serves it at /api/spec.json)
            self.seen.append("GET /spec.json")
            return httpx.Response(200, json=self.spec)
        method = request.method.lower()
        m = match_path(self.spec, path)
        if not m:
            self.errors.append(f"{request.method} {path}: path not in spec")
            return httpx.Response(404, json={"message": "not found"})
        template, ops = m
        op = ops.get(method)
        if not op:
            self.errors.append(f"{request.method} {template}: method not in spec")
            return httpx.Response(405)
        self.seen.append(f"{request.method} {template}")
        where = f"{request.method} {template}"

        # API key header
        if op.get("security") is not None and "x-api-key" not in request.headers:
            self.errors.append(f"{where}: missing x-api-key header")

        # query params
        declared = {p["name"]: p for p in op.get("parameters", []) if p["in"] == "query"}
        for k, v in request.url.params.multi_items():
            if k not in declared:
                self.errors.append(f"{where}: unknown query param {k!r}")
            else:
                try:
                    validate(self.spec, coerce_query(v, declared[k]["schema"]), declared[k]["schema"],
                             f"{where}?{k}", self.errors)
                except (AssertionError, ValueError) as e:
                    self.errors.append(f"{where}?{k}: {e}")

        # body
        body = json.loads(request.content) if request.content else None
        rb = op.get("requestBody")
        if rb:
            schema = rb["content"]["application/json"]["schema"]
            if body is None and rb.get("required"):
                self.errors.append(f"{where}: request body required")
            elif body is not None:
                validate(self.spec, body, schema, where, self.errors)
        elif body:
            self.errors.append(f"{where}: sends a body but the spec defines none")

        return self.respond(request.method, template, body)

    def respond(self, method: str, template: str, body) -> httpx.Response:
        key = f"{method} {template}"
        maj, mi, pa = self.version
        if key == "GET /server/ping":
            return httpx.Response(200, json={"res": "pong"})
        if key == "GET /server/version":
            return httpx.Response(200, json={"major": maj, "minor": mi, "patch": pa, "prerelease": None, "featureLevel": 0})
        if key == "GET /api-keys/me":
            return httpx.Response(200, json={"id": U(), "name": "pet", "createdAt": "x", "updatedAt": "x",
                                             "permissions": ["asset.read", "asset.view"]})
        if key == "GET /users/me":
            return httpx.Response(200, json={"id": USER_ID, "name": "Me", "email": "me@example.com"})
        if key == "POST /search/metadata":
            self.search_calls += 1
            first = "cursor" not in body and body.get("page", 1) == 1
            items = [asset(), asset()] if first else [asset()]
            return httpx.Response(200, json={"albums": {"items": [], "count": 0, "total": 0, "facets": []},
                                             "assets": {"items": items, "count": len(items), "total": len(items),
                                                        "facets": [],
                                                        "nextCursor": "c2" if first else None,
                                                        "nextPage": "2" if first else None}})
        if key == "POST /search/smart":
            return httpx.Response(200, json={"albums": {"items": [], "count": 0, "total": 0, "facets": []},
                                             "assets": {"items": [asset()], "count": 1, "total": 1, "facets": [],
                                                        "nextPage": None, "nextCursor": None}})
        if key == "POST /search/statistics":
            return httpx.Response(200, json={"total": 3})
        if key == "GET /assets/{id}":
            return httpx.Response(200, json=asset(ASSET_ID))
        if key in ("GET /assets/{id}/video/playback", "GET /assets/{id}/original"):
            return httpx.Response(200, content=b"MP4 " * 3 + b"0" * 4096)
        if key in ("GET /assets/{id}/thumbnail", "GET /people/{id}/thumbnail"):
            return httpx.Response(200, content=b"\xff\xd8\xff fakejpeg", headers={"content-type": "image/jpeg"})
        if key == "GET /people":
            self.people_calls += 1
            return httpx.Response(200, json={"people": [person(U(), f"p{self.people_calls}")], "total": 2, "hidden": 0,
                                             "hasNextPage": self.people_calls == 1})
        if key in ("GET /people/{id}", "PUT /people/{id}"):
            return httpx.Response(200, json=person())
        if key == "POST /people":
            return httpx.Response(201, json=person(U(), body.get("name")))
        if key == "DELETE /people/{id}":
            return httpx.Response(204)
        if key == "GET /faces":
            return httpx.Response(200, json=[{"id": FACE_ID, "imageWidth": 1440, "imageHeight": 1080,
                                              "boundingBoxX1": 10, "boundingBoxY1": 20, "boundingBoxX2": 300,
                                              "boundingBoxY2": 400, "person": person()}])
        if key == "POST /faces":
            return httpx.Response(201)
        if key == "DELETE /faces/{id}":
            return httpx.Response(204)
        if key == "POST /albums":
            return httpx.Response(201, json=album(body["albumName"]))
        if key in ("GET /albums/{id}", "PATCH /albums/{id}"):
            return httpx.Response(200, json=album())
        if key == "DELETE /albums/{id}":
            return httpx.Response(204)
        if key == "PUT /albums/{id}/assets":
            return httpx.Response(200, json=[{"id": i, "success": True} for i in body["ids"]])
        if key == "DELETE /albums/{id}/assets":
            return httpx.Response(200, json=[{"id": i, "success": True} for i in body["ids"]])
        if key == "DELETE /tags/{id}/assets":
            return httpx.Response(200, json=[{"id": i, "success": False, "error": "not_found"} for i in body["ids"]])
        if key == "PUT /tags":
            return httpx.Response(200, json=[{"id": TAG_ID, "name": "pets", "value": "pets",
                                              "createdAt": "x", "updatedAt": "x"}])
        if key == "PUT /tags/{id}/assets":
            return httpx.Response(200, json=[{"id": ASSET_ID, "success": True}])
        return httpx.Response(500, json={"message": f"fake has no handler for {key}"})


# ---------------------------------------------------------------- tests


def test_endpoints_exist_with_documented_permissions(spec):
    problems = []
    for name, ep in ENDPOINTS.items():
        if not ep.in_spec:
            continue
        ops = spec["paths"].get(ep.path)
        if ops is None:
            problems.append(f"{name}: path {ep.path} not in spec")
            continue
        op = ops.get(ep.method.lower())
        if op is None:
            problems.append(f"{name}: {ep.method} {ep.path} not in spec")
            continue
        if op.get("deprecated"):
            problems.append(f"{name}: {ep.method} {ep.path} is deprecated in the spec")
        spec_perm = op.get("x-immich-permission")
        if spec_perm != ep.permission:
            problems.append(f"{name}: we document permission {ep.permission!r}, spec says {spec_perm!r}")
    assert not problems, "\n".join(problems)


def test_permissions_are_valid_enum_values(spec):
    valid = set(spec["components"]["schemas"]["Permission"]["enum"])
    used = {ep.permission for ep in ENDPOINTS.values() if ep.permission}
    assert used <= valid, used - valid


@pytest.mark.parametrize("version", [(3, 4, 2), (3, 2, 0), (2, 5, 6), (1, 135, 3)],
                         ids=["v3.4.2-modern", "v3.2.0-modern", "v2.5.6-legacy", "v1.135.3-legacy"])
def test_every_request_matches_spec(spec, version, tmp_path):
    fake = FakeImmich(spec, version)
    c = ImmichClient("http://immich-server:2283", "test-key", transport=httpx.MockTransport(fake), backoff=0)
    since = datetime(2025, 1, 1, tzinfo=timezone.utc)

    assert c.ping()
    assert c.version() == version
    assert c.modern_search == (version >= (3, 2, 0))
    health = c.check()
    assert health["version"] == ".".join(map(str, version))
    assert "person.create" in health["missing_permissions"]

    assert len(list(c.iter_assets(created_after=since))) == 3  # two pages
    assert len(list(c.iter_assets(taken_after=since, person_id=PERSON_ID, newest_first=True, page_size=1000))) == 3
    assert c.count_assets(taken_after=since) == 3
    assert c.smart_search(query="black cat", size=250)
    assert c.smart_search(query_asset_id=ASSET_ID, size=100)
    assert c.get_asset(ASSET_ID)["id"] == ASSET_ID
    assert c.thumbnail(ASSET_ID, "preview").startswith(b"\xff\xd8")
    assert c.thumbnail(ASSET_ID, "thumbnail")
    assert len(c.list_people()) == 2  # two pages
    assert c.get_person(PERSON_ID)["id"] == PERSON_ID
    assert c.create_person("Chewbacca")["name"] == "Chewbacca"
    c.update_person(PERSON_ID, name="Chewie")
    c.update_person(PERSON_ID, feature_face_asset_id=ASSET_ID)
    c.delete_person(PERSON_ID)
    assert c.person_thumbnail(PERSON_ID)
    assert c.list_faces(ASSET_ID)[0]["id"] == FACE_ID
    c.create_face(asset_id=ASSET_ID, person_id=PERSON_ID, image_width=1440, image_height=1080,
                  x=100, y=120, width=400, height=380)
    assert c.ensure_tag("pets") == TAG_ID
    assert c.tag_assets(TAG_ID, [ASSET_ID]) == [ASSET_ID]
    assert c.untag_assets(TAG_ID, [ASSET_ID]) == {ASSET_ID: None}  # not_found counts as success
    assert c.find_face(ASSET_ID, PERSON_ID, [0.0, 0.0, 0.3, 0.4]) == FACE_ID
    c.delete_face(FACE_ID)
    assert c.create_album("Chewbacca", [ASSET_ID])["id"] == ALBUM_ID
    assert c.get_album(ALBUM_ID)["assetCount"] == 1
    c.update_album(ALBUM_ID, name="Chewie", thumbnail_asset_id=ASSET_ID)
    assert len(c.album_asset_ids(ALBUM_ID)) == 3  # search with an album filter, all media types
    assert len(c.person_asset_ids(PERSON_ID)) == 3
    assert c.add_to_album(ALBUM_ID, [ASSET_ID]) == [ASSET_ID]
    assert c.remove_from_album(ALBUM_ID, [ASSET_ID]) == {ASSET_ID: None}
    c.delete_album(ALBUM_ID)
    assert c.download_video(ASSET_ID, tmp_path / "v.mp4") == 4108
    assert c.download("asset_original", tmp_path / "o.mp4", path_params={"id": ASSET_ID}) == 4108
    assert c.verify_spec() == []  # client matches the server's own /api/spec.json

    assert not fake.errors, "Requests that don't match the Immich spec:\n" + "\n".join(fake.errors)
    used = {f"{e.method} {e.path}" for e in ENDPOINTS.values() if e.in_spec}
    assert used <= set(fake.seen), f"endpoints not exercised: {used - set(fake.seen)}"


def test_modern_search_uses_filter_and_cursor(spec):
    sent = []

    def capture(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/search/metadata"):
            sent.append(json.loads(req.content))
        return FakeImmich(spec, (3, 4, 2))(req)

    c = ImmichClient("http://x", "k", transport=httpx.MockTransport(capture), backoff=0)
    list(c.iter_assets(created_after=datetime(2025, 1, 1, tzinfo=timezone.utc)))
    assert sent[0]["filter"]["createdAt"] == {"gt": "2025-01-01T00:00:00.000Z"}
    assert sent[0]["filter"]["type"] == {"eq": "IMAGE"}
    assert "page" not in sent[0] and "createdAfter" not in sent[0]
    assert sent[1]["cursor"] == "c2"


def test_verify_spec_reports_missing_and_changed_endpoints(spec):
    import copy

    changed = copy.deepcopy(spec)
    del changed["paths"]["/faces"]["post"]
    changed["paths"]["/people"]["get"]["x-immich-permission"] = "person.list"

    def handler(req):
        return httpx.Response(200, json=changed)

    problems = ImmichClient("http://x", "k", transport=httpx.MockTransport(handler), backoff=0).verify_spec()
    assert "POST /api/faces is missing on this Immich server (required)" in problems
    assert any("GET /api/people needs permission 'person.list'" in p for p in problems)


def test_video_download_falls_back_to_original_and_streams(tmp_path):
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/video/playback"):
            return httpx.Response(500, json={"message": "transcode missing"})
        return httpx.Response(200, content=b"x" * (3 << 20))

    c = ImmichClient("http://x", "k", transport=httpx.MockTransport(handler), backoff=0, retries=0)
    assert c.download_video("a1", tmp_path / "v") == 3 << 20
    assert calls == ["/api/assets/a1/video/playback", "/api/assets/a1/original"]
    with pytest.raises(Exception, match="larger than 1 MB"):
        c.download("asset_original", tmp_path / "big", path_params={"id": "a1"}, max_bytes=1 << 20)
