from collections.abc import Sequence

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_SAFELISTED_HEADERS = frozenset({'accept', 'accept-language', 'content-language', 'content-type'})


class PublicCORSMiddleware:
    """
    Emit unconditional wildcard CORS on public responses without ``Vary: Origin``.

    Cloudflare Zone CDN ignores ``Vary: Origin``, so conditional CORS middleware
    allows same-origin requests without ``Origin`` to populate shared cache entries
    lacking ``Access-Control-Allow-Origin``.
    """

    __slots__ = (
        'allow_headers',
        'allow_headers_header',
        'allow_methods',
        'allow_methods_header',
        'app',
        'max_age',
    )

    def __init__(
        self,
        app: ASGIApp,
        *,
        allow_methods: Sequence[str] = ('GET', 'HEAD', 'POST'),
        allow_headers: Sequence[str] = ('baggage', 'sentry-trace', 'Content-Type'),
        max_age: int = 86400,
    ) -> None:
        self.app = app
        self.allow_methods = frozenset(method.upper() for method in allow_methods)
        self.allow_methods_header = ', '.join(method.upper() for method in allow_methods)
        self.allow_headers = _SAFELISTED_HEADERS | frozenset(header.lower() for header in allow_headers)
        self.allow_headers_header = ', '.join(allow_headers)
        self.max_age = str(max_age)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        if (
            scope['method'] == 'OPTIONS'
            and 'origin' in request_headers
            and 'access-control-request-method' in request_headers
        ):
            response = self._preflight_response(request_headers)
            await response(scope, receive, send)
            return

        async def wrapper(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(raw=message['headers'])
                headers['Access-Control-Allow-Origin'] = '*'
            await send(message)

        await self.app(scope, receive, wrapper)

    def _preflight_response(self, request_headers: Headers) -> PlainTextResponse:
        requested_method = request_headers['access-control-request-method'].strip().upper()
        failures: list[str] = []
        if requested_method not in self.allow_methods:
            failures.append('method')

        requested_headers = request_headers.get('access-control-request-headers')
        if requested_headers is not None:
            for header in requested_headers.split(','):
                normalized = header.strip().lower()
                if normalized and normalized not in self.allow_headers:
                    failures.append('headers')
                    break

        if failures:
            return PlainTextResponse(f'Disallowed CORS {", ".join(failures)}', status_code=400)

        return PlainTextResponse(
            'OK',
            status_code=200,
            headers={
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': self.allow_methods_header,
                'Access-Control-Allow-Headers': self.allow_headers_header,
                'Access-Control-Max-Age': self.max_age,
            },
        )
