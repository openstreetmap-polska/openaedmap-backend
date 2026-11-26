from compression import zstd

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from middlewares.cache_control_middleware import CacheControlMiddleware, cache_control
from middlewares.compress_middleware import CompressMiddleware
from middlewares.cors_middleware import PublicCORSMiddleware
from models.payload import Payload
from payload_response import payload_response


@pytest.mark.asyncio
async def test_precompressed_payload_negotiates_encoding_etag_304_and_single_vary():
    from datetime import timedelta

    content = ('{"message":"' + 'public representation ' * 200 + '"}').encode('utf-8')
    payload = await Payload.create_async(content, 'application/json; charset=utf-8')

    assert set(payload.encoded) == {'zstd', 'br', 'gzip'}
    # RFC 9659 caps HTTP zstd decoder window size at 8 MiB (window_log <= 23); verify <= 4 MiB works.
    assert (
        zstd.decompress(payload.encoded['zstd'], options={int(zstd.DecompressionParameter.window_log_max): 22})
        == content
    )

    @cache_control(timedelta(seconds=60), timedelta(seconds=300))
    async def endpoint(request):
        return payload_response(request, payload)

    app = Starlette(routes=[Route('/payload', endpoint, methods=['GET', 'HEAD'])])
    app.add_middleware(CacheControlMiddleware)
    app.add_middleware(CompressMiddleware)
    app.add_middleware(PublicCORSMiddleware)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        as_zstd = await client.get('/payload', headers={'Accept-Encoding': 'zstd, br, gzip'})
        head_zstd = await client.head('/payload', headers={'Accept-Encoding': 'zstd, br, gzip'})
        as_br = await client.get('/payload', headers={'Accept-Encoding': 'br, gzip'})
        as_gzip = await client.get('/payload', headers={'Accept-Encoding': 'gzip'})
        as_identity = await client.get('/payload', headers={'Accept-Encoding': 'identity'})

        unchanged_gzip = await client.get(
            '/payload',
            headers={
                'If-None-Match': f'"unrelated", W/{as_gzip.headers["etag"]}',
                'Accept-Encoding': 'gzip',
            },
        )
        cross_encoding = await client.get(
            '/payload',
            headers={
                'If-None-Match': as_gzip.headers['etag'],
                'Accept-Encoding': 'identity',
            },
        )
        mismatch = await client.get(
            '/payload',
            headers={
                'If-None-Match': '"different"',
                'If-Modified-Since': 'Thu, 01 Jan 2099 00:00:00 GMT',
                'Accept-Encoding': 'identity',
            },
        )
        wildcard = await client.get('/payload', headers={'If-None-Match': '*'})

    assert as_zstd.headers['content-encoding'] == 'zstd'
    assert zstd.decompress(as_zstd.content) == content
    assert as_zstd.headers['etag'].endswith(':zstd"')

    assert as_br.headers['content-encoding'] == 'br'
    assert as_br.content == content
    assert as_br.headers['etag'].endswith(':br"')

    assert as_gzip.headers['content-encoding'] == 'gzip'
    assert as_gzip.content == content
    assert as_gzip.headers['etag'].endswith(':gzip"')

    assert 'content-encoding' not in as_identity.headers
    assert as_identity.content == content
    assert as_identity.headers['etag'].endswith(':identity"')

    for resp in (as_zstd, head_zstd, as_br, as_gzip, as_identity, unchanged_gzip, wildcard):
        assert resp.headers.get_list('vary') == ['Accept-Encoding']
        assert resp.headers['access-control-allow-origin'] == '*'
        assert 'origin' not in resp.headers.get('vary', '').lower()

    assert head_zstd.status_code == 200
    assert head_zstd.content == b''

    assert unchanged_gzip.status_code == wildcard.status_code == 304
    assert unchanged_gzip.content == b''
    assert 'content-encoding' not in unchanged_gzip.headers
    assert unchanged_gzip.headers['cache-control'] == as_gzip.headers['cache-control']
    assert unchanged_gzip.headers['etag'] == as_gzip.headers['etag']

    # Encoding-suffixed ETags prevent cross-matching compressed vs identity representations.
    assert cross_encoding.status_code == 200
    assert cross_encoding.content == content
    assert cross_encoding.headers['etag'] == as_identity.headers['etag']
    assert mismatch.status_code == 200
    assert mismatch.content == content


@pytest.mark.asyncio
async def test_incompressible_image_payload_omits_vary_accept_encoding():
    from datetime import timedelta

    image_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 1024
    payload = await Payload.create_async(image_bytes, 'image/png')
    assert not payload.compressible
    assert not payload.encoded

    @cache_control(timedelta(days=7), timedelta(days=7))
    async def endpoint(request):
        return payload_response(request, payload)

    app = Starlette(routes=[Route('/image', endpoint)])
    app.add_middleware(CacheControlMiddleware)
    app.add_middleware(CompressMiddleware)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        full = await client.get('/image', headers={'Accept-Encoding': 'zstd, br, gzip'})
        unchanged = await client.get(
            '/image',
            headers={'Accept-Encoding': 'zstd, br, gzip', 'If-None-Match': full.headers['etag']},
        )

    assert full.status_code == 200
    assert full.content == image_bytes
    assert 'content-encoding' not in full.headers
    assert 'vary' not in full.headers
    assert unchanged.status_code == 304
    assert 'vary' not in unchanged.headers
