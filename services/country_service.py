import json
import logging
from asyncio import Event, sleep, to_thread
from collections.abc import Iterable
from datetime import timedelta
from hashlib import blake2b
from time import time
from typing import NoReturn

from gres import scalar
from sentry_sdk import start_transaction, trace

from config import COUNTRY_UPDATE_DELAY
from country_code_assigner import CountryCodeAssigner
from db import connection, publication
from models.country import CountrySummary
from models.osm_country import OSMCountry
from models.payload import CountryGeometriesKey, CountryNamesKey, Payload
from osm_countries import get_osm_countries
from services.byte_cache import byte_cache
from services.state_service import StateService, set_state
from services.tile_service import TileService
from utils import retry_exponential

# ~1.3 CSS pixels at max country zoom z=5 (11.25 deg / 512 px = 0.022 deg/px); keeps compressed GeoJSON ~180-190 KiB.
_GEOMETRIES_SIMPLIFY_TOLERANCE = 0.03
_NAMES_CACHE_TTL = timedelta(minutes=5).total_seconds()
_NAMES_CACHE_STALE = timedelta(days=7).total_seconds()
_GEOMETRIES_CACHE_TTL = timedelta(days=7).total_seconds()
_GEOMETRIES_CACHE_STALE = timedelta(days=7).total_seconds()

_known_languages: frozenset[str] | None = None


class CountryService:
    @staticmethod
    def invalidate_cache() -> None:
        global _known_languages
        _known_languages = None
        byte_cache.invalidate(lambda key: isinstance(key, (CountryGeometriesKey, CountryNamesKey)))

    @staticmethod
    async def update_db_task(started: Event) -> NoReturn:
        if await StateService.get('country') is not None:
            started.set()
        while True:
            with start_transaction(op='db.update', name=CountryService.update_db_task.__qualname__):
                await _update_db()
            started.set()
            await sleep(COUNTRY_UPDATE_DELAY.total_seconds())

    @staticmethod
    @trace
    async def exists(code: str) -> bool:
        async with connection() as conn:
            return await conn.fetch_one(
                'SELECT EXISTS(SELECT 1 FROM country WHERE code = $1)', (code,), row=scalar(bool)
            )

    @staticmethod
    @trace
    async def get_names() -> list[CountrySummary]:
        global _known_languages
        async with connection() as conn:
            countries = await conn.fetch_all(
                """
                SELECT code, names, feature_count FROM (
                    SELECT code, names, coalesce(feature_count, 0) AS feature_count, false AS world
                    FROM country LEFT JOIN country_count USING (code)
                    UNION ALL
                    SELECT 'WORLD', '{"default":"World"}', feature_count, true FROM map_revision
                ) summaries
                ORDER BY world, code
                """,
                row=CountrySummary,
            )
        languages: set[str] = set()
        for country in countries:
            languages.update(key for key in country.names if key != 'default')
        _known_languages = frozenset(languages)
        return countries

    @staticmethod
    @trace
    async def get_names_payload(language: str | None) -> Payload:
        prefetched: list[CountrySummary] | None = None
        if language is None:
            cache_key = CountryNamesKey(None)
        else:
            if _known_languages is None:
                prefetched = await CountryService.get_names()
            known = _known_languages or frozenset()
            # Map unknown valid language codes to one shared default-only cache entry.
            cache_key = CountryNamesKey(language if language in known else '')

        async def build() -> Payload:
            countries = prefetched if prefetched is not None else await CountryService.get_names()
            return await to_thread(_build_names_payload, countries, cache_key.language)

        return await byte_cache.get(cache_key, build, ttl=_NAMES_CACHE_TTL, stale=_NAMES_CACHE_STALE)

    @staticmethod
    @trace
    async def get_geometries_payload() -> Payload:
        async def build() -> Payload:
            async with connection() as conn, conn.transaction(isolation='repeatable_read', read_only=True):
                country_revision = await conn.fetch_one('SELECT country_revision FROM map_revision', row=scalar(int))
                fingerprint = await conn.fetch_optional(
                    "SELECT data->>'fingerprint' FROM state WHERE key = 'country'", row=scalar(str | None)
                )
                rows = await conn.fetch_all(
                    """
                    SELECT
                        code,
                        names->>'default' AS default_name,
                        ST_AsGeoJSON(ST_SimplifyPreserveTopology(geometry, $1), 2) AS border_geojson,
                        ST_AsGeoJSON(label_position, 4) AS label_geojson
                    FROM country
                    ORDER BY code
                    """,
                    (_GEOMETRIES_SIMPLIFY_TOLERANCE,),
                    row=tuple,
                )
            return await to_thread(_build_geometries_payload, rows, country_revision, fingerprint)

        return await byte_cache.get(
            CountryGeometriesKey(), build, ttl=_GEOMETRIES_CACHE_TTL, stale=_GEOMETRIES_CACHE_STALE
        )


