"""The one door the Preflight hub uses to reach Azure: small, read-only REST calls.

Everything Azure-facing in ``azure_context`` and ``verify`` goes through an ``AzureHttp``:
``request(method, url, json=..., audience=..., timeout=...) -> dict``. The default
implementation signs requests with Haris' own credential (``utils.cached_clients.get_azure_credential``:
the user-assigned managed identity in Azure, managed identity then Azure CLI locally) and raises
``AzureHttpError`` with the HTTP status for anything that isn't 2xx. Tests pass a fake.

Also here: the shared scope rules (``PREFLIGHT_SUBSCRIPTIONS``, ``PREFLIGHT_REPO_SCOPES``) and
Azure Resource Graph resolution of resource names, used by both the context provider and the
verification job.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .glob_map import parse_glob_map

logger = logging.getLogger(__name__)

ARM = "https://management.azure.com"
LOG_ANALYTICS = "https://api.loganalytics.io"
RESOURCE_GRAPH_API = "2022-10-01"
MAX_GRAPH_PAGES = 5

_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
# Names Haris will put into a Resource Graph query. Anything else (an unevaluated Bicep or
# Terraform expression, quotes) is reported as unresolved instead of being interpolated.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._()\-]{0,259}$")
_SAFE_TYPE = re.compile(r"^[a-z0-9.]+(/[a-z0-9.]+)+$")
# Resource group names: letters, digits, ``._()-``, up to 90 characters, not ending with a period.
_SAFE_RG = re.compile(r"^[A-Za-z0-9_()\-][A-Za-z0-9._()\-]{0,89}$")
# A subscription or resource group scope, exactly; nothing before, between or after the parts.
_SCOPE_PATH = re.compile(r"/subscriptions/([^/]+)(?:/resourceGroups/([^/]+))?", re.IGNORECASE)
# Characters that never belong in an ARM id segment Haris uses (URL syntax, escapes, whitespace).
_UNSAFE_SEGMENT = re.compile(r"[\\?#%&=\s]")


def _safe_rg(name: str) -> bool:
    return bool(_SAFE_RG.fullmatch(name)) and not name.endswith(".")


def parse_scope_path(text: str) -> tuple[str, str | None] | None:
    """``/subscriptions/<guid>`` or ``/subscriptions/<guid>/resourceGroups/<name>`` -> (sub, rg).

    Anything else (``.`` or ``..`` segments, empty segments, extra segments, a query) is ``None``,
    so the URL Haris calls is always rebuilt from these two parsed parts.
    """
    value = str(text or "").strip()
    if not value.startswith("/"):
        value = "/" + value
    match = _SCOPE_PATH.fullmatch(value)
    if not match:
        return None
    sub, rg = match.group(1), match.group(2)
    if not _GUID.fullmatch(sub) or (rg is not None and not _safe_rg(rg)):
        return None
    return sub.lower(), rg


def scope_path(sub: str, rg: str | None = None) -> str:
    return f"/subscriptions/{sub}" + (f"/resourceGroups/{rg}" if rg else "")


def id_segments(resource_id: str) -> list[str] | None:
    """The segments of an ARM id, or ``None`` when it has empty, ``.``/``..`` or unsafe segments."""
    value = str(resource_id or "").strip()
    if value.startswith("/"):
        value = value[1:]
    parts = value.split("/")
    if any(p in ("", ".", "..") or _UNSAFE_SEGMENT.search(p) for p in parts):
        return None
    return parts


class AzureHttpError(Exception):
    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(f"{status} {message}".strip())
        self.status = status
        self.message = message


class AzureHttp(Protocol):
    def request(self, method: str, url: str, *, json: Any | None = None, audience: str = ARM,
                timeout: float = 10.0) -> dict[str, Any]: ...


class AzureRestClient:
    """Default ``AzureHttp``: bearer tokens from Haris' credential, one short retry on 429/503."""

    def __init__(self, credential: Any | None = None, client: Any | None = None) -> None:
        self._credential = credential
        self._client = client
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _token(self, audience: str) -> str:
        with self._lock:
            cached = self._tokens.get(audience)
            if cached and cached[1] - 120 > time.time():
                return cached[0]
            if self._credential is None:
                from utils.cached_clients import get_azure_credential

                self._credential = get_azure_credential()
            token = self._credential.get_token(f"{audience}/.default")
            self._tokens[audience] = (token.token, float(token.expires_on))
            return token.token

    def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.Client()
        return self._client

    def request(self, method: str, url: str, *, json: Any | None = None, audience: str = ARM,
                timeout: float = 10.0) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._token(audience)}", "Content-Type": "application/json"}
        for attempt in range(2):
            response = self._http().request(method, url, json=json, headers=headers, timeout=timeout)
            if response.status_code in (429, 503) and attempt == 0:
                try:
                    wait = float(response.headers.get("Retry-After", "1"))
                except ValueError:
                    wait = 1.0
                if wait <= 2:
                    time.sleep(wait)
                    continue
            break
        if response.status_code >= 400:
            message = ""
            try:
                message = str((response.json().get("error") or {}).get("code", ""))
            except Exception:  # noqa: BLE001 - the status is what matters
                pass
            raise AzureHttpError(response.status_code, message)
        return response.json() if response.content else {}


