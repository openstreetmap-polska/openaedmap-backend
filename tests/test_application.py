import httpx
import pytest

from tests.data import seed_aeds, seed_countries


@pytest.mark.asyncio
async def test_application_routes_serve_json_outside_the_source_directory(database, monkeypatch, tmp_path):
    await seed_countries([
        ('JP', {'default': 'Japan', 'JA': '日本'}, 'POLYGON((0 0,4 0,4 4,0 4,0 0))', 2, 2),
    ])
    monkeypatch.chdir(tmp_path)
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        response = await client.get('/api/v1/countries/names?language=JA&profile=1')

    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/json; charset=utf-8'
    assert response.json()[0]['country_names'] == {'JA': '日本'}
    assert response.headers['cache-control'] == (
        'public, max-age=300, stale-while-revalidate=604800, stale-if-error=604800'
    )
    assert response.headers['cloudflare-cdn-cache-control'] == (
        'public, max-age=900, stale-while-revalidate=604800, stale-if-error=604800'
    )


@pytest.mark.asyncio
async def test_cors_always_emits_wildcard_without_vary_origin_and_handles_preflight(database):
    await seed_countries([
        ('JP', {'default': 'Japan', 'JA': '日本'}, 'POLYGON((0 0,4 0,4 4,0 4,0 0))', 2, 2),
    ])
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        same_origin = await client.get('/api/v1/countries/names?language=JA')
        head_same_origin = await client.head('/api/v1/countries/names?language=JA')
        cross_origin = await client.get(
            '/api/v1/countries/names?language=JA',
            headers={'Origin': 'https://openaedmap.org'},
        )
        preflight = await client.options(
            '/api/v1/photos/upload',
            headers={
                'Origin': 'https://dev.openaedmap.org',
                'Access-Control-Request-Method': 'POST',
                'Access-Control-Request-Headers': 'baggage, sentry-trace, Content-Type',
            },
        )
        bad_method = await client.options(
            '/api/v1/photos/upload',
            headers={
                'Origin': 'https://dev.openaedmap.org',
                'Access-Control-Request-Method': 'DELETE',
            },
        )
        bad_header = await client.options(
            '/api/v1/photos/upload',
            headers={
                'Origin': 'https://dev.openaedmap.org',
                'Access-Control-Request-Method': 'POST',
                'Access-Control-Request-Headers': 'X-Forbidden',
            },
        )

    for resp in (same_origin, cross_origin):
        assert resp.status_code == 200
        assert resp.headers['access-control-allow-origin'] == '*'
        assert 'origin' not in resp.headers.get('vary', '').lower()

    assert head_same_origin.headers['access-control-allow-origin'] == '*'
    assert 'origin' not in head_same_origin.headers.get('vary', '').lower()

    assert preflight.status_code == 200
    assert preflight.headers['access-control-allow-origin'] == '*'
    assert preflight.headers['access-control-allow-methods'] == 'GET, HEAD, POST'
    assert preflight.headers['access-control-allow-headers'] == 'baggage, sentry-trace, Content-Type'
    assert preflight.headers['access-control-max-age'] == '86400'
    assert 'origin' not in preflight.headers.get('vary', '').lower()
    assert bad_method.status_code == 400
    assert bad_header.status_code == 400


@pytest.mark.asyncio
async def test_node_endpoint_timezone_etag_304_and_404_caching(database):
    await seed_aeds([(5501, 4, {'emergency': 'defibrillator', 'access': 'yes'}, 21.0122, 52.2297, [])])
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        found = await client.get('/api/v1/node/5501')
        unchanged = await client.get('/api/v1/node/5501', headers={'If-None-Match': found.headers['etag']})
        missing = await client.get('/api/v1/node/999999')

    assert found.status_code == 200
    assert found.headers['etag'] == 'W/"node-5501-v4"'
    assert found.headers['cache-control'] == 'public, max-age=60, stale-while-revalidate=300, stale-if-error=604800'
    element = found.json()['elements'][0]
    assert element['@timezone_name'] == 'Europe/Warsaw'
    assert element['@timezone_offset'].startswith('UTC+')

    assert unchanged.status_code == 304
    assert unchanged.content == b''
    assert unchanged.headers['etag'] == 'W/"node-5501-v4"'
    assert unchanged.headers['cache-control'] == found.headers['cache-control']

    assert missing.status_code == 404
    assert missing.headers['cache-control'] == 'public, max-age=30'
    assert missing.headers['access-control-allow-origin'] == '*'


