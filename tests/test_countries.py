import asyncio
import json
from compression import zstd

import httpx
import pytest

from tests.asgi_helpers import body, request
from tests.data import seed_aeds, seed_countries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('language', 'names'),
    [
        (None, {'default': 'Japan', 'JA': '日本', 'DE': 'Japan (DE)'}),
        ('JA', {'JA': '日本'}),
        (' ja ', {'JA': '日本'}),
        ('missing', {'default': 'Japan'}),
    ],
)
async def test_names_language_and_exact_world_count(database, language, names):
    from main import app

    await seed_countries([
        ('AA', {'default': 'Japan', 'JA': '日本', 'DE': 'Japan (DE)'}, 'POLYGON((0 0,4 0,4 4,0 4,0 0))', 2, 2),
        ('BB', {'default': 'Overlap'}, 'POLYGON((0 0,4 0,4 4,0 4,0 0))', 2, 2),
    ])
    await seed_aeds([
        (201, 1, {}, 2, 2, ['AA', 'AA', 'BB']),
        (202, 1, {}, 50, 50, []),
    ])
    params = {'language': language} if language is not None else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        response = await client.get('/api/v1/countries/names', params=params)
        unchanged = await client.get(
            '/api/v1/countries/names', params=params, headers={'If-None-Match': response.headers['etag']}
        )

    assert response.status_code == 200
    result = response.json()
    assert result[0]['country_names'] == names
    assert [c['feature_count'] for c in result] == [1, 1, 2]
    assert result[-1]['country_code'] == 'WORLD'
    assert unchanged.status_code == 304
    assert unchanged.headers['etag'] == response.headers['etag']
    assert unchanged.headers['cache-control'] == response.headers['cache-control']
    assert unchanged.headers['cloudflare-cdn-cache-control'] == response.headers['cloudflare-cdn-cache-control']


@pytest.mark.asyncio
async def test_names_rejects_invalid_language_and_deduplicates_unknown_languages(database):
    from main import app
    from models.payload import CountryNamesKey
    from services.byte_cache import byte_cache

    await seed_countries([
        ('PL', {'default': 'Poland', 'PL': 'Polska'}, 'POLYGON((14 49,24 49,24 55,14 55,14 49))', 19, 52),
    ])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        for invalid in ('../etc', 'a' * 17, 'en;q=1', 'pl/de'):
            bad = await client.get('/api/v1/countries/names', params={'language': invalid})
            assert bad.status_code == 422

        first = await client.get('/api/v1/countries/names', params={'language': 'ZZZ1'})
        second = await client.get('/api/v1/countries/names', params={'language': 'ZZZ2'})

    assert first.status_code == second.status_code == 200
    assert first.json()[0]['country_names'] == {'default': 'Poland'}
    assert second.json() == first.json()
    name_keys = [key for key in byte_cache.entries if isinstance(key, CountryNamesKey)]
    assert name_keys == [CountryNamesKey('')]


@pytest.mark.asyncio
async def test_names_cache_invalidates_when_aed_counts_change(database):
    from config import PLANET_REPLICA_URL
    from main import app
    from models.aed import AED
    from planet_diffs import ReplicationBatch
    from services.aed_service import AEDService
    from services.byte_cache import byte_cache
    from services.state_service import StateService

    await seed_countries([
        ('PL', {'default': 'Poland', 'PL': 'Polska'}, 'POLYGON((14 49,24 49,24 55,14 55,14 49))', 19, 52),
    ])
    await StateService.set('aed', {'feed': PLANET_REPLICA_URL, 'sequence': 10, 'update_timestamp': 1})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        before = await client.get('/api/v1/countries/names', params={'language': 'PL'})
        assert before.json()[0]['feature_count'] == 0

        await AEDService.publish(
            ReplicationBatch(11, 11, 2, (AED(901, 1, {'emergency': 'defibrillator'}, 19.0, 52.0),)), 10
        )
        # First hit serves stale and triggers background refresh.
        stale = await client.get('/api/v1/countries/names', params={'language': 'PL'})
        assert stale.json()[0]['feature_count'] == 0
        await asyncio.gather(*byte_cache.active)

        after = await client.get(
            '/api/v1/countries/names', params={'language': 'PL'}, headers={'If-None-Match': before.headers['etag']}
        )
        assert after.status_code == 200
        assert after.json()[0]['feature_count'] == 1
        assert after.headers['etag'] != before.headers['etag']


