"""Chart proxy routes - proxies chart images from internal AntVis MCP server."""

import os
import re

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

router = APIRouter(prefix="/api/charts", tags=["charts"])

# UUID pattern for chart IDs
_UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png$",
    re.IGNORECASE,
)


def _get_antvis_base_url() -> str:
    """Derive AntVis base URL from ANTVIS_CHART_SERVER_URL (strip /mcp or /sse suffix)."""
    url = os.getenv("ANTVIS_CHART_SERVER_URL", "http://localhost:1122/mcp")
    # Remove transport endpoint suffix to get base URL
    for suffix in ("/mcp", "/sse"):
        if url.endswith(suffix):
            return url[: -len(suffix)]
    return url


@router.get("/{chart_id}")
async def proxy_chart_image(chart_id: str) -> Response:
    """Proxy a chart image from the internal AntVis MCP server."""
    if not _UUID_PATTERN.match(chart_id):
        raise HTTPException(status_code=400, detail="Invalid chart ID format")

    base_url = _get_antvis_base_url()
    upstream_url = f"{base_url}/charts/{chart_id}"

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.get(upstream_url)
        except httpx.RequestError:
            raise HTTPException(status_code=502, detail="Chart server unreachable")

    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail="Chart not found")

    content_type = resp.headers.get("content-type", "image/png")
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=3600"},
    )
