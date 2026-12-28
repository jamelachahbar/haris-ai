"""Azure Retail Prices API client with fail-closed meter selection."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import urlopen

PRICES_URL = "https://prices.azure.com/api/retail/prices"
API_VERSION = "2023-01-01-preview"
HOURS_PER_MONTH = Decimal(730)
SECONDS_PER_MONTH = HOURS_PER_MONTH * 3600
DAYS_PER_MONTH = HOURS_PER_MONTH / 24
MAX_PAGES = 30


class PriceLookupError(RuntimeError):
    pass


def _fetch_json(url: str) -> dict:
    with urlopen(url, timeout=30) as response:
        return json.load(response)


def _col(row: dict, *names: str) -> str | None:
    lowered = {str(k).strip().lower().replace(" ", ""): v for k, v in row.items()}
    for n in names:
        v = lowered.get(n.lower())
        if v not in (None, ""):
            return str(v).strip()
    return None


def _base_unit(base: str) -> str:
    text = base.replace("/", " ").strip().lower()
    return text[:-1] if text.endswith("s") and not text.endswith("ss") else text


def _sheet_number(text: str) -> Decimal | None:
    """1234.56, 1,234.56, 1.234,56 and 0,05 are clear; 1,234 or 1.234 alone are ambiguous and refused."""
    t = text.strip().replace(" ", "").replace("\u00a0", "")
    if "," in t and "." in t:
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif "," in t:
        head, _, tail = t.rpartition(",")
        if t.count(",") > 1 or (len(tail) == 3 and head not in ("0", "")):
            return None
        t = t.replace(",", ".")
    elif t.count(".") > 1:
        return None
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


def load_price_sheet(text: str, name: str = "") -> dict[str, dict]:
    """Negotiated prices from a Cost Management price sheet (EA or MCA), as CSV or JSON.

    Returns {meterId: {"price": Decimal per unit, "unit": unit text, "currency": code}}. Column
    names vary between agreements, so the common spellings are accepted.
    """
    import csv
    import io

    text = text.lstrip("\ufeff")
    rows: list[dict]
    if text.lstrip().startswith(("[", "{")):
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("value") or data.get("pricesheets") or data.get("items") or \
                (data.get("properties") or {}).get("pricesheets") or []
        rows = [r.get("properties", r) if isinstance(r, dict) else {} for r in data]
    else:
        rows = list(csv.DictReader(io.StringIO(text)))
    sheet: dict[str, dict] = {}
    skipped = 0
    for row in rows:
        meter = _col(row, "meterId", "meterid", "MeterId")
        price = _col(row, "effectiveUnitPrice", "unitPrice", "price", "UnitPrice", "EffectiveUnitPrice")
        if not meter or price is None:
            continue
        value = _sheet_number(price)
        if value is None:
            skipped += 1
            continue
        sheet[meter.lower()] = {"price": value, "unit": _col(row, "unitOfMeasure", "unit", "UnitOfMeasure") or "",
                                "currency": (_col(row, "currencyCode", "currency", "billingCurrency") or "").upper()}
    if not sheet:
        raise ValueError(f"no meterId/unitPrice rows found in price sheet {name}".strip())
    return sheet


class PriceBook:
    """Fetches and caches retail price items. ``fetch`` is injectable for offline tests.

    With a negotiated price sheet, matching meters (by meterId) are priced at your price;
    the retail price stays on the item as ``listPrice`` so reports can show both.
    """

    def __init__(self, currency: str = "EUR", fetch: Callable[[str], dict] | None = None,
                 offline: bool = False, cache_file: Path | None = None, sheet: dict[str, dict] | None = None,
                 sheet_name: str = ""):
        self.currency = currency.upper()
        self.sheet = sheet or {}
        self.sheet_name = sheet_name
        self.sheet_hits: set[str] = set()
        self.fetch = fetch or _fetch_json
        self.offline = offline
        self.cache_file = cache_file
        self._cache: dict[str, list[dict]] = {}
        self.requests = 0
        self.sleep = time.sleep
        if cache_file and cache_file.exists():
            try:
                self._cache = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._cache = {}

    def save(self) -> None:
        if self.cache_file:
            self.cache_file.write_text(json.dumps(self._cache), encoding="utf-8")

    def _fetch_with_retry(self, url: str, attempts: int = 5) -> dict:
        """Retry throttling (HTTP 429) and transient 5xx with backoff, honouring Retry-After."""
        delay = 2.0
        for attempt in range(attempts):
            try:
                return self.fetch(url)
            except HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                    raise PriceLookupError(f"Retail Prices API unavailable: {exc}") from exc
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                wait = float(retry_after) if retry_after and retry_after.isdigit() else delay
                self.sleep(min(wait, 30.0))
                delay *= 2
            except Exception as exc:  # network errors become an unknown price, never a zero
                raise PriceLookupError(f"Retail Prices API unavailable: {exc}") from exc
        raise PriceLookupError("Retail Prices API unavailable")

    def _negotiate(self, items: list[dict]) -> list[dict]:
        if not self.sheet:
            return items
        out = []
        for item in items:
            entry = self.sheet.get(str(item.get("meterId", "")).lower())
            if entry is None or item.get("reservationTerm") or (entry["currency"] and entry["currency"] != self.currency):
                out.append(item)
                continue
            retail_amount, retail_base = parse_unit(item.get("unitOfMeasure", ""))
            sheet_amount, sheet_base = parse_unit(entry["unit"]) if entry["unit"] else (retail_amount, retail_base)
            if _base_unit(sheet_base) != _base_unit(retail_base):
                out.append(item)  # different unit of measure: keep retail rather than guess a conversion
                continue
            price = entry["price"] / sheet_amount * retail_amount
            self.sheet_hits.add(str(item.get("meterId")))
            out.append({**item, "listPrice": item.get("retailPrice"), "retailPrice": str(price), "negotiated": True})
        return out

    def fx(self, source: str, target: str) -> Decimal | None:
        """Exchange rate implied by Azure retail prices: the same meter priced in both currencies."""
        source, target = source.upper(), target.upper()
        if source == target:
            return Decimal(1)
        probe = {"serviceName": "Virtual Machines", "armRegionName": "eastus2", "armSkuName": "Standard_D2s_v5",
                 "priceType": "Consumption"}
        try:
            a = PriceBook(source, self.fetch, self.offline).items(probe)
            b = PriceBook(target, self.fetch, self.offline).items(probe)
        except PriceLookupError:
            return None
        prices = {(i.get("meterId"), i.get("unitOfMeasure")): Decimal(str(i["retailPrice"])) for i in a
                  if Decimal(str(i.get("retailPrice", 0))) > 0}
        for i in b:
            key = (i.get("meterId"), i.get("unitOfMeasure"))
            if key in prices and Decimal(str(i.get("retailPrice", 0))) > 0:
                return Decimal(str(i["retailPrice"])) / prices[key]
        return None

    def items(self, filters: dict[str, str]) -> list[dict]:
        return self._negotiate(self._retail(filters))

    def _retail(self, filters: dict[str, str]) -> list[dict]:
        expression = " and ".join(
            f"{key} eq '{str(value).replace(chr(39), chr(39) * 2)}'" for key, value in sorted(filters.items()))
        key = f"{self.currency}|{expression}"
        if key in self._cache:
            return self._cache[key]
        if self.offline:
            raise PriceLookupError("offline mode: price lookup skipped")
        url = f"{PRICES_URL}?{urlencode({'api-version': API_VERSION, 'currencyCode': self.currency, '$filter': expression})}"
        items: list[dict] = []
        seen: set[str] = set()
        while url:
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.hostname != "prices.azure.com":
                raise PriceLookupError("Unexpected Retail Prices pagination URL")
            if url in seen or len(seen) >= MAX_PAGES:
                raise PriceLookupError("Retail Prices pagination loop or page limit reached")
            seen.add(url)
            page = self._fetch_with_retry(url)
            self.requests += 1
            items.extend(page.get("Items") or [])
            url = page.get("NextPageLink")
        self._cache[key] = items
        return items


def parse_unit(unit: str) -> tuple[Decimal, str]:
    """'100 Hours' -> (100, 'hours'); '1/Day' -> (1, 'day'); '10K' -> (10000, '')."""
    text = (unit or "").strip().lower()
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([km](?![a-z]))?\s*/?\s*(.*)$", text)
    if not match:
        return Decimal(1), text
    number = Decimal(match.group(1))
    scale = {"k": Decimal(1000), "m": Decimal(1_000_000)}.get(match.group(2) or "", Decimal(1))
    return number * scale, match.group(3).strip()


def per_unit(item: dict) -> Decimal:
    """Retail price for one base unit of the item's unit of measure."""
    amount, _ = parse_unit(item.get("unitOfMeasure", ""))
    return Decimal(str(item["retailPrice"])) / amount