@pytest.mark.asyncio
async def test_geometries_geojson_serves_borders_labels_precompressed_and_invalidates(database):
    from db import connection
    from main import app
    from services.country_service import CountryService
    from services.state_service import StateService

    await seed_countries([
        ('DE', {'default': 'Germany', 'DE': 'Deutschland'}, 'POLYGON((6 47,15 47,15 55,6 55,6 47))', 10.5, 51.0),
        ('PL', {'default': 'Poland', 'PL': 'Polska'}, 'POLYGON((14 49,24 49,24 55,14 55,14 49))', 19.0, 52.0),
    ])
    await StateService.set('country', {'update_timestamp': 100, 'checked_at': 100, 'fingerprint': 'a1b2c3d4e5f60718'})
    async with connection() as conn:
        await conn.execute('UPDATE map_revision SET country_revision = 3')

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        as_zstd = await client.get('/api/v1/countries/geometries.geojson', headers={'Accept-Encoding': 'zstd'})
        as_br = await client.get('/api/v1/countries/geometries.geojson', headers={'Accept-Encoding': 'br'})
        unchanged = await client.get(
            '/api/v1/countries/geometries.geojson',
            headers={'Accept-Encoding': 'br', 'If-None-Match': as_br.headers['etag']},
        )

    assert as_zstd.status_code == as_br.status_code == 200
    assert as_zstd.headers['content-type'] == 'application/geo+json; charset=utf-8'
    assert as_zstd.headers['content-encoding'] == 'zstd'
    assert as_zstd.headers['etag'] == '"countries-geo-r3-a1b2c3d4e5f60718:zstd"'
    assert as_br.headers['etag'] == '"countries-geo-r3-a1b2c3d4e5f60718:br"'
    assert as_zstd.headers['cache-control'] == (
        'public, max-age=604800, stale-while-revalidate=604800, stale-if-error=2592000'
    )
    assert as_zstd.headers.get_list('vary') == ['Accept-Encoding']
    assert unchanged.status_code == 304
    assert unchanged.headers['etag'] == as_br.headers['etag']

    geojson = json.loads(zstd.decompress(as_zstd.content))
    assert geojson == as_br.json()
    assert geojson['type'] == 'FeatureCollection'
    borders = [f for f in geojson['features'] if f['properties']['kind'] == 'border']
    labels = [f for f in geojson['features'] if f['properties']['kind'] == 'label']
    assert [f['properties']['country_code'] for f in borders] == ['DE', 'PL']
    assert all(f['geometry']['type'] in ('Polygon', 'MultiPolygon') for f in borders)
    assert [f['properties'] for f in labels] == [
        {'kind': 'label', 'country_code': 'DE', 'default_name': 'Germany'},
        {'kind': 'label', 'country_code': 'PL', 'default_name': 'Poland'},
    ]
    assert [f['geometry']['type'] for f in labels] == ['Point', 'Point']

    # Simulate a weekly country update invalidating the cache.
    async with connection() as conn:
        await conn.execute('UPDATE map_revision SET country_revision = 4')
    await StateService.set('country', {'update_timestamp': 200, 'checked_at': 200, 'fingerprint': 'ffeeddccbbaa9988'})
    CountryService.invalidate_cache()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        updated = await client.get(
            '/api/v1/countries/geometries.geojson',
            headers={'Accept-Encoding': 'br', 'If-None-Match': as_br.headers['etag']},
        )
    assert updated.status_code == 200
    assert updated.headers['etag'] == '"countries-geo-r4-ffeeddccbbaa9988:br"'


@pytest.mark.asyncio
@pytest.mark.parametrize(('country', 'expected'), [('WORLD', {302, 303}), ('AA', {302}), ('EMPTY', set())])
async def test_geojson_preserves_ids_tags_precision_and_membership(database, country, expected):
    from api.v1.countries import get_geojson

    await seed_countries([
        ('AA', {'default': 'Alpha'}, 'POLYGON((0 0,4 0,4 4,0 4,0 0))', 2, 2),
        ('EMPTY', {'default': 'Empty'}, 'POLYGON((10 10,14 10,14 14,10 14,10 10))', 12, 12),
    ])
    await seed_aeds([
        (302, 7, {'name': 'Défibrillateur', 'access': 'yes'}, 179.25, -45.75, ['AA']),
        (303, 4, {'access': 'private'}, -12.5, 60.125, []),
    ])
    result = json.loads(body(await request(await get_geojson(country))))
    assert result['type'] == 'FeatureCollection'
    features = {f['properties']['@osm_id']: f for f in result['features']}
    assert features.keys() == expected
    if 302 in expected:
        assert features[302] == {
            'type': 'Feature',
            'geometry': {'type': 'Point', 'coordinates': [179.25, -45.75]},
            'properties': {
                '@osm_type': 'node',
                '@osm_id': 302,
                '@osm_version': 7,
                'name': 'Défibrillateur',
                'access': 'yes',
            },
        }
    if 303 in expected:
        assert features[303]['geometry']['coordinates'] == [-12.5, 60.125]


@pytest.mark.asyncio
async def test_geojson_rejects_unknown_country_before_acquiring_export_semaphore(database):
    from main import app
    from services.export_service import exports

    await seed_countries([
        ('AA', {'default': 'Alpha'}, 'POLYGON((0 0,4 0,4 4,0 4,0 0))', 2, 2),
    ])
    async with (
        exports.slot,
        asyncio.timeout(2),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client,
    ):
        response = await client.get('/api/v1/countries/NOPE.geojson')

    assert response.status_code == 404
    assert response.headers['cache-control'] == 'public, max-age=300'


@pytest.mark.asyncio
async def test_geojson_preserves_int64_unicode_and_raw_tag_precedence(database):
    from api.v1.countries import get_geojson

    await seed_aeds([
        (
            9007199254740993,
            9,
            {'@osm_type': 'raw', 'name': '日本\n"\\', 'empty': ''},
            17.03090941234567,
            -0.00000001234567,
            [],
        ),
    ])
    feature = json.loads(body(await request(await get_geojson('WORLD'))))['features'][0]
    assert feature['properties']['@osm_id'] == 9007199254740993
    assert feature['properties']['@osm_type'] == 'raw'
    assert feature['properties']['name'] == '日本\n"\\'
    assert feature['geometry']['coordinates'] == [17.03090941234567, -0.00000001234567]
