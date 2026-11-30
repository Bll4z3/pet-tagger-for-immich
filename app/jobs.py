"""Background jobs. ML work runs one job at a time in a worker thread;
the UI polls /api/status for progress and results."""

from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .immich import ImmichError

log = logging.getLogger("pet_tagger.jobs")


class Cancelled(Exception):
    pass


class UserError(Exception):
    """An expected problem with a message meant for the user."""


class Busy(Exception):
    pass


@dataclass
class Job:
    kind: str
    label: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    state: str = "running"  # running | done | error | cancelled
    done: int = 0
    total: int | None = None
    message: str = ""
    result: Any = None
    error: str | None = None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    def update(self, *, done: int | None = None, total: int | None = None, message: str | None = None) -> None:
        if done is not None:
            self.done = done
        if total is not None:
            self.total = total
        if message is not None:
            self.message = message

    def check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "label": self.label, "state": self.state,
            "done": self.done, "total": self.total, "message": self.message,
            "error": self.error, "started": self.started, "finished": self.finished,
            "has_result": self.result is not None,
        }


class JobRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.current: Job | None = None
        self.last: dict[str, Job] = {}

    @property
    def busy(self) -> bool:
        return self.current is not None and self.current.state == "running"

    def start(self, kind: str, label: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Job:
        with self._lock:
            if self.busy:
                raise Busy(f"Busy: {self.current.label}. Wait for it to finish or press Stop.")
            job = Job(kind=kind, label=label)
            self.current = job
            self.last[kind] = job
        threading.Thread(target=self._run, args=(job, fn, args, kwargs), name=f"job-{kind}", daemon=True).start()
        return job

    def _run(self, job: Job, fn: Callable[..., Any], args: tuple, kwargs: dict) -> None:
        try:
            job.result = fn(job, *args, **kwargs)
            job.state = "cancelled" if job.cancelled else "done"
        except Cancelled:
            job.state = "cancelled"
            job.message = "Stopped"
        except (UserError, ImmichError) as e:
            job.state = "error"
            job.error = str(e)
            log.warning("Job %s failed: %s", job.kind, e)
        except Exception as e:  # pragma: no cover - unexpected
            job.state = "error"
            job.error = f"{type(e).__name__}: {e}"
            log.error("Job %s crashed:\n%s", job.kind, traceback.format_exc())
        finally:
            job.finished = time.time()

    def stop(self) -> bool:
        job = self.current
        if job and job.state == "running":
            job._cancel.set()
            job.message = "Stopping…"
            return True
        return False

    def get(self, job_id: str) -> Job | None:
        for j in self.last.values():
            if j.id == job_id:
                return j
        return None


runner = JobRunner()
