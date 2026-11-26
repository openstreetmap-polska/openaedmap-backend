import re
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from middlewares.cache_control_middleware import cache_control
from payload_response import payload_response
from services.country_service import CountryService
from services.export_service import GeoJSONResponse

router = APIRouter(prefix='/countries')

_LANGUAGE_RE = re.compile(r'^[A-Z0-9_-]{1,16}$')


def _canonicalize_language(language: str | None) -> str | None:
    if language is None:
        return None
    normalized = language.strip().upper()
    if not normalized:
        return None
    if not _LANGUAGE_RE.fullmatch(normalized):
        raise HTTPException(422, 'Invalid language code')
    return normalized


@router.get('/names')
@cache_control(
    timedelta(minutes=5),
    stale=timedelta(days=7),
    stale_if_error=timedelta(days=7),
    cdn_max_age=timedelta(minutes=15),
)
async def get_names(request: Request, language: str | None = None):
    canonical_language = _canonicalize_language(language)
    payload = await CountryService.get_names_payload(canonical_language)
    return payload_response(request, payload)


@router.get('/geometries.geojson')
@cache_control(timedelta(days=7), stale=timedelta(days=7), stale_if_error=timedelta(days=30))
async def get_geometries(request: Request):
    payload = await CountryService.get_geometries_payload()
    return payload_response(request, payload)


@router.get('/{country_code}.geojson')
@cache_control(timedelta(hours=1), stale=timedelta(days=1), stale_if_error=timedelta(days=7))
async def get_geojson(country_code: Annotated[str, Path(min_length=2, max_length=8)]):
    if country_code != 'WORLD' and not await CountryService.exists(country_code):
        return Response(
            f'Country {country_code!r} not found',
            status_code=404,
            headers={'Cache-Control': 'public, max-age=300'},
        )
    return GeoJSONResponse(country_code)