def _build_names_payload(countries: list[CountrySummary], language: str | None) -> Payload:
    items = []
    for country in countries:
        if language is None:
            country_names = country.names
        elif language and language in country.names:
            country_names = {language: country.names[language]}
        elif 'default' in country.names:
            country_names = {'default': country.names['default']}
        else:
            country_names = {}
        items.append({
            'country_code': country.code,
            'country_names': country_names,
            'feature_count': country.feature_count,
            'data_path': f'/api/v1/countries/{country.code}.geojson',
        })
    content = json.dumps(items, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    return Payload.create(content, 'application/json; charset=utf-8')


def _build_geometries_payload(
    rows: list[tuple[str, str | None, str, str]],
    country_revision: int,
    fingerprint: str | None,
) -> Payload:
    features: list[str] = []
    for code, default_name, border_geojson, label_geojson in rows:
        code_json = json.dumps(code, ensure_ascii=False)
        name_json = json.dumps(default_name, ensure_ascii=False)
        features.append(
            f'{{"type":"Feature","geometry":{border_geojson},'
            f'"properties":{{"kind":"border","country_code":{code_json}}}}}'
        )
        features.append(
            f'{{"type":"Feature","geometry":{label_geojson},'
            f'"properties":{{"kind":"label","country_code":{code_json},"default_name":{name_json}}}}}'
        )
    content = ('{"type":"FeatureCollection","features":[' + ','.join(features) + ']}').encode('utf-8')
    tag_id = fingerprint[:16] if fingerprint else blake2b(content, digest_size=8).hexdigest()
    return Payload.create(
        content,
        'application/geo+json; charset=utf-8',
        etag_base=f'countries-geo-r{country_revision}-{tag_id}',
    )


@retry_exponential(None, start=4)
@trace
async def _update_db() -> None:
    state = await StateService.get('country')
    if state is not None and time() - state['checked_at'] < COUNTRY_UPDATE_DELAY.total_seconds():
        return
    countries = await get_osm_countries()
    if len(countries) < 210:
        raise ValueError(f'Incomplete country artifact: {len(countries)} countries')
    records = await to_thread(_country_records, countries)
    fingerprint = await to_thread(lambda: blake2b(json.dumps(records).encode(), digest_size=16).hexdigest())
    new_state = {
        'update_timestamp': max(c.timestamp for c in countries),
        'checked_at': time(),
        'fingerprint': fingerprint,
    }
    replacing = False

    def invalidate() -> None:
        if replacing:
            TileService.invalidate_all()
            CountryService.invalidate_cache()

    async with publication(invalidate) as conn:
        current = await conn.fetch_optional("SELECT data FROM state WHERE key = 'country'", row=scalar(dict))
        if current != state:
            return
        if state is not None and state.get('fingerprint') == fingerprint:
            await set_state(conn, 'country', new_state)
            return
        await conn.execute(
            'CREATE TEMP TABLE incoming_country (code varchar(8) PRIMARY KEY, names jsonb, geometry jsonb, label jsonb) '
            'ON COMMIT DROP'
        )
        await conn.copy_from_rows('incoming_country', records, columns=('code', 'names', 'geometry', 'label'))
        invalid = await conn.fetch_optional(
            """
            SELECT code FROM incoming_country
            WHERE NOT ST_IsValid(ST_GeomFromGeoJSON(geometry)) OR ST_IsEmpty(ST_GeomFromGeoJSON(geometry))
              OR GeometryType(ST_GeomFromGeoJSON(geometry)) NOT IN ('POLYGON', 'MULTIPOLYGON')
              OR GeometryType(ST_GeomFromGeoJSON(label)) <> 'POINT'
            LIMIT 1
            """,
            row=scalar(str),
        )
        if invalid is not None:
            raise ValueError(f'Invalid country geometry: {invalid}')
        replacing = True
        await conn.execute('DELETE FROM country')
        await conn.execute("""
            INSERT INTO country SELECT code, names, ST_GeomFromGeoJSON(geometry), ST_GeomFromGeoJSON(label)
            FROM incoming_country
        """)
        await conn.execute('ANALYZE country')
        await conn.execute('SELECT assign_country_codes()')
        await conn.execute('SELECT refresh_map_counts()')
        await conn.execute('SELECT prepare_country_tiles()')
        await conn.execute('UPDATE map_revision SET revision = revision + 1, country_revision = country_revision + 1')
        await set_state(conn, 'country', new_state)
        await conn.execute('ANALYZE aed; ANALYZE country_tile; ANALYZE country_count')
    logging.info('Published %d countries and complete AED memberships', len(records))


def _country_records(countries: Iterable[OSMCountry]) -> list[tuple[str, str, str, str]]:
    assigner = CountryCodeAssigner()
    records = []
    for country in countries:
        code = assigner.get_unique(country.tags)
        names = _get_names(country.tags)
        if not 2 <= len(code) <= 8 or code == 'WORLD' or 'default' not in names:
            raise ValueError(f'Invalid country identity: {code}')
        records.append((
            code,
            json.dumps(names, ensure_ascii=False, sort_keys=True),
            json.dumps(country.geometry, sort_keys=True),
            json.dumps(country.representative_point, sort_keys=True),
        ))
    return sorted(records)


def _get_names(tags: dict[str, str]) -> dict[str, str]:
    names = {}
    for key in ('name:en', 'int_name', 'name'):
        if default := tags.get(key):
            names['default'] = default
            break
    names.update((k[5:].upper(), v) for k, v in tags.items() if k.startswith('name:'))
    return names
