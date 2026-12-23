import os
import zlib
from asyncio import CancelledError, Semaphore, Task, create_task, gather, shield
from collections import OrderedDict
from collections.abc import AsyncGenerator, Mapping
from compression import zstd
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from hashlib import blake2b
from pathlib import Path
from tempfile import TemporaryFile
from types import MappingProxyType
from typing import BinaryIO

import brotli
from gres import raw_sql, scalar
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from db import pool
from json_response import JSONResponseUTF8
from payload_response import is_not_modified, negotiate_encoding
from utils import run_blocking

_SQL = Path(__file__).parent.parent / 'sql'
_FEATURE = (_SQL / 'export_feature.sql').read_text().strip()
_WORLD_QUERY = raw_sql(
    (_SQL / 'export.sql').read_text().replace('/* FEATURE */', _FEATURE).replace('/* COUNTRY_FILTER */', '')
)
_COUNTRY_QUERY = raw_sql((_SQL / 'export_country.sql').read_text().replace('/* FEATURE */', _FEATURE))
# Preserve the existing validator across byte-identical changes to query plans.
# Change it when feature serialization or compressor feed boundaries change.
_FORMAT = '70c84d24f2730d9e'
_ENCODINGS = ('zstd', 'br', 'gzip')
_ZSTD_OPTIONS: dict[int, int] = {
    int(zstd.CompressionParameter.compression_level): 4,
    int(zstd.CompressionParameter.window_log): 22,
}
_MAX_CACHED_ENTRIES = 16
_MAX_CACHED_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _ExportBatch:
    next_id: int | None
    count: int
    content: bytes | None

    def page(self) -> tuple[int, bytes] | None:
        if self.count == 0:
            return None
        if self.next_id is None or self.content is None:
            raise RuntimeError('Nonempty export batch is missing its cursor or content')
        return self.next_id, self.content


def _etag_base(country: str, revision: int) -> str:
    identity = blake2b(country.encode(), digest_size=8).hexdigest()
    return f'geojson-{_FORMAT}-{identity}-{revision}'


def _etag(country: str, revision: int, encoding: str | None = None) -> str:
    suffix = encoding if encoding is not None else 'identity'
    return f'"{_etag_base(country, revision)}:{suffix}"'


async def _revision() -> int:
    return await pool().fetch_one('SELECT revision FROM map_revision', row=scalar(int))


@dataclass(frozen=True, slots=True)
class PreparedExport:
    file: BinaryIO
    size: int
    date: datetime
    revision: int
    etag_base: str
    encoded_files: Mapping[str, tuple[BinaryIO, int]]

    @property
    def etag(self) -> str:
        return self.etag_for(None)

    def etag_for(self, encoding: str | None) -> str:
        suffix = encoding if encoding is not None else 'identity'
        return f'"{self.etag_base}:{suffix}"'

    @property
    def total_size(self) -> int:
        return self.size + sum(encoded_size for _, encoded_size in self.encoded_files.values())

    def variant(self, encoding: str | None) -> tuple[BinaryIO, int, str | None]:
        if encoding is not None and encoding in self.encoded_files:
            encoded_file, encoded_size = self.encoded_files[encoding]
            return encoded_file, encoded_size, encoding
        return self.file, self.size, None

    def close(self) -> None:
        self.file.close()
        for encoded_file, _ in self.encoded_files.values():
            encoded_file.close()


class _ExportWriter:
    """Write raw GeoJSON alongside pre-compressed zstd, br, and gzip temp files."""

    __slots__ = (
        '_br_compressor',
        '_br_file',
        '_br_size',
        '_gzip_compressor',
        '_gzip_file',
        '_gzip_size',
        '_zstd_compressor',
        '_zstd_file',
        '_zstd_size',
        'file',
        'size',
    )

    def __init__(self) -> None:
        self.file = TemporaryFile()  # noqa: SIM115 - ownership transfers to PreparedExport
        self._zstd_file = TemporaryFile()  # noqa: SIM115 - ownership transfers to PreparedExport
        self._br_file = TemporaryFile()  # noqa: SIM115 - ownership transfers to PreparedExport
        self._gzip_file = TemporaryFile()  # noqa: SIM115 - ownership transfers to PreparedExport
        self._zstd_compressor = zstd.ZstdCompressor(options=_ZSTD_OPTIONS)
        self._br_compressor = brotli.Compressor(mode=brotli.MODE_TEXT, quality=5, lgwin=22)
        self._gzip_compressor = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=16 + zlib.MAX_WBITS)
        self.size = 0
        self._zstd_size = 0
        self._br_size = 0
        self._gzip_size = 0

    def write(self, chunk: bytes) -> None:
        self.size += self.file.write(chunk)
        if zstd_out := self._zstd_compressor.compress(chunk):
            self._zstd_size += self._zstd_file.write(zstd_out)
        if br_out := self._br_compressor.process(chunk):
            self._br_size += self._br_file.write(br_out)
        if gzip_out := self._gzip_compressor.compress(chunk):
            self._gzip_size += self._gzip_file.write(gzip_out)

    def finish(self) -> Mapping[str, tuple[BinaryIO, int]]:
        if zstd_tail := self._zstd_compressor.flush():
            self._zstd_size += self._zstd_file.write(zstd_tail)
        if br_tail := self._br_compressor.finish():
            self._br_size += self._br_file.write(br_tail)
        if gzip_tail := self._gzip_compressor.flush():
            self._gzip_size += self._gzip_file.write(gzip_tail)

        for stream in (self.file, self._zstd_file, self._br_file, self._gzip_file):
            stream.flush()

        return MappingProxyType({
            'zstd': (self._zstd_file, self._zstd_size),
            'br': (self._br_file, self._br_size),
            'gzip': (self._gzip_file, self._gzip_size),
        })

    def close(self) -> None:
        for stream in (self.file, self._zstd_file, self._br_file, self._gzip_file):
            with suppress(Exception):
                stream.close()


