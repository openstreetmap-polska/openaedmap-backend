import asyncio

import httpx
import pytest
from fastapi import FastAPI

from models.payload import TileKey
from services.byte_cache import ByteCache


@pytest.mark.asyncio
@pytest.mark.parametrize('limited_by', ['length', 'deadline'])
async def test_cold_tile_wait_is_bounded_and_retryable(monkeypatch, limited_by):
    from api.v1 import tile
    from services.tile_service import EMPTY_AEDS_PAYLOAD

    cache = ByteCache(max_jobs=1, max_waiters=1, wait_timeout=0.02 if limited_by == 'deadline' else 5)
    monkeypatch.setattr(tile, 'byte_cache', cache)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def build(z, x, y):
        calls.append(TileKey(z, x, y))
        if x == 1:
            started.set()
            await release.wait()
        return EMPTY_AEDS_PAYLOAD

    monkeypatch.setattr(tile.TileService, 'get_tile_payload', build)
    app = FastAPI()
    tile.add_route(app)
    active_key, queued_key, overflow_key = (TileKey(10, x, 2) for x in range(1, 4))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:

        async def get(key):
            return await client.get(f'/api/v1/tile/{key.z}/{key.x}/{key.y}.mvt')

        active = asyncio.create_task(get(active_key))
        queued = overflow = None
        try:
            async with asyncio.timeout(1):
                await started.wait()
            queued = asyncio.create_task(get(queued_key))
            rejected_key = queued_key
            rejected = queued
            if limited_by == 'length':
                await asyncio.sleep(0)
                rejected_key = overflow_key
                rejected = overflow = asyncio.create_task(get(overflow_key))
            done, _ = await asyncio.wait([rejected], timeout=0.5)
            assert done, f'Cold request did not return 503 at the {limited_by} bound'
            response = rejected.result()
            assert response.status_code == 503
            assert response.headers['Retry-After'] == '1'
            assert 'cache-control' not in response.headers
            assert 'cloudflare-cdn-cache-control' not in response.headers
            assert rejected_key not in cache.entries
            assert calls == [active_key]

            release.set()
            assert (await active).status_code == 200
            if limited_by == 'length':
                assert (await queued).status_code == 200
            assert (await get(rejected_key)).status_code == 200
            assert calls.count(rejected_key) == 1
        finally:
            release.set()
            tasks = [task for task in (active, queued, overflow) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await cache.close()
