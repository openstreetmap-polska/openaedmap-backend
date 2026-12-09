from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from gres import Connection, Pool, raw_sql
from sentry_sdk import get_client

from config import POSTGRES_URL
from sentry_gres import SentryGresProvider

_pool: Pool | None = None


async def open_database() -> None:
    global _pool
    pool = Pool(
        POSTGRES_URL,
        min_size=1,
        max_size=16,
        operation_timeout=120,
        application_name='openaedmap',
        tracer_provider=SentryGresProvider() if get_client().is_active() else None,
        server_settings={'jit': 'off'},
    )
    await pool.open()
    try:
        schema = raw_sql(Path(__file__).with_name('schema.sql').read_text())
        async with pool.transaction() as tx:
            await tx.execute(schema)
    except BaseException:
        await pool.aclose()
        raise
    _pool = pool


async def close_database() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
        _pool = None


def pool() -> Pool:
    if _pool is None:
        raise RuntimeError('Database has not been opened')
    return _pool


@asynccontextmanager
async def connection() -> AsyncGenerator[Connection]:
    async with pool().connection() as conn:
        yield conn


@asynccontextmanager
async def publication(invalidate: Callable[[], None]) -> AsyncGenerator[Connection]:
    async with connection() as conn:
        try:
            async with conn.transaction():
                await conn.execute('SELECT id FROM map_revision FOR UPDATE')
                yield conn
        finally:
            # A cancelled commit can have reached PostgreSQL. Mark old payloads stale
            # before releasing the connection, including when the outcome is uncertain.
            invalidate()
