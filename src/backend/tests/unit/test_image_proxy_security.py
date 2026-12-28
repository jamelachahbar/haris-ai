import gzip
import socket

import httpx
import pytest
from fastapi import HTTPException

from api import proxy_routes as proxy


@pytest.mark.parametrize(
    "url",
    [
        "http://learn.microsoft.com/x",
        "https://evil.test/learn.microsoft.com",
        "https://learn.microsoft.com.evil.test/x",
        "https://user@learn.microsoft.com/x",
        "https://learn.microsoft.com:444/x",
        "https://anything.azurecontainerapps.io/x",
        "https://learn.microsoft.com@evil.test/x",
    ],
)
def test_disallowed_urls(url):
    with pytest.raises(HTTPException) as exc:
        proxy.validated_url(url)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["untrusted.example", "UNTRUSTED.EXAMPLE.", "sub.untrusted.example", "%75ntrusted.example"])
async def test_external_chart_host_is_blocked_before_dns(monkeypatch, host):
    monkeypatch.setenv("ANTVIS_CHART_SERVER_URL", f"https://{host}/mcp")

    async def unexpected_dns(*args, **kwargs):
        pytest.fail("Blocked chart host must not be resolved")

    monkeypatch.setattr(proxy, "public_destination", unexpected_dns)
    with pytest.raises(HTTPException) as exc:
        await proxy.proxy_image(f"https://{host}/chart.png")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "fc00::1", "::ffff:8.8.8.8"]
)
async def test_dns_private_refusal(monkeypatch, ip):
    import asyncio

    async def resolve(*a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(HTTPException) as exc:
        await proxy.public_destination("learn.microsoft.com")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_pinning_redirect_and_nosniff(monkeypatch):
    calls = []

    import asyncio

    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)

    def transport(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": "/images/test.png"})
        return httpx.Response(
            200,
            headers={"content-type": "image/png"},
            stream=httpx.ByteStream(b"\x89PNG\r\n\x1a\nabc"),
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        proxy.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(transport), **kwargs),
    )
    result = await proxy.proxy_image("https://learn.microsoft.com/first")
    assert result.headers["x-content-type-options"] == "nosniff"
    assert all(
        r.url.host == "8.8.8.8"
        and r.headers["host"] == "learn.microsoft.com"
        and r.extensions["sni_hostname"] == "learn.microsoft.com"
        for r in calls
    )
    assert calls[1].url.path == "/media/test.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("compressed", [False, True])
async def test_stream_limit(monkeypatch, compressed):
    monkeypatch.setattr(proxy, "MAX_IMAGE_BYTES", 64)
    data = b"\x89PNG\r\n\x1a\n" + b"x" * 1000
    headers = {"content-type": "image/png"}
    if compressed:
        data = gzip.compress(data)
        headers["content-encoding"] = "gzip"

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield data

    response = httpx.Response(200, headers=headers, stream=Stream())
    with pytest.raises(HTTPException) as exc:
        await proxy.bounded_raster(response)
    assert exc.value.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("mime", ["image/svg+xml", "text/html"])
async def test_non_raster_refused(mime):
    with pytest.raises(HTTPException) as exc:
        await proxy.bounded_raster(httpx.Response(200, headers={"content-type": mime}))
    assert exc.value.status_code == 415


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    ["https://evil.example/x", "https://learn.microsoft.com:444/x", "http://learn.microsoft.com/x"],
)
async def test_redirect_destination_is_validated(monkeypatch, location):
    async def resolve(host):
        return "8.8.8.8"

    monkeypatch.setattr(proxy, "public_destination", resolve)
    original = httpx.AsyncClient
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": location})

    monkeypatch.setattr(
        proxy.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(transport), **kw),
    )
    with pytest.raises(HTTPException) as exc:
        await proxy.proxy_image("https://learn.microsoft.com/x")
    assert exc.value.status_code == 403 and len(calls) == 1


@pytest.mark.asyncio
async def test_redirect_hop_limit(monkeypatch):
    async def resolve(host):
        return "8.8.8.8"

    monkeypatch.setattr(proxy, "public_destination", resolve)
    original = httpx.AsyncClient
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "/again"})

    monkeypatch.setattr(
        proxy.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(transport), **kw),
    )
    with pytest.raises(HTTPException) as exc:
        await proxy.proxy_image("https://learn.microsoft.com/x")
    assert exc.value.status_code == 502 and len(calls) == proxy.MAX_REDIRECTS + 1