@dataclass(slots=True)
class _CachedExport:
    prepared: PreparedExport
    readers: int = 0
    retired: bool = False


class _Export:
    __slots__ = ('cached', 'readers', 'task')

    def __init__(self, service: ExportService, country: str) -> None:
        self.readers = 0
        self.cached: _CachedExport | None = None
        self.task: Task[PreparedExport] = create_task(
            service._build(country),  # noqa: SLF001 - shared lifecycle owner
            name='geojson-export',
        )


def _close_all(exports_to_close: list[PreparedExport]) -> None:
    for item in exports_to_close:
        with suppress(Exception):
            item.close()


class ExportCapacityBusyError(Exception):
    """Export admission rejected the request before allocating a reader."""


class ExportService:
    def __init__(
        self,
        *,
        max_cached_entries: int = _MAX_CACHED_ENTRIES,
        max_cached_bytes: int = _MAX_CACHED_BYTES,
    ) -> None:
        self.jobs: dict[tuple[str, int], _Export] = {}
        self.active: set[_Export] = set()
        self.cache: OrderedDict[tuple[str, int], _CachedExport] = OrderedDict()
        self.cached_bytes = 0
        self.max_cached_entries = max_cached_entries
        self.max_cached_bytes = max_cached_bytes
        self.slot = Semaphore(1)

    def _collect_stale(self, current_revision: int) -> list[PreparedExport]:
        to_close: list[PreparedExport] = []
        for key in tuple(self.cache):
            _, cached_revision = key
            if cached_revision < current_revision:
                entry = self.cache.pop(key)
                self.cached_bytes -= entry.prepared.total_size
                entry.retired = True
                if entry.readers == 0:
                    to_close.append(entry.prepared)
        return to_close

    def _retain(self, country: str, cached: _CachedExport, current_revision: int) -> list[PreparedExport]:
        to_close = self._collect_stale(max(current_revision, cached.prepared.revision))
        prepared = cached.prepared
        if (
            prepared.revision < current_revision
            or self.max_cached_entries <= 0
            or prepared.total_size > self.max_cached_bytes
        ):
            cached.retired = True
            return to_close

        cache_key = (country, prepared.revision)
        if previous := self.cache.pop(cache_key, None):
            self.cached_bytes -= previous.prepared.total_size
            previous.retired = True
            if previous.readers == 0:
                to_close.append(previous.prepared)

        while self.cache and (
            len(self.cache) >= self.max_cached_entries
            or self.cached_bytes + prepared.total_size > self.max_cached_bytes
        ):
            _, evicted = self.cache.popitem(last=False)
            self.cached_bytes -= evicted.prepared.total_size
            evicted.retired = True
            if evicted.readers == 0:
                to_close.append(evicted.prepared)

        self.cache[cache_key] = cached
        self.cached_bytes += prepared.total_size
        return to_close

    @asynccontextmanager
    async def open(self, country: str) -> AsyncGenerator[PreparedExport]:
        revision = await _revision()
        stale_exports = self._collect_stale(revision)
        if stale_exports:
            await run_blocking(_close_all, stale_exports)

        key = (country, revision)
        cached = self.cache.get(key)
        if cached is not None:
            self.cache.move_to_end(key)
            cached.readers += 1
            try:
                yield cached.prepared
            finally:
                cached.readers -= 1
                if cached.readers == 0 and cached.retired:
                    await run_blocking(cached.prepared.close)
            return

        job = self.jobs.get(key)
        if job is None:
            if len(self.active) >= 16:
                raise ExportCapacityBusyError
            job = self.jobs[key] = _Export(self, country)
            self.active.add(job)
        if job.readers >= 256:
            raise ExportCapacityBusyError
        job.readers += 1
        try:
            prepared = await shield(job.task)
            if job.cached is None:
                if self.jobs.get(key) is job:
                    del self.jobs[key]
                self.active.discard(job)
                promoted = _CachedExport(prepared, readers=job.readers)
                job.cached = promoted
                to_close = self._retain(country, promoted, revision)
                if to_close:
                    await run_blocking(_close_all, to_close)
            yield job.cached.prepared
        finally:
            if job.cached is not None:
                entry = job.cached
                entry.readers -= 1
                if entry.readers == 0 and entry.retired:
                    await run_blocking(entry.prepared.close)
            else:
                job.readers -= 1
                if job.readers == 0:
                    if self.jobs.get(key) is job:
                        del self.jobs[key]
                    if not job.task.done():
                        job.task.cancel()
                    try:
                        with suppress(CancelledError, Exception):
                            done_prepared = await job.task
                            await run_blocking(done_prepared.close)
                    finally:
                        self.active.discard(job)

    async def close(self) -> None:
        to_close: list[PreparedExport] = []
        while self.cache:
            _, entry = self.cache.popitem(last=False)
            self.cached_bytes -= entry.prepared.total_size
            entry.retired = True
            if entry.readers == 0:
                to_close.append(entry.prepared)
        if to_close:
            await run_blocking(_close_all, to_close)

        active_jobs = list(self.active)
        self.jobs.clear()
        for job in active_jobs:
            job.task.cancel()
        if active_jobs:
            results = await gather(*(job.task for job in active_jobs), return_exceptions=True)
            finished = [item for item in results if isinstance(item, PreparedExport)]
            if finished:
                await run_blocking(_close_all, finished)
        self.active.clear()

    async def _build(self, country: str) -> PreparedExport:
        async with self.slot:
            writer = await run_blocking(_ExportWriter)
            date = datetime.now(UTC)
            try:
                await run_blocking(writer.write, b'{"type":"FeatureCollection","features":[')
                async with pool().transaction(isolation='repeatable_read', read_only=True) as tx:
                    revision = await tx.fetch_one('SELECT revision FROM map_revision', row=scalar(int))
                    if country == 'WORLD':
                        last_id = 0
                        first = True
                        while True:
                            batch = await tx.fetch_one(_WORLD_QUERY, (last_id,), row=_ExportBatch)
                            if (page := batch.page()) is None:
                                break
                            last_id, content = page
                            await run_blocking(writer.write, content if first else b',' + content)
                            first = False
                    else:
                        # The country predicate is evaluated once per snapshot rather
                        # than once per keyset page. Fetch one compressor-input page
                        # at a time; the portal closes before sending the artifact.
                        async with tx.stream(_COUNTRY_QUERY, (country,), row=scalar(bytes), fetch_size=1) as pages:
                            first = True
                            async for content in pages:
                                await run_blocking(writer.write, content if first else b',' + content)
                                first = False
                await run_blocking(writer.write, b']}')
                encoded_files = await run_blocking(writer.finish)
            except BaseException:
                await run_blocking(writer.close)
                raise
            else:
                return PreparedExport(
                    writer.file,
                    writer.size,
                    date,
                    revision,
                    _etag_base(country, revision),
                    encoded_files,
                )


