from contextvars import ContextVar
from datetime import timedelta
from functools import lru_cache, wraps

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

DEFAULT_STALE_IF_ERROR = timedelta(days=7)

_cache_context: ContextVar[list[tuple[str, str | None]]] = ContextVar('Cache_context')


@lru_cache(128)
def make_cache_control(
    max_age: timedelta,
    stale: timedelta | None = None,
    *,
    stale_if_error: timedelta | None = DEFAULT_STALE_IF_ERROR,
    immutable: bool = False,
    no_transform: bool = False,
) -> str:
    parts = ['public', f'max-age={int(max_age.total_seconds())}']
    if immutable:
        parts.append('immutable')
    if stale is not None:
        parts.append(f'stale-while-revalidate={int(stale.total_seconds())}')
    if stale_if_error is not None:
        parts.append(f'stale-if-error={int(stale_if_error.total_seconds())}')
    if no_transform:
        parts.append('no-transform')
    return ', '.join(parts)


class CacheControlMiddleware:
    """
    Add Cache-Control and optional Cloudflare-CDN-Cache-Control headers from `@cache_control`.
    """

    __slots__ = ('app',)

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        if scope['method'] not in ('GET', 'HEAD'):
            await self.app(scope, receive, send)
            return

        async def wrapper(message: Message) -> None:
            if message['type'] == 'http.response.start':
                status_code: int = message['status']

                if (200 <= status_code < 300 or status_code in (301, 304)) and context:
                    cache_control_header, cdn_cache_control_header = context[0]
                    headers = MutableHeaders(raw=message['headers'])
                    headers.setdefault('Cache-Control', cache_control_header)
                    if cdn_cache_control_header is not None:
                        headers.setdefault('Cloudflare-CDN-Cache-Control', cdn_cache_control_header)

            await send(message)

        context: list[tuple[str, str | None]] = []
        token = _cache_context.set(context)
        try:
            await self.app(scope, receive, wrapper)
        finally:
            _cache_context.reset(token)


def cache_control(
    max_age: timedelta,
    stale: timedelta | None = None,
    *,
    stale_if_error: timedelta | None = DEFAULT_STALE_IF_ERROR,
    cdn_max_age: timedelta | None = None,
    immutable: bool = False,
    no_transform: bool = False,
):
    """
    Decorator to set the Cache-Control (and optional Cloudflare-CDN-Cache-Control) header for an endpoint.
    """

    header = make_cache_control(
        max_age, stale, stale_if_error=stale_if_error, immutable=immutable, no_transform=no_transform
    )
    cdn_header = (
        make_cache_control(cdn_max_age, stale, stale_if_error=stale_if_error, immutable=immutable)
        if cdn_max_age is not None
        else None
    )

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            context = _cache_context.get(None)
            if context is not None:
                context.append((header, cdn_header))
            return await func(*args, **kwargs)

        return wrapper

    return decorator
