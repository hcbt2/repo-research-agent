"""Bound execution separately from model request spacing."""
import asyncio
from time import monotonic
from contextlib import asynccontextmanager

from . import tracing


class RequestRate:
    def __init__(self, requests_per_second):
        self.interval = 1 / requests_per_second
        self.next_request = 0
        self.lock = asyncio.Lock()

    async def admit(self, reserve):
        # A slow SQLite transaction must not consume the interval between sends.
        async with self.lock:
            while (delay := self.next_request - monotonic()) > 0:
                await asyncio.sleep(delay)
            attempt = reserve()
            if attempt is not None:
                self.next_request = monotonic() + self.interval
            return attempt


class Scheduler:
    def __init__(self, store, run_id, phase, limit):
        self.store, self.run_id, self.phase = store, run_id, phase
        self.slots = asyncio.Semaphore(limit)

    @asynccontextmanager
    async def work(self, snapshot, tasks=(), version=None):
        queued = tracing.now()
        span = tracing.new_span()
        details = dict(snapshot_id=snapshot, phase=self.phase, task_ids=list(tasks),
                       plan_version=version, span_id=span)
        self.store.trace(self.run_id, "TASK_READY", **details)
        async with self.slots:
            started = tracing.now()
            token = tracing.tasks.set(tasks)
            parent = tracing.parent.set(span)
            scope = tracing.snapshot.set(snapshot)
            self.store.trace(self.run_id, "TASK_STARTED", queue_ms=started - queued, **details)
            status = "INTERRUPTED"
            try:
                yield
                status = "FINISHED"
            finally:
                tracing.snapshot.reset(scope)
                tracing.tasks.reset(token)
                tracing.parent.reset(parent)
                self.store.trace(self.run_id, "TASK_FINISHED", status=status,
                                 duration_ms=tracing.now() - started, **details)
