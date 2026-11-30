"""FastAPI entry point: API + static UI + background poller."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, db
from .config import settings
from .poller import poller
from .routes import immich_health, router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pet_tagger")

STATIC = Path(__file__).resolve().parent.parent / "static"


def _warm_up() -> None:
    """Check Immich and pre-download models in the background so the first click is fast."""
    h = immich_health(force=True)
    if h.get("error"):
        log.warning("Immich check: %s", h["error"])
    else:
        log.info("Connected to Immich %s at %s as %s", h.get("version"), settings.immich_url, h.get("user"))
    try:
        from .ml.detector import detector
        from .ml.embedder import embedder

        detector.load()
        embedder.load()
    except Exception:
        log.exception("Model warm-up failed (will retry on first use)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    from .audit import prune

    prune()
    log.info("Pet Tagger %s, data in %s", __version__, settings.data_dir)
    if not settings.immich_api_key:
        log.warning("IMMICH_API_KEY is not set")
    threading.Thread(target=_warm_up, name="warm-up", daemon=True).start()
    poller.start()
    yield
    poller.stop()


app = FastAPI(title="Pet Tagger for Immich", version=__version__, lifespan=lifespan)
app.include_router(router)


@app.middleware("http")
async def revalidate_static(request, call_next):
    """Make browsers re-check UI files (cheap 304s via ETag) so an update never shows a stale UI."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
