"""Share public payload fills and bound the work and readers retained by the origin."""

import logging
from asyncio import Future, Task, create_task, gather, get_running_loop, shield, timeout_at
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from fastapi import HTTPException

from config import IMAGE_CACHE_BYTES, RESPONSE_CACHE_BYTES
from models.payload import CacheKey, Payload

# Rapid multi-level zoom/pan bursts from a single browser can exceed 128
# in-flight tile requests across intermediate zoom levels; keep generous
# headroom for this dedicated host while still bounding runaway queues.
_MAX_WAITERS = 1024
_WAIT_TIMEOUT_SECONDS = 15.0


def _busy() -> HTTPException:
    return HTTPException(503, 'Origin capacity is busy', headers={'Retry-After': '1'})


@dataclass(slots=True)
class _Job:
    task: Task[Payload]
    readers: int = 0
    background: bool = False
    permit: Future[None] | None = None


@dataclass(slots=True)
class _Entry:
    payload: Payload
    fresh_until: float
    stale_until: float
    size: int


class ByteCache:
    def __init__(
        self,
        *,
        max_bytes: int = RESPONSE_CACHE_BYTES,
        max_jobs: int = 32,
        max_readers: int = 256,
        max_waiters: int = _MAX_WAITERS,
        wait_timeout: float = _WAIT_TIMEOUT_SECONDS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if max_bytes < 0 or max_jobs < 1 or max_readers < 1 or max_waiters < 1 or wait_timeout <= 0:
            raise ValueError('Invalid byte cache capacity')
        self.max_bytes = max_bytes
        self.max_jobs = max_jobs
        self.max_readers = max_readers
        self.max_waiters = max_waiters
        self.wait_timeout = wait_timeout
        self.clock = clock
        self.bytes = 0
        self.entries: OrderedDict[CacheKey, _Entry] = OrderedDict()
        self.jobs: dict[CacheKey, _Job] = {}
        self.active: set[Task[Payload]] = set()
        self.waiting: OrderedDict[Task[Payload], _Job] = OrderedDict()
        self.waiting_readers = 0

    async def get(
        self, key: CacheKey, build: Callable[[], Awaitable[Payload]], *, ttl: float, stale: float = 0
    ) -> Payload:
        """Return a cached payload or share a fill, waiting at most wait_timeout seconds for admission.

        The deadline starts with the first queued request for the key. It does
        not limit builds once admitted. Stale hits never wait for admission.
        """
        entry = self.entries.get(key)
        if entry is not None:
            now = self.clock()
            if now < entry.fresh_until:
                self.entries.move_to_end(key)
                return entry.payload
            if now >= entry.stale_until:
                del self.entries[key]
                self.bytes -= entry.size
                entry = None
        job = self.jobs.get(key)
        if job is None:
            full = len(self.active) >= self.max_jobs
            if full and entry is not None:
                return entry.payload
            if full and self.waiting_readers >= self.max_waiters:
                raise _busy()
            job = self._start(key, build, ttl, stale, background=entry is not None, wait=full)
        if entry is not None:
            self.entries.move_to_end(key)
            return entry.payload
        if job.readers >= self.max_readers:
            raise _busy()
        if job.permit is not None:
            if self.waiting_readers >= self.max_waiters:
                raise _busy()
            self.waiting_readers += 1
        job.readers += 1
        try:
            return await shield(job.task)
        finally:
            job.readers -= 1
            if job.permit is not None:
                self.waiting_readers -= 1
            if job.readers == 0 and not job.background and not job.task.done():
                if self.jobs.get(key) is job:
                    del self.jobs[key]
                if job.permit is not None:
                    self._unqueue(job)
                job.task.cancel()

    def _start(
        self,
        key: CacheKey,
        build: Callable[[], Awaitable[Payload]],
        ttl: float,
        stale: float,
        *,
        background: bool,
        wait: bool,
    ) -> _Job:
        loop = get_running_loop()
        permit = loop.create_future() if wait else None
        deadline = loop.time() + self.wait_timeout if wait else 0.0

        async def produce() -> Payload:
            if permit is not None:
                try:
                    async with timeout_at(deadline):
                        await permit
                except TimeoutError:
                    raise _busy() from None
                if loop.time() >= deadline:
                    raise _busy()
            return await build()

        task = create_task(produce(), name='public-payload')
        job = self.jobs[key] = _Job(task, background=background, permit=permit)
        if wait:
            self.waiting[task] = job
        else:
            self.active.add(task)

        def completed(task: Task[Payload]) -> None:
            if job.permit is not None:
                self._unqueue(job)
            released = task in self.active
            if released:
                self.active.remove(task)
            current = self.jobs.get(key) is job
            if current:
                del self.jobs[key]
            if not task.cancelled():
                error = task.exception()
                if error is None and current:
                    self._store(key, task.result(), ttl, stale)
                elif error is not None and job.background:
                    logging.error('Failed to refresh a public payload', exc_info=error)
            if released:
                self._admit_next()

        task.add_done_callback(completed)
        return job

    def _unqueue(self, job: _Job) -> None:
        del self.waiting[job.task]
        job.permit = None
        self.waiting_readers -= job.readers

    def _admit_next(self) -> None:
        while self.waiting:
            job = next(iter(self.waiting.values()))
            permit = job.permit
            self._unqueue(job)
            if permit is not None and not permit.done() and not job.task.done():
                # Charge the slot before waking the producer, so neither a new
                # arrival nor a second handoff can use it in the meantime.
                self.active.add(job.task)
                permit.set_result(None)
                return

    def _store(self, key: CacheKey, value: Payload, ttl: float, stale: float) -> None:
        size = value.byte_size + len(repr(key).encode()) + len(value.content_type) + 256
        if size > self.max_bytes or ttl + stale <= 0:
            return
        if previous := self.entries.pop(key, None):
            self.bytes -= previous.size
        while self.entries and self.bytes + size > self.max_bytes:
            self.bytes -= self.entries.popitem(last=False)[1].size
        fresh_until = self.clock() + ttl
        self.entries[key] = _Entry(value, fresh_until, fresh_until + stale, size)
        self.bytes += size

    def invalidate(self, matches: Callable[[CacheKey], bool], *, stale: bool = False) -> None:
        for key in tuple(self.entries):
            if matches(key):
                if stale:
                    self.entries[key].fresh_until = float('-inf')
                else:
                    self.bytes -= self.entries.pop(key).size
        # Retired jobs can finish their readers, but cannot publish over a successor.
        for key in tuple(self.jobs):
            # Queued builds have not observed a snapshot yet.
            if self.jobs[key].permit is None and matches(key):
                del self.jobs[key]

    async def close(self) -> None:
        tasks = [*self.active, *self.waiting]
        for job in tuple(self.waiting.values()):
            self._unqueue(job)
        self.invalidate(lambda _: True)
        for task in tasks:
            task.cancel()
        await gather(*tasks, return_exceptions=True)


byte_cache = ByteCache()
image_cache = ByteCache(max_bytes=IMAGE_CACHE_BYTES)