def time_base_seconds(base: str) -> Decimal | None:
    base = base.lower()
    for word, seconds in (("second", 1), ("minute", 60), ("hour", 3600), ("day", 86400), ("month", None)):
        if word in base:
            return Decimal(seconds) if seconds else SECONDS_PER_MONTH
    return None


def select(items: Iterable[dict], region: str, predicate: Callable[[dict], bool],
           allow_secondary_region: bool = True) -> dict | None:
    """Return the single matching consumption meter, or None when absent or ambiguous.

    Primary-region meters win when both exist; many services (Container Registry,
    Key Vault, Cosmos DB) only publish non-primary meters for a region.
    """
    candidates = []
    for item in items:
        if item.get("type") not in (None, "Consumption"):
            continue
        if item.get("reservationTerm"):
            continue
        if float(item.get("tierMinimumUnits") or 0) != 0:
            continue
        if region and str(item.get("armRegionName", "")).lower() not in (region.lower(), ""):
            continue
        if not allow_secondary_region and item.get("isPrimaryMeterRegion") is False:
            continue
        try:
            Decimal(str(item["retailPrice"]))
        except (KeyError, InvalidOperation):
            continue
        if predicate(item):
            candidates.append(item)
    primary = [i for i in candidates if i.get("isPrimaryMeterRegion") is not False]
    if primary:
        candidates = primary
    by_meter: dict[tuple, dict] = {}
    for item in candidates:
        key = (item.get("meterId"), item.get("skuId"), item.get("productId"))
        if key not in by_meter or str(item.get("effectiveStartDate", "")) > str(by_meter[key].get("effectiveStartDate", "")):
            by_meter[key] = item
    if len(by_meter) == 1:
        return next(iter(by_meter.values()))
    # Identical prices under different meter ids are not ambiguous for the estimate.
    if by_meter and len({(Decimal(str(i["retailPrice"])), i.get("unitOfMeasure")) for i in by_meter.values()}) == 1:
        return sorted(by_meter.values(), key=lambda i: str(i.get("meterId")))[0]
    return None


def words(item: dict) -> str:
    return " ".join(str(item.get(k, "")) for k in ("productName", "skuName", "meterName")).lower()


def has_all(text: str, *needles: str) -> bool:
    return all(n.lower() in text for n in needles)


def has_any(text: str, *needles: str) -> bool:
    return any(n.lower() in text for n in needles)


def money(value: Any) -> Decimal:
    return Decimal(str(value))
