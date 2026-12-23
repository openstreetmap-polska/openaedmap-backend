import asyncio
import json
import os
from compression import zstd

import httpx
import pytest
from gres import scalar

from tests.data import seed_aeds


@pytest.mark.asyncio
async def test_country_export_preserves_filter_and_cursor_across_pages(database):
    from services.export_service import ExportService

    # 1,001 matching AEDs cross the 1,000-row page boundary. An intervening
    # foreign AED must not affect the cursor or slip into the next page.
    await seed_aeds([(id, 1, {}, 2.5, -1.25, ['BB' if id == 1001 else 'AA']) for id in range(1, 1003)])
    service = ExportService()
    try:
        async with service.open('AA') as prepared:
            contents = json.loads(os.pread(prepared.file.fileno(), prepared.size, 0))
            assert [feature['properties']['@osm_id'] for feature in contents['features']] == [*range(1, 1001), 1002]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_country_portal_preserves_paged_export_wire_bytes(database):
    from services.export_service import ExportService

    # The country and world paths have the same rows here. Force a second
    # compressor feed, including JSON escaping, non-ASCII and raw tag precedence.
    await seed_aeds([
        (id, 1, {'name': f'AED {id} é "quoted"\n', '@osm_type': 'raw'}, 12.3456789012345, -2.0, ['AA'])
        for id in range(1, 1002)
    ])
    service = ExportService()
    try:
        async with service.open('WORLD') as world, service.open('AA') as country:
            for encoding in (None, 'zstd', 'br', 'gzip'):
                world_file, world_size, _ = world.variant(encoding)
                country_file, country_size, _ = country.variant(encoding)
                assert os.pread(country_file.fileno(), country_size, 0) == os.pread(world_file.fileno(), world_size, 0)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_export_readers_share_and_retain_artifact_until_revision_advances(database):
    from db import connection
    from services.export_service import ExportService

    await seed_aeds([(3101, 5, {'name': 'Shared'}, 12.5, -32.125, [])])
    service = ExportService()
    try:
        entered = asyncio.Event()
        release = asyncio.Event()
        async with service.open('WORLD') as first:
            first_ino = os.fstat(first.file.fileno()).st_ino

            async def follower():
                async with service.open('WORLD') as second:
                    assert os.fstat(second.file.fileno()).st_ino == first_ino
                    entered.set()
                    await release.wait()

            task = asyncio.create_task(follower())
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not first.file.closed
            features = json.loads(os.pread(first.file.fileno(), 65536, 0))['features']
            assert features[0]['properties']['@osm_id'] == 3101

        # Retained for sequential readers at the same revision without touching the DB.
        assert not first.file.closed
        async with connection() as locker, locker.transaction():
            await locker.execute('LOCK TABLE aed IN ACCESS EXCLUSIVE MODE')
            async with asyncio.timeout(5), service.open('WORLD') as reused:
                assert os.fstat(reused.file.fileno()).st_ino == first_ino

        # Advancing map_revision prunes and closes the superseded files.
        async with connection() as conn:
            await conn.execute('UPDATE map_revision SET revision = revision + 1')
        async with service.open('WORLD') as fresh:
            assert first.file.closed
            assert not fresh.file.closed
            assert fresh is not first
            assert fresh.file is not first.file
            assert fresh.revision == first.revision + 1
            assert fresh.etag != first.etag
    finally:
        await service.close()
    assert fresh.file.closed


@pytest.mark.asyncio
async def test_export_releases_database_snapshot_before_transfer(database):
    from db import connection
    from services.export_service import ExportService

    await seed_aeds([(3102, 3, {}, 2.5, -1.25, [])])
    service = ExportService()
    try:
        async with service.open('WORLD'), connection() as conn:
            assert (
                await conn.fetch_one(
                    """
                    SELECT count(*) FROM pg_stat_activity
                    WHERE application_name='openaedmap' AND state='idle in transaction'
                    """,
                    row=scalar(),
                )
                == 0
            )
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_slow_reader_does_not_block_preparing_another_country(database):
    from services.export_service import ExportService

    await seed_aeds([
        (3121, 3, {'name': 'First'}, 2.5, -1.25, ['AA']),
        (3122, 5, {'name': 'Second'}, 3.5, -2.25, ['BB']),
    ])
    service = ExportService()
    try:
        async with service.open('AA') as first, asyncio.timeout(5), service.open('BB') as second:
            assert not first.file.closed
            features = json.loads(os.pread(second.file.fileno(), second.size, 0))['features']
            assert features[0]['properties']['@osm_id'] == 3122
    finally:
        await service.close()
    assert first.file.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('country', ['WORLD', 'AA'])
