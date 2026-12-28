"""Offline price fetcher for tests and `--prices-fixture` dry runs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def fixture_fetch(path: Path, region: str = "eastus2"):
    items = json.loads(Path(path).read_text(encoding="utf-8"))["items"]

    def fetch(url: str) -> dict:
        query = parse_qs(urlparse(url).query)
        filters = dict(re.findall(r"(\w+) eq '((?:[^']|'')*)'", query.get("$filter", [""])[0]))
        currency = query.get("currencyCode", ["USD"])[0]
        out = []
        for item in items:
            row = {"type": "Consumption", "armRegionName": region, "currencyCode": currency,
                   "tierMinimumUnits": 0, "isPrimaryMeterRegion": True, "priceType": "Consumption",
                   "skuId": item.get("meterId"), "productId": item.get("productName"), **item}
            if all(str(row.get(k, "")).lower() == v.replace("''", "'").lower() for k, v in filters.items()):
                out.append(row)
        return {"Items": out, "NextPageLink": None}

    return fetch
