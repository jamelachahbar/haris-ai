"""Insight inbox persistence with Cosmos DB and local JSON backends."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend

logger = logging.getLogger(__name__)
SYSTEM_OWNER_ID = "system"


def digest_order(item: dict[str, Any]) -> tuple[str, int, str, str]:
    details = item.get("details") or {}
    version = details.get("report_version", 1)
    return (
        str(details.get("report_period") or item.get("id", "").removeprefix("weekly-digest-")[:8]),
        version if isinstance(version, int) and not isinstance(version, bool) else 1,
        str(item.get("created_at") or ""),
        str(item.get("id") or ""),
    )


class JsonInsightStore:
    """Local persistent inbox for development and installations without Cosmos."""

    def __init__(self, path: str | Path | None = None) -> None:
        default_path = Path.home() / ".haris" / "insights.json"
        self.path = Path(path or os.getenv("HARIS_INSIGHTS_FILE") or default_path).expanduser()
        self._lock = threading.RLock()

    def create(self, insight: dict[str, Any]) -> bool:
        with self._lock:
            items = self._read()
            if any(
                item.get("id") == insight["id"]
                and item.get("ownerId", SYSTEM_OWNER_ID)
                == insight.get("ownerId", SYSTEM_OWNER_ID)
                for item in items
            ):
                return False
            items.append(dict(insight))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
            temporary.write_text(json.dumps(items, indent=2, ensure_ascii=True), encoding="utf-8")
            temporary.replace(self.path)
            return True

    def list(
        self,
        limit: int = 100,
        owner_id: str = SYSTEM_OWNER_ID,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                item for item in self._read()
                if item.get("ownerId", SYSTEM_OWNER_ID) == owner_id
            ]
        return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)[:limit]

    def get(self, insight_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._lock:
            return next(
                (item for item in self._read()
                 if item.get("id") == insight_id
                 and item.get("ownerId", SYSTEM_OWNER_ID) == owner_id
                 and item.get("type") == "insight"),
                None,
            )

    def latest_weekly_digest(self, owner_id: str) -> dict[str, Any] | None:
        with self._lock:
            items = (
                item for item in self._read()
                if item.get("ownerId", SYSTEM_OWNER_ID) == owner_id
                and item.get("type") == "insight"
                and item.get("job_name") == "weekly-digest"
            )
            return max(items, key=digest_order, default=None)

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError(f"Insight file must contain a JSON array of objects: {self.path}")
        return data


class CosmosInsightStore:
    """Cosmos inbox partitioned by ownerId; proactive system jobs use one partition."""

    def __init__(self, container=None) -> None:
        if container is None:
            endpoint = os.getenv("COSMOS_ENDPOINT", "").strip()
            if not endpoint:
                raise ValueError("COSMOS_ENDPOINT is required for the Cosmos insights backend")
            from utils.cached_clients import get_cosmos_container

            container = get_cosmos_container(
                endpoint,
                os.getenv("COSMOS_DATABASE", "haris").strip() or "haris",
                os.getenv("COSMOS_INSIGHTS_CONTAINER", "insights").strip() or "insights",
                "/ownerId",
            )
        self._container = container

    def create(self, insight: dict[str, Any]) -> bool:
        try:
            self._container.create_item(body=insight)
            return True
        except Exception as exc:
            if getattr(exc, "status_code", None) == 409:
                return False
            raise

    def get(self, insight_id: str, owner_id: str) -> dict[str, Any] | None:
        try:
            item = self._container.read_item(item=insight_id, partition_key=owner_id)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        return item if item.get("type") == "insight" else None

    def latest_weekly_digest(self, owner_id: str) -> dict[str, Any] | None:
        rows = self._container.query_items(
            query=(
                "SELECT * FROM c WHERE c.ownerId = @ownerId "
                "AND c.type = 'insight' AND c.job_name = 'weekly-digest'"
            ),
            parameters=[{"name": "@ownerId", "value": owner_id}],
            partition_key=owner_id,
        )
        return max(rows, key=digest_order, default=None)

    def list(
        self,
        limit: int = 100,
        owner_id: str = SYSTEM_OWNER_ID,
    ) -> list[dict[str, Any]]:
        rows = self._container.query_items(
            query=(
                f"SELECT TOP {max(1, min(int(limit), 100))} * FROM c "
                "WHERE c.ownerId = @ownerId AND c.type = 'insight' "
                "ORDER BY c.created_at DESC"
            ),
            parameters=[{"name": "@ownerId", "value": owner_id}],
            partition_key=owner_id,
        )
        return list(rows)


@lru_cache(maxsize=1)
def _cached_get_insight_store(backend):
    if backend in {"cosmos", "cosmosdb", "azure-cosmos"}:
        try:
            return CosmosInsightStore()
        except Exception:
            initialization_failed("HARIS_INSIGHTS_BACKEND")
            raise
    return JsonInsightStore()


def get_insight_store():
    backend = select_backend("HARIS_INSIGHTS_BACKEND", default="file")
    explicit = os.getenv("HARIS_INSIGHTS_BACKEND", "").strip().lower()
    if explicit and explicit not in {"cosmos", "cosmosdb", "azure-cosmos", "file"}:
        raise ValueError("HARIS_INSIGHTS_BACKEND must select cosmos or file")
    if backend not in {"cosmos", "cosmosdb", "azure-cosmos"}:
        backend = "file"
    return require_cosmos_store(_cached_get_insight_store(backend), "HARIS_INSIGHTS_BACKEND")


get_insight_store.cache_clear = _cached_get_insight_store.cache_clear
get_insight_store.cache_info = _cached_get_insight_store.cache_info


def make_insight(
    *,
    insight_id: str,
    job_name: str,
    title: str,
    summary: str,
    details: dict[str, Any] | None = None,
    owner_id: str = SYSTEM_OWNER_ID,
) -> dict[str, Any]:
    return {
        "id": insight_id,
        "ownerId": owner_id,
        "type": "insight",
        "job_name": job_name,
        "title": title,
        "summary": summary,
        "details": details or {},
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