@pytest.mark.asyncio
async def test_tile_route_fast_path_matches_the_validated_route(database):
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        plain = await client.get('/api/v1/tile/4/0/0.mvt')
        padded = await client.get('/api/v1/tile/04/0/0.mvt')
        low_zoom = await client.get('/api/v1/tile/2/0/0.mvt')
        off_map = await client.get('/api/v1/tile/4/16/0.mvt')
        not_numeric = await client.get('/api/v1/tile/4/a/0.mvt')
        not_ascii = await client.get('/api/v1/tile/4/\u0661/0.mvt')

    assert plain.status_code == padded.status_code == 200
    assert plain.content == padded.content
    assert plain.headers['cache-control'] == padded.headers['cache-control']
    # Inputs the direct path declines keep FastAPI's validation responses.
    assert low_zoom.status_code == 422
    assert low_zoom.json()['detail'][0]['loc'] == ['path', 'z']
    assert off_map.status_code == 422
    assert off_map.json() == {'detail': 'Tile coordinates are outside the map'}
    assert not_numeric.status_code == 422
    assert not_numeric.json()['detail'][0]['loc'] == ['path', 'x']
    assert not_ascii.status_code == 422
    assert not_ascii.json()['detail'][0]['loc'] == ['path', 'x']


@pytest.mark.asyncio
async def test_tile_zoom_tier_cache_control_and_empty_tile_payload_reuse(database):
    from main import app
    from models.payload import TileKey
    from services.byte_cache import byte_cache
    from services.tile_service import EMPTY_AEDS_PAYLOAD, EMPTY_COUNTRY_TILE_PAYLOAD

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        low = await client.get('/api/v1/tile/4/0/0.mvt')
        mid = await client.get('/api/v1/tile/8/0/0.mvt')
        mid2 = await client.get('/api/v1/tile/12/0/0.mvt')
        high = await client.get('/api/v1/tile/15/0/0.mvt')

    assert low.headers['cache-control'] == (
        'public, max-age=14400, stale-while-revalidate=604800, stale-if-error=604800, no-transform'
    )
    assert 'cloudflare-cdn-cache-control' not in low.headers
    assert 's-maxage' not in low.headers['cache-control']

    for tile_resp in (mid, mid2):
        assert tile_resp.headers['cache-control'] == (
            'public, max-age=60, stale-while-revalidate=259200, stale-if-error=604800, no-transform'
        )
        assert tile_resp.headers['cloudflare-cdn-cache-control'] == (
            'public, max-age=300, stale-while-revalidate=259200, stale-if-error=604800'
        )
        assert 's-maxage' not in tile_resp.headers['cloudflare-cdn-cache-control']

    assert high.headers['cache-control'] == (
        'public, max-age=60, stale-while-revalidate=259200, stale-if-error=604800, no-transform'
    )
    assert 'cloudflare-cdn-cache-control' not in high.headers

    assert byte_cache.entries[TileKey(4, 0, 0)].payload is EMPTY_COUNTRY_TILE_PAYLOAD
    assert byte_cache.entries[TileKey(8, 0, 0)].payload is EMPTY_AEDS_PAYLOAD
    assert byte_cache.entries[TileKey(12, 0, 0)].payload is EMPTY_AEDS_PAYLOAD
    assert byte_cache.entries[TileKey(15, 0, 0)].payload is EMPTY_AEDS_PAYLOAD


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['PoolBusyError', 'ConnectionError'])
async def test_temporary_database_failure_returns_retryable_503(monkeypatch, failure):
    from gres import errors

    from main import app
    from services.aed_service import AEDService

    async def unavailable(_):
        raise getattr(errors, failure)('temporary database failure')

    monkeypatch.setattr(AEDService, 'get_by_id', staticmethod(unavailable))
    transport = httpx.ASGITransport(app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        response = await client.get('/api/v1/node/5501')

    assert response.status_code == 503
    assert response.headers['retry-after'] == '1'
    assert 'cache-control' not in response.headers


@pytest.mark.asyncio
async def test_tile_fast_path_sets_sentry_route_transaction_name(database):
    import sentry_sdk
    from sentry_sdk.tracing import Transaction

    from main import app

    with (
        sentry_sdk.new_scope(),
        sentry_sdk.start_transaction(name='http://test/api/v1/tile/15/0/0.mvt', source='url') as transaction,
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            response = await client.get('/api/v1/tile/15/0/0.mvt')
        assert response.status_code == 200
        assert isinstance(transaction, Transaction)
        assert transaction.name == '/api/v1/tile/{z}/{x}/{y}.mvt'
        assert transaction.source == 'route'
