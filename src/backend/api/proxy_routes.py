"""Bounded raster image proxy with pinned public destinations."""

import asyncio
import ipaddress
import socket
import zlib
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

router = APIRouter(tags=["proxy"])
ALLOWED_DOMAINS = [
    "learn.microsoft.com",
    "docs.microsoft.com",
    "azure.microsoft.com",
    "microsoft.com",
]
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 3
RASTER_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}


def validated_url(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (
            parsed.scheme != "https"
            or not host
            or "%" in host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or any(c in url for c in "\\\r\n\t")
        ):
            raise ValueError()
        if host not in ALLOWED_DOMAINS:
            raise ValueError()
        path = parsed.path
        if host == "learn.microsoft.com":
            path = path.replace("/images/", "/media/")
        return urlunsplit(("https", host, path, parsed.query, "")), host
    except ValueError:
        raise HTTPException(status_code=403, detail="Image destination is not allowed")


async def public_destination(host: str) -> str:
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except OSError:
        raise HTTPException(status_code=502, detail="Image destination cannot be resolved")
    ips = [ipaddress.ip_address(item[4][0]) for item in addresses]
    if not ips or any(
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
            or getattr(ip, "is_site_local", False)
        or getattr(ip, "ipv4_mapped", None) is not None
        for ip in ips
    ):
        raise HTTPException(status_code=403, detail="Image destination is not public")
    return str(ips[0])


async def bounded_raster(response: httpx.Response) -> tuple[bytes, str]:
    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime not in RASTER_TYPES:
        raise HTTPException(status_code=415, detail="Only raster images are supported")
    encoding = response.headers.get("content-encoding", "identity").lower()
    decoder = None
    if encoding in ("gzip", "deflate"):
        decoder = zlib.decompressobj(31 if encoding == "gzip" else 15)
    elif encoding not in ("", "identity"):
        raise HTTPException(status_code=415, detail="Unsupported image encoding")
    body = bytearray()
    wire_bytes = 0
    try:
        async for chunk in response.aiter_raw(chunk_size=65536):
            wire_bytes += len(chunk)
            if wire_bytes > MAX_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="Image is too large")
            if decoder:
                chunk = decoder.decompress(chunk, MAX_IMAGE_BYTES - len(body) + 1)
                if decoder.unconsumed_tail:
                    raise HTTPException(status_code=413, detail="Image is too large")
            body.extend(chunk)
            if len(body) > MAX_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="Image is too large")
        if decoder and (not decoder.eof or decoder.unused_data):
            raise HTTPException(status_code=502, detail="Invalid compressed image")
    except zlib.error:
        raise HTTPException(status_code=502, detail="Invalid compressed image")
    signatures = {
        "image/png": body.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": body.startswith(b"\xff\xd8\xff"),
        "image/gif": body.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": body[:4] == b"RIFF" and body[8:12] == b"WEBP",
        "image/bmp": body.startswith(b"BM"),
    }
    if not signatures[mime]:
        raise HTTPException(status_code=415, detail="Invalid raster image")
    return bytes(body), mime


@router.get("/api/proxy/image")
async def proxy_image(url: str = Query(..., description="URL of the image to proxy")):
    for hop in range(MAX_REDIRECTS + 1):
        url, host = validated_url(url)
        ip = await public_destination(host)
        # A fresh transport prevents cross-host reuse of an IP-keyed TLS connection.
        # Host/SNI retain the original identity; TCP connects ONLY to the approved IP.
        pinned_url = httpx.URL(url).copy_with(host=ip)
        try:
            async with httpx.AsyncClient(
                timeout=30.0, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream(
                    "GET",
                    pinned_url,
                    headers={
                        "Host": host,
                        "Accept-Encoding": "identity",
                    },
                    extensions={"sni_hostname": host},
                ) as upstream:
                    if upstream.status_code in (301, 302, 303, 307, 308):
                        location = upstream.headers.get("location")
                        if not location or hop == MAX_REDIRECTS:
                            raise HTTPException(
                                status_code=502, detail="Invalid or excessive image redirects"
                            )
                        url = urljoin(url, location)
                        continue
                    if upstream.status_code != 200:
                        raise HTTPException(status_code=502, detail="Image upstream request failed")
                    body, mime = await bounded_raster(upstream)
                    return Response(
                        body,
                        media_type=mime,
                        headers={
                            "X-Content-Type-Options": "nosniff",
                            "Cache-Control": "public, max-age=3600",
                            "Access-Control-Allow-Origin": "*",
                        },
                    )
        except httpx.RequestError:
            raise HTTPException(status_code=502, detail="Image upstream unavailable")
