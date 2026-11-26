from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send
from starlette_compress import CompressMiddleware as _CompressMiddleware


class CompressMiddleware(_CompressMiddleware):
    """
    Wrap ``starlette_compress.CompressMiddleware`` to deduplicate ``Vary`` tokens.

    Starlette's ``MutableHeaders.add_vary_header`` appends unconditionally, so
    identity responses that already declare ``Vary: Accept-Encoding`` would
    otherwise emit ``Vary: Accept-Encoding, Accept-Encoding``.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await super().__call__(scope, receive, send)
            return

        async def dedup_send(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(raw=message['headers'])
                vary_values = headers.getlist('vary')
                if len(vary_values) > 1 or (len(vary_values) == 1 and ',' in vary_values[0]):
                    seen: list[str] = []
                    seen_lower: set[str] = set()
                    for raw in vary_values:
                        for token in raw.split(','):
                            stripped = token.strip()
                            key = stripped.lower()
                            if stripped and key not in seen_lower:
                                seen_lower.add(key)
                                seen.append(stripped)
                    headers['Vary'] = ', '.join(seen)
            await send(message)

        await super().__call__(scope, receive, dedup_send)