async def test_cancelling_last_export_reader_stops_database_work_and_releases_slot(database, country):
    from db import connection
    from services.export_service import ExportService

    service = ExportService()
    try:
        async with connection() as locker, locker.transaction():
            await locker.execute('LOCK TABLE aed IN ACCESS EXCLUSIVE MODE')

            async def read():
                async with service.open(country):
                    pytest.fail('Export must wait for the table lock')

            pending = asyncio.create_task(read())
            try:
                async with asyncio.timeout(5), connection() as observer:
                    blocked = """
                        SELECT EXISTS(SELECT FROM pg_stat_activity
                          WHERE application_name='openaedmap' AND wait_event_type='Lock')
                    """
                    while not await observer.fetch_one(blocked, row=scalar()):  # noqa: ASYNC110 - server state has no notification API
                        await asyncio.sleep(0)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        async with asyncio.timeout(5), service.open(country) as prepared:
            assert json.loads(os.pread(prepared.file.fileno(), 65536, 0))['features'] == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_unchanged_export_validates_and_serves_precompressed_variants_without_reading_locked_aed(database):
    from db import connection
    from main import app

    await seed_aeds([(3103, 7, {'name': 'Conditional'}, 23.5, -14.25, [])])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        first_zstd = await client.get('/api/v1/countries/WORLD.geojson', headers={'Accept-Encoding': 'zstd'})
        async with connection() as locker, locker.transaction():
            await locker.execute('LOCK TABLE aed IN ACCESS EXCLUSIVE MODE')
            async with asyncio.timeout(5):
                unchanged = await client.get(
                    '/api/v1/countries/WORLD.geojson',
                    headers={'Accept-Encoding': 'zstd', 'If-None-Match': first_zstd.headers['etag']},
                )
                cached_br = await client.get('/api/v1/countries/WORLD.geojson', headers={'Accept-Encoding': 'br'})
                cached_gzip = await client.get('/api/v1/countries/WORLD.geojson', headers={'Accept-Encoding': 'gzip'})

    assert first_zstd.headers['content-encoding'] == 'zstd'
    assert first_zstd.headers['cache-control'] == (
        'public, max-age=3600, stale-while-revalidate=86400, stale-if-error=604800'
    )
    assert first_zstd.headers.get_list('vary') == ['Accept-Encoding']
    assert json.loads(zstd.decompress(first_zstd.content))['features'][0]['properties']['@osm_id'] == 3103

    assert unchanged.status_code == 304
    assert unchanged.content == b''
    assert unchanged.headers['cache-control'] == first_zstd.headers['cache-control']
    assert unchanged.headers['etag'] == first_zstd.headers['etag']

    assert cached_br.status_code == cached_gzip.status_code == 200
    assert cached_br.headers['content-encoding'] == 'br'
    assert cached_gzip.headers['content-encoding'] == 'gzip'
    assert cached_br.json()['features'][0]['properties']['@osm_id'] == 3103
    assert cached_gzip.json()['features'][0]['properties']['@osm_id'] == 3103
    assert cached_br.headers['etag'] != first_zstd.headers['etag']
    assert cached_gzip.headers['etag'] != cached_br.headers['etag']


@pytest.mark.asyncio
async def test_busy_export_sends_retry_response_without_raising(database, monkeypatch):
    from services.export_service import GeoJSONResponse, exports
    from tests.asgi_helpers import body, request

    # Simulate the in-flight preparation slots being full without starting jobs.
    with monkeypatch.context() as patch:
        patch.setattr(exports, 'active', set(range(16)))
        messages = await request(GeoJSONResponse('WORLD'))

    assert messages[0]['status'] == 503
    assert (b'retry-after', b'5') in messages[0]['headers']
    assert json.loads(body(messages)) == {'detail': 'Export capacity is busy'}
