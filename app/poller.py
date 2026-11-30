"""Background poller: every POLL_INTERVAL seconds, scan photos uploaded since the saved cursor."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from . import db
from .config import settings
from .jobs import Busy, runner
from .ml.classifier import get_classifier

log = logging.getLogger("pet_tagger.poller")


class Poller:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.next_run: float | None = None
        self.last_run: float | None = None
        self.last_result: str = ""

    def start(self) -> None:
        if settings.poll_interval <= 0:
            log.info("Polling disabled (POLL_INTERVAL=0)")
            return
        if db.kv_get("poll_cursor") is None:
            # First start: only look at photos uploaded from now on. Older ones are for manual scans.
            db.kv_set("poll_cursor", datetime.now(timezone.utc).isoformat())
        self._thread = threading.Thread(target=self._loop, name="poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.next_run = time.time() + settings.poll_interval
            if self._stop.wait(settings.poll_interval):
                return
            self.run_once()

    def run_once(self) -> None:
        self.last_run = time.time()
        try:
            from .audit import prune

            prune()
            if get_classifier().empty:
                self.last_result = "skipped: no refs yet"
                return
            from .scanner import run_scan

            runner.start("scan", "Scanning new uploads", run_scan, mode="poll")
            self.last_result = "started"
        except Busy:
            self.last_result = "skipped: busy"
        except Exception as e:  # never let the poller thread die
            self.last_result = f"error: {e}"
            log.exception("Poll failed")

    def to_dict(self) -> dict:
        return {"interval": settings.poll_interval, "next_run": self.next_run, "last_run": self.last_run,
                "last_result": self.last_result, "cursor": db.kv_get("poll_cursor")}


poller = Poller()
