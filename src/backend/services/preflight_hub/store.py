"""Preflight hub store: reviews, scans and verifications reported by repositories.

Mirrors the other Haris stores: Cosmos DB when ``PREFLIGHT_BACKEND`` (else ``MEMORY_BACKEND``)
is ``cosmos`` (container ``COSMOS_PREFLIGHT_CONTAINER``, default ``preflight``, partitioned by
``/repo`` so one repository is one logical partition), otherwise a JSON file next to the other
local data, or memory in tests.

Documents (``docType``):
- ``review``: the latest Preflight review of one pull request (``review|{owner}~{name}|{number}``)
- ``scan``: the latest scan of one repository's default branch (``scan|{owner}~{name}``)
- ``verification``: estimate vs billed cost after a merged change (``verification|{owner}~{name}|{number}``)

Cosmos DB forbids ``/``, ``\\``, ``?`` and ``#`` in ids, so ids are built only by ``doc_id``; the
readable ``repo`` and ``number`` stay as fields of the document.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend

logger = logging.getLogger(__name__)

PARTITION_KEY_PATH = "/repo"
DEFAULT_CONTAINER = "preflight"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_UNSAFE_ID_CHARS = re.compile(r"[^a-z0-9._~-]")


def doc_id(doc_type: str, repo: str, number: int | None = None) -> str:
    """A Cosmos-safe id: ``{doc_type}|{owner}~{name}[|{number}]``, never ``/ \\ ? #``.

    GitHub owner and repository names only use letters, digits, ``.``, ``_`` and ``-``, so ``~``
    for the slash keeps ids unique; anything else is replaced with ``_``.
    """
    parts = [_UNSAFE_ID_CHARS.sub("_", doc_type.lower()),
             _UNSAFE_ID_CHARS.sub("_", repo.strip().lower().replace("/", "~"))]
    if number is not None:
        parts.append(str(int(number)))
    return "|".join(parts)


def _rekey(doc: dict[str, Any]) -> dict[str, Any]:
    """Give a document stored with an old ``type:{repo}#{n}`` id its ``doc_id``."""
    if any(c in str(doc.get("id", "")) for c in "/\\?#") and doc.get("docType") and doc.get("repo"):
        doc = {**doc, "id": doc_id(doc["docType"], doc["repo"], doc.get("number") if doc["docType"] != "scan" else None)}
    return doc


class PreflightStore(Protocol):
    enabled: bool

    def upsert(self, doc: dict[str, Any]) -> None: ...
    def get(self, repo: str, doc_id: str) -> dict[str, Any] | None: ...
    def query(self, doc_type: str, repo: str | None = None, limit: int = 200) -> list[dict[str, Any]]: ...


class InMemoryPreflightStore:
    enabled = True

    def __init__(self) -> None:
        self._docs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def upsert(self, doc: dict[str, Any]) -> None:
        with self._lock:
            self._docs[doc["id"]] = json.loads(json.dumps(doc, default=str))
            self._persist()

    def get(self, repo: str, doc_id: str) -> dict[str, Any] | None:
        doc = self._docs.get(doc_id)
        return dict(doc) if doc and doc.get("repo", "").lower() == repo.lower() else None

    def query(self, doc_type: str, repo: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        rows = [d for d in self._docs.values() if d.get("docType") == doc_type
                and (repo is None or d.get("repo", "").lower() == repo.lower())]
        rows.sort(key=lambda d: d.get("received_at", ""), reverse=True)
        return [dict(d) for d in rows[:limit]]

    def _persist(self) -> None:  # overridden by the JSON store
        return None


class JsonPreflightStore(InMemoryPreflightStore):
    def __init__(self, path: str | Path | None = None) -> None:
        super().__init__()
        self.path = Path(path or os.getenv("PREFLIGHT_STORE_PATH", "data/preflight.json"))
        if self.path.exists():
            try:
                self._docs = {d["id"]: d for d in map(_rekey, json.loads(self.path.read_text(encoding="utf-8")))}
            except (OSError, ValueError, KeyError):
                logger.warning("Preflight store at %s is unreadable; starting empty", self.path)

    def _persist(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self._docs.values())), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            logger.warning("Preflight store could not be written: %s", exc)


class CosmosPreflightStore:
    enabled = True

    def __init__(self, endpoint: str | None = None, database: str | None = None, container: str | None = None,
                 credential: Any | None = None) -> None:
        self._endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not self._endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos Preflight store")
        database_id = (database or os.environ.get("COSMOS_DATABASE") or "haris").strip()
        container_id = (container or os.environ.get("COSMOS_PREFLIGHT_CONTAINER") or DEFAULT_CONTAINER).strip()
        from utils.cached_clients import get_cosmos_container

        self._container = get_cosmos_container(self._endpoint, database_id, container_id, PARTITION_KEY_PATH,
                                               credential=credential)

    def upsert(self, doc: dict[str, Any]) -> None:
        self._container.upsert_item(json.loads(json.dumps(doc, default=str)))

    def get(self, repo: str, doc_id: str) -> dict[str, Any] | None:
        try:
            return self._container.read_item(item=doc_id, partition_key=repo.lower())
        except Exception:  # noqa: BLE001 - not found is the common case
            return None

    def query(self, doc_type: str, repo: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        params = [{"name": "@t", "value": doc_type}, {"name": "@n", "value": int(limit)}]
        where = "c.docType = @t"
        kwargs: dict[str, Any] = {"enable_cross_partition_query": repo is None}
        if repo is not None:
            where += " AND c.repo = @r"
            params.append({"name": "@r", "value": repo.lower()})
            kwargs["partition_key"] = repo.lower()
        sql = f"SELECT TOP @n * FROM c WHERE {where} ORDER BY c.received_at DESC"
        return list(self._container.query_items(query=sql, parameters=params, **kwargs))


_store: Any = None
_lock = threading.Lock()


def _backend() -> str:
    return select_backend("PREFLIGHT_BACKEND", default="file")


def get_preflight_store() -> Any:
    global _store
    select_backend("PREFLIGHT_BACKEND")
    require_cosmos_store(_store, "PREFLIGHT_BACKEND")
    if _store is not None:
        return require_cosmos_store(_store, "PREFLIGHT_BACKEND")
    with _lock:
        if _store is not None:
            return require_cosmos_store(_store, "PREFLIGHT_BACKEND")
        if _backend() in {"cosmos", "cosmosdb", "azure-cosmos"}:
            try:
                _store = CosmosPreflightStore()
                return require_cosmos_store(_store, "PREFLIGHT_BACKEND")
            except Exception as exc:  # noqa: BLE001
                initialization_failed("PREFLIGHT_BACKEND")
                logger.error("PREFLIGHT_BACKEND=cosmos requested but init failed (%s); using the file store", exc)
        _store = JsonPreflightStore()
        return require_cosmos_store(_store, "PREFLIGHT_BACKEND")


def set_preflight_store(store: Any) -> None:
    """Tests and app wiring."""
    global _store
    _store = store
