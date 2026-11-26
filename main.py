from asyncio import Event, TaskGroup
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI

import http_client
from api.v1 import countries, node, photos, tile
from db import close_database, open_database
from json_response import JSONResponseUTF8
from middlewares.cache_control_middleware import CacheControlMiddleware
from middlewares.compress_middleware import CompressMiddleware
from middlewares.cors_middleware import PublicCORSMiddleware
from middlewares.version_middleware import VersionMiddleware
from services.aed_service import AEDService
from services.byte_cache import byte_cache, image_cache
from services.country_service import CountryService
from services.export_service import exports


@asynccontextmanager
async def lifespan(_):
    async with http_client.lifespan():
        await open_database()
        try:
            async with TaskGroup() as tg:
                country_started = Event()
                tg.create_task(CountryService.update_db_task(country_started))
                await country_started.wait()
                aed_started = Event()
                tg.create_task(AEDService.update_db_task(aed_started))
                await aed_started.wait()

                yield

                tg.cancel()
        finally:
            await byte_cache.close()
            await image_cache.close()
            await exports.close()
            await close_database()


app = FastAPI(lifespan=lifespan, default_response_class=JSONResponseUTF8)
app.add_middleware(CacheControlMiddleware)
app.add_middleware(CompressMiddleware)
app.add_middleware(
    PublicCORSMiddleware,
    allow_methods=('GET', 'HEAD', 'POST'),
    allow_headers=('baggage', 'sentry-trace', 'Content-Type'),
    max_age=int(timedelta(days=1).total_seconds()),
)
app.add_middleware(VersionMiddleware)
for router in (countries.router, node.router, photos.router, tile.router):
    app.include_router(router, prefix='/api/v1')
