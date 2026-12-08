import gzip
from collections.abc import Mapping
from compression import zstd
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import blake2b
from types import MappingProxyType

import brotli

from utils import run_blocking

_EMPTY_ENCODED: Mapping[str, bytes] = MappingProxyType({})
_PRECOMPRESS_MEDIA_TYPES = frozenset({
    'application/vnd.mapbox-vector-tile',
    'application/json',
    'application/geo+json',
})
_TEXT_MEDIA_TYPES = frozenset({
    'application/json',
    'application/geo+json',
    'application/rss+xml',
})
_MIN_PRECOMPRESS_BYTES = 64

# RFC 9659 caps HTTP zstd decoder window size at 8 MiB (window_log <= 23); 22 = 4 MiB.
_ZSTD_OPTIONS: dict[int, int] = {
    int(zstd.CompressionParameter.compression_level): 5,
    int(zstd.CompressionParameter.window_log): 22,
}


def media_type_of(content_type: str) -> str:
    return content_type.partition(';')[0].strip().lower()


def is_compressible_type(content_type: str) -> bool:
    media_type = media_type_of(content_type)
    return media_type in _PRECOMPRESS_MEDIA_TYPES or media_type in _TEXT_MEDIA_TYPES or media_type.startswith('text/')


def _precompress(content: bytes, content_type: str) -> Mapping[str, bytes]:
    media_type = media_type_of(content_type)
    if media_type not in _PRECOMPRESS_MEDIA_TYPES or len(content) < _MIN_PRECOMPRESS_BYTES:
        return _EMPTY_ENCODED

    brotli_mode = brotli.MODE_TEXT if media_type in _TEXT_MEDIA_TYPES else brotli.MODE_GENERIC
    variants = {
        name: compressed
        for name, compressed in (
            ('zstd', zstd.compress(content, options=_ZSTD_OPTIONS)),
            ('br', brotli.compress(content, mode=brotli_mode, quality=5, lgwin=22)),
            ('gzip', gzip.compress(content, compresslevel=6, mtime=0)),
        )
        if len(compressed) < len(content)
    }
    return MappingProxyType(variants) if variants else _EMPTY_ENCODED


@dataclass(frozen=True, slots=True)
class TileKey:
    z: int
    x: int
    y: int


@dataclass(frozen=True, slots=True)
class ImageKey:
    operation: str
    url: str


@dataclass(frozen=True, slots=True)
class CountryGeometriesKey:
    pass


@dataclass(frozen=True, slots=True)
class CountryNamesKey:
    language: str | None


type CacheKey = TileKey | ImageKey | CountryGeometriesKey | CountryNamesKey


@dataclass(frozen=True, slots=True)
class Payload:
    content: bytes
    content_type: str
    date: datetime | None
    etag: str
    etag_base: str
    compressible: bool
    encoded: Mapping[str, bytes] = _EMPTY_ENCODED

    @property
    def byte_size(self) -> int:
        return len(self.content) + sum(len(data) for data in self.encoded.values())

    def etag_for(self, encoding: str | None) -> str:
        if not self.compressible:
            return self.etag
        suffix = encoding if encoding is not None else 'identity'
        return f'"{self.etag_base}:{suffix}"'

    @staticmethod
    def _build(
        content: bytes,
        content_type: str,
        date: datetime | None,
        *,
        etag_base: str | None = None,
    ) -> Payload:
        if etag_base is None:
            identity = blake2b(content_type.encode() + b'\0', digest_size=16)
            identity.update(content)
            etag_base = identity.hexdigest()
        compressible = is_compressible_type(content_type)
        encoded = _precompress(content, content_type)
        etag = f'"{etag_base}:identity"' if compressible else f'"{etag_base}"'
        return Payload(content, content_type, date, etag, etag_base, compressible, encoded)

    @staticmethod
    def create(
        content: bytes,
        content_type: str,
        date: datetime | None = None,
        *,
        etag_base: str | None = None,
    ) -> Payload:
        return Payload._build(content, content_type, date or datetime.now(UTC), etag_base=etag_base)

    @staticmethod
    async def create_async(
        content: bytes,
        content_type: str,
        date: datetime | None = None,
        *,
        etag_base: str | None = None,
    ) -> Payload:
        return await run_blocking(Payload.create, content, content_type, date, etag_base=etag_base)

    @staticmethod
    def constant(content: bytes, content_type: str, *, etag_base: str | None = None) -> Payload:
        """Create a timeless shared payload whose Date is stamped per response."""
        return Payload._build(content, content_type, None, etag_base=etag_base)
