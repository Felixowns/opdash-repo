"""Tiny background job runner with progress reporting for the UI."""
from __future__ import annotations

import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor


class Job:
    def __init__(self, kind: str, title: str, key: str | None):
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.title = title
        self.key = key
        self.status = "queued"     # queued | running | done | error
        self.progress = 0.0        # 0..1
        self.message = ""
        self.error = ""
        self.result = None
        self.created = time.time()
        self.finished = None

    def update(self, progress=None, message=None):
        if progress is not None:
            self.progress = max(0.0, min(1.0, progress))
        if message is not None:
            self.message = message

    def as_dict(self):
        d = {k: getattr(self, k) for k in
             ("id", "kind", "title", "key", "status", "progress", "message", "error", "created", "finished")}
        if isinstance(self.result, (dict, str, int, float, list)):
            d["result"] = self.result
        return d


class JobQueue:
    def __init__(self, workers: int = 2):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.on_done = None         # called after every job, just before it shows as finished

    def submit(self, kind: str, title: str, fn, *args, key: str | None = None, **kwargs) -> Job:
        """Run fn(job, *args). Jobs with the same key are de-duplicated while active."""
        with self.lock:
            if key:
                for j in self.jobs.values():
                    if j.key == key and j.status in ("queued", "running"):
                        return j
            job = Job(kind, title, key)
            self.jobs[job.id] = job
            # keep the list short
            done = sorted((j for j in self.jobs.values() if j.finished), key=lambda j: j.finished)
            for j in done[:-40]:
                self.jobs.pop(j.id, None)

        def run():
            job.status = "running"
            try:
                try:
                    job.result = fn(job, *args, **kwargs)
                finally:
                    if self.on_done:
                        self.on_done()
                job.status = "done"
                job.progress = 1.0
            except Exception as e:  # surface the reason in the UI
                job.status = "error"
                job.error = f"{type(e).__name__}: {e}"
                traceback.print_exc()
            finally:
                job.finished = time.time()

        self.pool.submit(run)
        return job

    def list(self):
        with self.lock:
            return [j.as_dict() for j in sorted(self.jobs.values(), key=lambda j: -j.created)]