_default_http: AzureHttp | None = None


def get_azure_http() -> AzureHttp:
    global _default_http
    if _default_http is None:
        _default_http = AzureRestClient()
    return _default_http


def describe_error(exc: BaseException) -> str:
    """Short, safe text for a note: never a token or a full response body."""
    if isinstance(exc, AzureHttpError):
        if exc.status in (401, 403):
            return f"no access ({exc.status})"
        if exc.status == 404:
            return "not found (404)"
        if exc.status == 429:
            return "throttled (429)"
        return f"Azure returned {exc.status}" + (f" {exc.message}" if exc.message else "")
    if isinstance(exc, TimeoutError) or type(exc).__name__.endswith("Timeout") or "Timeout" in type(exc).__name__:
        return "timed out"
    return type(exc).__name__


# ── Scope ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Scope:
    """Where Haris may look for one repository: whole subscriptions and/or resource groups."""

    subscriptions: frozenset[str] = frozenset()
    resource_groups: frozenset[tuple[str, str]] = frozenset()  # (subscription, resource group), lower case
    note: str = field(default="", compare=False)  # why the scope is empty, when it is

    @property
    def subscription_ids(self) -> list[str]:
        return sorted(self.subscriptions | {s for s, _ in self.resource_groups})

    @property
    def empty(self) -> bool:
        return not self.subscriptions and not self.resource_groups

    def contains(self, resource_id: str) -> bool:
        """Whether an ARM id lies inside the scope.

        The id must be well formed (``/subscriptions/<guid>[/resourceGroups/<name>/...]``, no empty,
        ``.`` or ``..`` segments), so a path that a URL parser would normalise elsewhere is refused.
        """
        parts = id_segments(resource_id)
        if parts is None or len(parts) < 2 or parts[0].lower() != "subscriptions" or not _GUID.fullmatch(parts[1]):
            return False
        in_group = len(parts) >= 3 and parts[2].lower() == "resourcegroups"
        if in_group and (len(parts) < 4 or not _safe_rg(parts[3])):
            return False
        sub = parts[1].lower()
        if sub in self.subscriptions:
            return True
        return in_group and (sub, parts[3].lower()) in self.resource_groups

    def graph_filter(self) -> str:
        """KQL clause for the scope (Resource Graph is also called with only these subscriptions)."""
        clauses = []
        if self.subscriptions:
            clauses.append("subscriptionId in~ (" + ", ".join(f"'{s}'" for s in sorted(self.subscriptions)) + ")")
        for sub, rg in sorted(self.resource_groups):
            if sub not in self.subscriptions:
                clauses.append(f"(subscriptionId =~ '{sub}' and resourceGroup =~ '{rg}')")
        return " or ".join(clauses) or "false"


def allowed_subscriptions() -> frozenset[str]:
    return frozenset(s.strip().lower() for s in os.getenv("PREFLIGHT_SUBSCRIPTIONS", "").split(",")
                     if _GUID.match(s.strip()))


def _parse_scope_entry(entry: str, allowed: frozenset[str]) -> tuple[str, str | None] | None:
    text = str(entry).strip()
    if _GUID.fullmatch(text):
        sub, rg = text.lower(), None
    else:
        parsed = parse_scope_path(text)
        if parsed is None:
            return None
        sub, rg = parsed[0], parsed[1].lower() if parsed[1] else None
    return (sub, rg) if sub in allowed else None


def scope_for_repo(repository: str) -> Scope:
    """``PREFLIGHT_SUBSCRIPTIONS``, narrowed by the first ``PREFLIGHT_REPO_SCOPES`` glob the repo matches.

    Entries outside ``PREFLIGHT_SUBSCRIPTIONS`` are dropped: the repo map can only narrow. Without
    the map every allowed repository shares ``PREFLIGHT_SUBSCRIPTIONS``. With the map, a repository
    that matches no glob gets no Azure scope at all (fail closed).
    """
    allowed = allowed_subscriptions()
    raw = os.getenv("PREFLIGHT_REPO_SCOPES", "").strip()
    if not allowed:
        return Scope(note="PREFLIGHT_SUBSCRIPTIONS is empty")
    if not raw:
        return Scope(subscriptions=allowed)
    mapping = parse_glob_map(raw)
    if mapping is None:
        logger.error("PREFLIGHT_REPO_SCOPES is malformed; no Azure scope is used")
        return Scope(note="PREFLIGHT_REPO_SCOPES is malformed (use JSON or glob=scope,scope;glob=scope)")
    repo = repository.lower()
    for pattern, entries in mapping.items():
        if not fnmatch.fnmatchcase(repo, str(pattern).lower()):
            continue
        subs, rgs = set(), set()
        for entry in entries if isinstance(entries, list) else [entries]:
            parsed = _parse_scope_entry(entry, allowed)
            if parsed is None:
                continue
            if parsed[1] is None:
                subs.add(parsed[0])
            else:
                rgs.add(parsed)
        return Scope(subscriptions=frozenset(subs), resource_groups=frozenset(rgs),
                     note="" if subs or rgs else f"the PREFLIGHT_REPO_SCOPES entry {pattern} has no allowed scope")
    return Scope(note="the repository matches no PREFLIGHT_REPO_SCOPES entry")