exports = ExportService()


class GeoJSONResponse(Response):
    def __init__(self, country: str) -> None:
        super().__init__(
            media_type='application/geo+json; charset=utf-8', headers={'Content-Disposition': 'attachment'}
        )
        self.country = country

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        accept_encodings = request.headers.getlist('accept-encoding')
        accept_encoding = ', '.join(accept_encodings) if accept_encodings else None
        encoding = negotiate_encoding(accept_encoding, _ENCODINGS)

        etag = _etag(self.country, await _revision(), encoding)
        if is_not_modified(request, etag):
            self.headers['ETag'] = etag
            self.headers['Date'] = format_datetime(datetime.now(UTC), usegmt=True)
            self.headers['Vary'] = 'Accept-Encoding'
            del self.headers['Content-Length']
            self.status_code = 304
            await super().__call__(scope, receive, send)
            return
        async with AsyncExitStack() as stack:
            try:
                prepared = await stack.enter_async_context(exports.open(self.country))
            except ExportCapacityBusyError:
                response = JSONResponseUTF8({'detail': 'Export capacity is busy'}, 503, headers={'Retry-After': '5'})
                await response(scope, receive, send)
                return
            file, size, selected_encoding = prepared.variant(encoding)
            self.headers['ETag'] = prepared.etag_for(selected_encoding)
            self.headers['Vary'] = 'Accept-Encoding'
            if selected_encoding is not None:
                self.headers['Content-Encoding'] = selected_encoding
            self.headers['Content-Length'] = str(size)
            self.headers['Date'] = format_datetime(prepared.date, usegmt=True)
            self.headers['Age'] = str(max(0, int((datetime.now(UTC) - prepared.date).total_seconds())))
            await send({'type': 'http.response.start', 'status': 200, 'headers': self.raw_headers})
            if scope['method'] != 'HEAD':
                offset = 0
                while offset < size:
                    chunk = await run_blocking(os.pread, file.fileno(), min(65536, size - offset), offset)
                    if not chunk:
                        raise OSError('Prepared export ended before its declared size')
                    await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})
                    offset += len(chunk)
            await send({'type': 'http.response.body', 'body': b''})
