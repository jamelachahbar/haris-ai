"""Foundry model token prices from the public Azure Retail Prices API.

The catalog is parsed and cached server-side so model-mix analysis can compare
against every listed model without sending the catalog to the agent.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

_PRICES_URL = "https://prices.azure.com/api/retail/prices"
_TTL_SECONDS = 24 * 3600
_MAX_PAGES = 60

_CACHED = {"cd", "cchd", "cached", "cache"}
_INPUT = {"inp", "input", "in", "inpt"}
_OUTPUT = {"opt", "outp", "output", "out"}
_DEPLOYMENT = {
    "gl": "global", "glbl": "global", "glb": "global", "global": "global",
    "dz": "datazone", "dzone": "datazone", "dzn": "datazone", "datazone": "datazone",
    "regnl": "regional", "regional": "regional",
}
# Variants priced differently from standard text inference, or not inference at all.
_SKIP = {"ft", "finetuned", "rft", "train", "training", "sft", "prefill", "sample", "grader", "aud", "audio",
         "img", "image", "rt", "realtime", "embed", "embedding", "rerank", "batch", "wr", "write", "12hr", "12h",
         "pp", "flex", "fl", "dev", "hosting", "longco", "loco", "l", "mm", "tts", "transcribe", "whisper", "research"}
_NOISE = {"tokens", "token", "1m", "1k", "std", "standard", "shortco", "shco", "us", "eu", "data", "zone", "model", "models"}
_SKIP_PRODUCTS = ("media", "embedding", "ft models", "pp ft", "decision")

_lock = threading.Lock()
_cache: dict[str, Any] = {}


def parse_meter(meter_name: str) -> tuple[str, str, str] | None:
    """Return (model, deployment, kind) for a standard text-token meter, else None."""
    text = meter_name.lower().replace("-", " ").replace("_", " ")
    words = text.split()
    if "data" in words and "zone" in words:
        words.append("datazone")
    if any(word in _SKIP or word.startswith(("cdwr", "aud", "img")) for word in words):
        return None
    if any(word in _CACHED for word in words):
        kind = "cached_input"
    elif any(word in _INPUT for word in words):
        kind = "input"
    elif any(word in _OUTPUT for word in words):
        kind = "output"
    else:
        return None
    deployment = next((_DEPLOYMENT[word] for word in words if word in _DEPLOYMENT), "standard")
    model = [word for word in words if word not in _CACHED | _INPUT | _OUTPUT | _NOISE and word not in _DEPLOYMENT]
    return (" ".join(model), deployment, kind) if model else None


def _provider(product: str) -> str:
    name = re.sub(r"^azure\s+", "", product.strip(), flags=re.I)
    return re.sub(r"\s+models?$", "", name, flags=re.I).strip() or product


def build_catalog(items: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, float]]:
    """(provider, model, deployment) -> per-1K-token list price by token kind."""
    catalog: dict[tuple[str, str, str], dict[str, float]] = {}
    for item in items:
        product = str(item.get("productName") or "")
        if any(skip in product.lower() for skip in _SKIP_PRODUCTS):
            continue
        parsed = parse_meter(str(item.get("meterName") or ""))
        unit = str(item.get("unitOfMeasure") or "").upper()
        try:
            price = float(item.get("retailPrice"))
        except (TypeError, ValueError):
            continue
        if not parsed or unit not in ("1K", "1M") or price <= 0:
            continue
        model, deployment, kind = parsed
        per_1k = price / 1000 if unit == "1M" else price
        prices = catalog.setdefault((_provider(product), model, deployment), {})
        prices[kind] = max(prices.get(kind, 0.0), per_1k)  # conservative when variants collide
    return {key: prices for key, prices in catalog.items() if "input" in prices and "output" in prices}


def price_region() -> str:
    return (os.getenv("HARIS_AI_PRICE_REGION") or os.getenv("AZURE_LOCATION") or "eastus2").strip().lower()


def get_catalog() -> tuple[dict[tuple[str, str, str], dict[str, float]], dict[str, str], str | None]:
    """Cached catalog, its metadata, and an error when it could not be loaded."""
    region = price_region()
    with _lock:
        entry = _cache.get(region)
        if entry and time.monotonic() - entry["loaded"] < _TTL_SECONDS:
            return entry["catalog"], entry["meta"], None
        try:
            import httpx

            items, url = [], _PRICES_URL
            params: dict[str, str] | None = {"$filter": (
                f"serviceName eq 'Foundry Models' and armRegionName eq '{region}' and priceType eq 'Consumption'")}
            for _ in range(_MAX_PAGES):
                response = httpx.get(url, params=params, timeout=20)
                response.raise_for_status()
                data = response.json()
                items.extend(data.get("Items", []))
                url, params = data.get("NextPageLink"), None
                if not url:
                    break
        except Exception as exc:  # noqa: BLE001 - callers fall back to observed models
            logger.warning("Foundry price catalog load failed: %s", type(exc).__name__)
            return {}, {}, f"Retail price catalog unavailable ({type(exc).__name__})."
        catalog = build_catalog(items)
        meta = {"source": "Azure Retail Prices API (list prices)", "region": region,
                "as_of": datetime.now(UTC).isoformat(timespec="seconds"),
                "models": str(len(catalog))}
        _cache[region] = {"loaded": time.monotonic(), "catalog": catalog, "meta": meta}
        return catalog, meta, None


def deployment_of(meter_name: str) -> str:
    """Deployment type named in any meter, including variants parse_meter skips."""
    words = meter_name.lower().replace("-", " ").replace("_", " ").split()
    if "data" in words and "zone" in words:
        return "datazone"
    return next((_DEPLOYMENT[word] for word in words if word in _DEPLOYMENT), "standard")


def model_key(model: str) -> str:
    """Comparable model name: catalog and billing differ on a leading "gpt"."""
    words = model.lower().replace("-", " ").replace("_", " ").split()
    return " ".join(words[1:] if words[:1] == ["gpt"] else words)


_SPECIALIZED = {"cyber", "code", "coder", "codex", "codestral", "guard", "safety", "ocr"}


def specialties(model: str) -> set[str]:
    """Purpose-built model families that are only like-for-like with the same specialty."""
    return set(model.lower().replace("-", " ").split()) & _SPECIALIZED

