import json
import os
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SPEC_VERSION = os.getenv("IMMICH_SPEC_VERSION", "v3.4.2")
SPEC_URL = f"https://raw.githubusercontent.com/immich-app/immich/{SPEC_VERSION}/open-api/immich-openapi-specs.json"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A fresh, migrated database in a temp folder (settings is frozen, so patch it directly)."""
    from app import config, db

    object.__setattr__(config.settings, "data_dir", tmp_path)
    db.init()
    yield tmp_path


@pytest.fixture
def immich(monkeypatch, data_dir):
    """In-memory Immich + fake detector/embedder."""
    from app.immich import client

    from tests.fakes import FakeImmich, fake_features

    fake = FakeImmich()
    fake.install(monkeypatch, client)
    fake_features(monkeypatch)
    return fake


@pytest.fixture
def job():
    from app.jobs import Job

    return Job(kind="test", label="test")


@pytest.fixture(scope="session")
def spec() -> dict:
    """Immich's official OpenAPI spec (downloaded once, cached in tests/.cache)."""
    path = os.getenv("IMMICH_OPENAPI_SPEC")
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    cache = ROOT / "tests" / ".cache" / f"immich-openapi-{SPEC_VERSION}.json"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(SPEC_URL, timeout=30) as r:
                cache.write_bytes(r.read())
        except OSError as e:
            pytest.skip(f"Couldn't download the Immich OpenAPI spec ({e}); set IMMICH_OPENAPI_SPEC to a local copy")
    return json.loads(cache.read_text(encoding="utf-8"))
