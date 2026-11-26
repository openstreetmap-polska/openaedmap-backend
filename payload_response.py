import re
from collections.abc import Iterable
from datetime import UTC, datetime
from email.utils import format_datetime

from starlette.requests import Request
from starlette.responses import Response

from models.payload import Payload

_ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"')
_ENCODING_PRIORITY = ('zstd', 'br', 'gzip')


def negotiate_encoding(accept_encoding: str | None, available: Iterable[str]) -> str | None:
    """Select the highest-priority content coding accepted by the client."""
    available_set = set(available)
    if not accept_encoding or not available_set:
        return None

    qualities: dict[str, float] = {}
    wildcard_q: float | None = None
    for item in accept_encoding.split(','):
        coding, separator, params = item.partition(';')
        coding = coding.strip().lower()
        if not coding:
            continue
        q = 1.0
        if separator:
            for param in params.split(';'):
                key, _, value = param.strip().partition('=')
                if key.strip().lower() == 'q':
                    try:
                        q = float(value.strip())
                    except ValueError:
                        q = 0.0
                    break
        if coding == '*':
            wildcard_q = q
        elif coding in _ENCODING_PRIORITY:
            qualities[coding] = q

    best_encoding: str | None = None
    best_q = 0.0
    for encoding in _ENCODING_PRIORITY:
        if encoding not in available_set:
            continue
        q = qualities.get(encoding, wildcard_q if wildcard_q is not None else 0.0)
        if q > best_q:
            best_encoding = encoding
            best_q = q
    return best_encoding


def is_not_modified(request: Request, etag: str) -> bool:
    values = request.headers.getlist('if-none-match')
    if not values:
        return False
    condition = ', '.join(values)
    if condition.strip() == '*':
        return True
    target = etag.removeprefix('W/')
    return any(match[0].removeprefix('W/') == target for match in _ENTITY_TAG.finditer(condition))


def payload_response(request: Request, payload: Payload) -> Response:
    accept_encodings = request.headers.getlist('accept-encoding')
    accept_encoding = ', '.join(accept_encodings) if accept_encodings else None
    encoding = negotiate_encoding(accept_encoding, payload.encoded) if payload.encoded else None
    etag = payload.etag_for(encoding)

    now = datetime.now(UTC)
    headers: dict[str, str] = {
        'ETag': etag,
        'Date': format_datetime(payload.date or now, usegmt=True),
    }
    if payload.date is not None:
        headers['Age'] = str(max(0, int((now - payload.date).total_seconds())))
    if payload.compressible:
        headers['Vary'] = 'Accept-Encoding'

    if is_not_modified(request, etag):
        return Response(status_code=304, headers=headers)

    if encoding is not None:
        headers['Content-Encoding'] = encoding
        body = payload.encoded[encoding]
    else:
        body = payload.content
    return Response(body, headers=headers, media_type=payload.content_type)
