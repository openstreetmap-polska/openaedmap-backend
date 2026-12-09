from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.routing import APIRoute
from sentry_sdk import get_isolation_scope
from starlette.responses import Response

from config import (
    DEFAULT_CACHE_MAX_AGE,
    TILE_AEDS_CACHE_STALE,
    TILE_COUNTRIES_CACHE_MAX_AGE,
    TILE_COUNTRIES_CACHE_STALE,
    TILE_COUNTRIES_MAX_Z,
    TILE_MAX_Z,
    TILE_MID_CACHE_CDN_MAX_AGE,
    TILE_MID_MAX_Z,
    TILE_MIN_Z,
)
from middlewares.cache_control_middleware import make_cache_control
from models.payload import Payload, TileKey
from payload_response import payload_response
from services.byte_cache import byte_cache
from services.tile_service import TileService


async def get_tile(
    request: Request,
    z: Annotated[int, Path(ge=TILE_MIN_Z, le=TILE_MAX_Z)],
    x: Annotated[int, Path(ge=0)],
    y: Annotated[int, Path(ge=0)],
):
    if x >= 2**z or y >= 2**z:
        raise HTTPException(422, 'Tile coordinates are outside the map')
    cdn_cache_control: str | None = None
    if z <= TILE_COUNTRIES_MAX_Z:
        ttl = TILE_COUNTRIES_CACHE_MAX_AGE
        stale = TILE_COUNTRIES_CACHE_STALE
        cache_control = make_cache_control(TILE_COUNTRIES_CACHE_MAX_AGE, TILE_COUNTRIES_CACHE_STALE, no_transform=True)
    elif z <= TILE_MID_MAX_Z:
        ttl = TILE_MID_CACHE_CDN_MAX_AGE
        stale = TILE_AEDS_CACHE_STALE
        cache_control = make_cache_control(DEFAULT_CACHE_MAX_AGE, TILE_AEDS_CACHE_STALE, no_transform=True)
        cdn_cache_control = make_cache_control(TILE_MID_CACHE_CDN_MAX_AGE, TILE_AEDS_CACHE_STALE)
    else:
        ttl = DEFAULT_CACHE_MAX_AGE
        stale = TILE_AEDS_CACHE_STALE
        cache_control = make_cache_control(DEFAULT_CACHE_MAX_AGE, TILE_AEDS_CACHE_STALE, no_transform=True)

    async def build() -> Payload:
        return await TileService.get_tile_payload(z, x, y)

    payload = await byte_cache.get(TileKey(z, x, y), build, ttl=ttl.total_seconds(), stale=stale.total_seconds())
    # Prevent the CDN from decompressing vector tiles.
    response = payload_response(request, payload)
    response.headers['Cache-Control'] = cache_control
    if cdn_cache_control is not None:
        response.headers['Cloudflare-CDN-Cache-Control'] = cdn_cache_control
    return response


class TileAPIRoute(APIRoute):
    """The tile route, with a direct path for in-range decimal coordinates.

    Tiles are the hot path, and FastAPI's generic parameter resolution is most of
    their per-request CPU. Coordinates spelled as short ASCII decimals within the
    map call the endpoint directly; anything else (other spellings, out-of-range
    values, validation errors) goes through the standard handler, so error
    responses and the OpenAPI entry are unchanged. Fall back entirely if the
    endpoint ever gains dependencies.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        standard = super().get_route_handler()
        transaction_name = self.path

        async def handler(request: Request) -> Response:
            params = request.path_params
            z_text, x_text, y_text = params['z'], params['x'], params['y']
            if (
                len(z_text) <= 2
                and z_text.isascii()
                and z_text.isdecimal()
                and len(x_text) <= 5
                and x_text.isascii()
                and x_text.isdecimal()
                and len(y_text) <= 5
                and y_text.isascii()
                and y_text.isdecimal()
            ):
                z, x, y = int(z_text), int(x_text), int(y_text)
                if TILE_MIN_Z <= z <= TILE_MAX_Z and max(x, y) < 1 << z:
                    get_isolation_scope().set_transaction_name(transaction_name, source='route')
                    return await get_tile(request, z, x, y)
            return await standard(request)

        return handler


def add_route(app: FastAPI) -> None:
    """Register the tile route on the application's own router.

    Call it before including other routers: FastAPI walks included routers on
    every request, and tiles are the hot path.
    """
    app.router.add_api_route(
        '/api/v1/tile/{z}/{x}/{y}.mvt',
        get_tile,
        methods=['GET'],
        route_class_override=TileAPIRoute,
    )