# ── Resource Graph ───────────────────────────────────────────────────────

def resource_graph(http: AzureHttp, scope: Scope, query: str, *, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Run a Resource Graph query limited to the scope's subscriptions (and the KQL scope filter)."""
    if scope.empty:
        return []
    url = f"{ARM}/providers/Microsoft.ResourceGraph/resources?api-version={RESOURCE_GRAPH_API}"
    body: dict[str, Any] = {"subscriptions": scope.subscription_ids,
                            "query": f"Resources | where {scope.graph_filter()} | {query}",
                            "options": {"resultFormat": "objectArray", "$top": 1000}}
    rows: list[dict[str, Any]] = []
    for _ in range(MAX_GRAPH_PAGES):
        data = http.request("POST", url, json=body, timeout=timeout)
        rows.extend(r for r in data.get("data") or [] if isinstance(r, dict))
        token = data.get("$skipToken")
        if not token:
            break
        body = {**body, "options": {**body["options"], "$skipToken": token}}
    # Defence in depth: whatever came back, only resources inside the scope are used.
    return [r for r in rows if scope.contains(str(r.get("id", "")))]


@dataclass
class Wanted:
    """One resource from a request: what to look for in Resource Graph."""

    key: str                      # observed key: the resource name when known, else its module
    type: str                     # the request's ARM type, lower case
    graph_type: str               # the ARM type Resource Graph indexes (the parent for child types)
    name: str                     # name to match (the parent's name for child types)
    child: str | None = None      # child name, e.g. the Foundry deployment
    location: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Resolution:
    found: dict[int, dict[str, Any]] = field(default_factory=dict)  # index into wanted -> graph row
    notes: list[str] = field(default_factory=list)


# Child types Resource Graph does not index: resolve the parent and keep the child name.
CHILD_PARENTS = {
    "microsoft.cognitiveservices/accounts/deployments": "microsoft.cognitiveservices/accounts",
}


def wanted_from(resource: dict[str, Any], key: str | None = None) -> Wanted | str:
    """Build a lookup, or return the reason the resource can't be looked up without guessing."""
    rtype = str(resource.get("type", "")).strip().lower()
    name = str(resource.get("name", "")).strip()
    key = key or name or str(resource.get("module", "")).strip()
    if not _SAFE_TYPE.match(rtype):
        return f"{key or '(unnamed)'}: resource type is not a plain ARM type"
    parts = [p for p in name.split("/") if p]
    graph_type, child = rtype, None
    if rtype in CHILD_PARENTS:
        graph_type = CHILD_PARENTS[rtype]
        if len(parts) < 2:
            return f"{key or '(unnamed)'}: the deployment name has no account (expected account/deployment)"
        name, child = parts[0], parts[-1]
    elif len(parts) > 1:  # other child types: use the full ARM name as Resource Graph shows it
        name = "/".join(parts)
    if not name or not all(_SAFE_NAME.fullmatch(p) for p in name.split("/")) or (child and not _SAFE_NAME.fullmatch(child)):
        return f"{key or '(unnamed)'}: name is not resolved in the template, so it can't be looked up"
    return Wanted(key=key, type=rtype, graph_type=graph_type, name=name, child=child,
                  location=str(resource.get("location", "")).strip().lower())


def resolve(http: AzureHttp, scope: Scope, wanted: list[Wanted], *, timeout: float = 10.0) -> Resolution:
    """Find each wanted resource by ARM type and name (case-insensitive) inside the scope.

    One Resource Graph call for the whole list. No match or more than one match is a note:
    Haris never picks one of several resources with the same name.
    """
    result = Resolution()
    if not wanted:
        return result
    types = sorted({w.graph_type for w in wanted})
    names = sorted({w.name.lower() for w in wanted})
    query = ("where type in~ (" + ", ".join(f"'{t}'" for t in types) + ") "
             "| where tolower(name) in (" + ", ".join(f"'{n}'" for n in names) + ") "
             "| project id, name, type, location, subscriptionId, resourceGroup, "
             "customerId = tostring(properties.customerId)")
    rows = resource_graph(http, scope, query, timeout=timeout)
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        by_key.setdefault((str(row.get("type", "")).lower(), str(row.get("name", "")).lower()), []).append(row)
    for index, w in enumerate(wanted):
        matches = by_key.get((w.graph_type, w.name.lower()), [])
        if len(matches) > 1 and w.location:
            matches = [m for m in matches if str(m.get("location", "")).lower().replace(" ", "") == w.location] or matches
        if not matches:
            result.notes.append(f"{w.key}: no deployed resource found")
        elif len(matches) > 1:
            result.notes.append(f"{w.key}: {len(matches)} deployed resources share this name; not guessing which")
        else:
            result.found[index] = matches[0]
    return result


def iter_unique(items: Iterable[Any]) -> list[Any]:
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
