"""Retries and error messages of the Immich client."""

from __future__ import annotations

import httpx
import numpy as np
import pytest

from app.immich import (ImmichAuthError, ImmichClient, ImmichConnectionError, ImmichError, ImmichNotFound,
                        ImmichPermissionError, iso)


def make(handler, **kw) -> ImmichClient:
    return ImmichClient("http://immich-server:2283", kw.pop("key", "k"), transport=httpx.MockTransport(handler),
                        backoff=0, **kw)


def test_retries_transient_errors_then_succeeds():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503, json={"message": "starting"})
        return httpx.Response(200, json={"res": "pong"})

    assert make(handler).ping()
    assert len(calls) == 3


def test_gives_up_after_retries():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(502, text="bad gateway")

    with pytest.raises(ImmichError, match="502"):
        make(handler, retries=2).ping()
    assert len(calls) == 3


def test_unreachable_server_message():
    def handler(req):
        raise httpx.ConnectError("Name or service not known", request=req)

    with pytest.raises(ImmichConnectionError, match=r"Can't reach Immich at http://immich-server:2283"):
        make(handler, retries=1).ping()


def test_timeout_message():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(ImmichConnectionError, match="timed out"):
        make(handler, retries=0).ping()


def test_missing_permission_message_uses_server_permission():
    def handler(req):
        return httpx.Response(403, json={"message": "Missing required permission: person.create",
                                         "error": "Forbidden", "statusCode": 403})

    with pytest.raises(ImmichPermissionError) as e:
        make(handler).create_person("Rex")
    assert e.value.permission == "person.create"
    assert "API key missing permission person.create" in str(e.value)


def test_missing_permission_falls_back_to_documented_permission():
    def handler(req):
        if req.method == "GET":  # create_face lists the asset's faces first
            return httpx.Response(200, json=[])
        return httpx.Response(403, json={"message": "Forbidden"})

    with pytest.raises(ImmichPermissionError, match="missing permission face.create"):
        make(handler).create_face(asset_id="a", person_id="p", image_width=10, image_height=10,
                                  x=0, y=0, width=5, height=5)


def test_bad_key_message():
    with pytest.raises(ImmichAuthError, match="rejected the API key"):
        make(lambda req: httpx.Response(401, json={"message": "Invalid API key"})).me()


def test_missing_key_fails_before_any_request():
    def handler(req):  # pragma: no cover
        raise AssertionError("should not be called")

    with pytest.raises(ImmichAuthError, match="IMMICH_API_KEY is not set"):
        make(handler, key="").me()


def test_404_and_400():
    with pytest.raises(ImmichNotFound):
        make(lambda r: httpx.Response(404, json={"message": "Person not found"})).get_person("x")
    with pytest.raises(ImmichError, match="Immich rejected POST /api/search/smart: Smart search is not enabled"):
        c = make(lambda r: httpx.Response(400, json={"message": ["Smart search is not enabled"]})
                 if r.url.path.endswith("/smart")
                 else httpx.Response(200, json={"major": 3, "minor": 4, "patch": 2}))
        c.smart_search(query="cat")


def test_check_never_raises():
    def handler(req):
        raise httpx.ConnectError("refused", request=req)

    out = make(handler, retries=0).check()
    assert out["ok"] is False and "Can't reach Immich" in out["error"]


def test_iso_format():
    from datetime import datetime, timezone
    assert iso(datetime(2025, 3, 4, 5, 6, 7, 891000, tzinfo=timezone.utc)) == "2025-03-04T05:06:07.891Z"


def test_classifier_separates_pets():
    from app.ml.classifier import PetClassifier

    rng = np.random.default_rng(0)
    centers = {1: rng.normal(size=512), 2: rng.normal(size=512), None: rng.normal(size=512)}

    def sample(c, n):
        v = centers[c] + rng.normal(scale=0.6, size=(n, 512))
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    data = [(1, v) for v in sample(1, 15)] + [(2, v) for v in sample(2, 15)] + [(None, v) for v in sample(None, 30)]
    clf = PetClassifier().fit([("ref" if p else "neg", p, v.astype(np.float32)) for p, v in data])
    probs = clf.predict(np.vstack([sample(1, 5), sample(2, 5), sample(None, 5)]))
    assert clf.pet_ids == [1, 2]
    assert (probs[:5, 0] > 0.8).all() and (probs[5:10, 1] > 0.8).all()
    assert (probs[10:].max(axis=1) < 0.5).all()


def test_classifier_similarity_fallback_with_single_pet():
    from app.ml.classifier import PetClassifier

    rng = np.random.default_rng(1)
    base = rng.normal(size=512)
    refs = [(1, (base + rng.normal(scale=0.3, size=512))) for _ in range(5)]
    refs = [(p, (v / np.linalg.norm(v)).astype(np.float32)) for p, v in refs]
    clf = PetClassifier().fit([("ref", p, v) for p, v in refs])
    same = refs[0][1]
    other = rng.normal(size=512).astype(np.float32)
    other /= np.linalg.norm(other)
    p = clf.predict(np.vstack([same, other]))[:, 0]
    assert p[0] > 0.9 and p[1] < 0.1
