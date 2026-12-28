"""
Durable cost-item store — persists ingested FOCUS™ cost & usage rows.

Backs the offline/snapshot ingestion path (POST /api/ingest/canonical). A
FinOps engineer uploads a FOCUS dataset (Parquet/CSV/JSON); the rows land here
so the agent can analyze them like any other cost data — no live cloud
connection required.

Mirrors the other Cosmos-backed stores (memory, skills):
  - Selected via ``COST_BACKEND`` else shared ``MEMORY_BACKEND`` (cosmos|sqlite).
  - Reuses the SAME Cosmos account/database; container ``COSMOS_COST_CONTAINER``
    (default ``costitems``), partitioned by ``/datasetId``.
  - Shared singleton CosmosClient (sdk-singleton-client) via cached_clients.
  - AAD-only auth.
  - Graceful: if Cosmos is unavailable/disabled, a no-op store is used and the
    ingest API reports the data was accepted-but-not-persisted rather than 500.

Partitioning rationale:
  Each uploaded dataset (one file / one snapshot) is a logical partition keyed
  by ``datasetId``. "Analyze this upload" is then a single-partition query
  (cheap, no cross-partition fan-out). Cross-dataset analytics are rare for the
  offline use case; when needed they run cross-partition explicitly.

Document shape (one per FOCUS row): see focus_models.FocusRecord.to_cosmos_doc.
A per-dataset manifest doc (docType="dataset") records provenance + totals.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend

if TYPE_CHECKING:
    from azure.core.credentials import TokenCredential

logger = logging.getLogger(__name__)

DEFAULT_DATABASE = "haris"
DEFAULT_CONTAINER = "costitems"
PARTITION_KEY_PATH = "/datasetId"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _NoOpCostStore:
    """File/disabled fallback: accepts calls but persists nothing."""

    enabled = False
    db_path = "(disabled)"

    def ingest(self, records, *, dataset_id, manifest=None) -> int:
        return 0

    def list_datasets(self) -> list[dict]:
        return []

    def get_summary(self, dataset_id: str) -> dict[str, Any]:
        return {}

    def get_trend(self, dataset_id: str) -> list[dict[str, Any]]:
        return []

    def get_kpis(self, dataset_id: str) -> list[dict[str, Any]]:
        return []

    def query_items(self, dataset_id: str, *, limit: int = 100) -> list[dict]:
        return []

    def delete_dataset(self, dataset_id: str) -> int:
        return 0


class CosmosCostStore:
    """Durable FOCUS cost-item store backed by Azure Cosmos DB."""

    enabled = True

    def __init__(
        self,
        endpoint: str | None = None,
        database: str | None = None,
        container: str | None = None,
        credential: "TokenCredential | None" = None,
    ) -> None:
        self._endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not self._endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos cost store")
        self._database_id = (database or os.environ.get("COSMOS_DATABASE") or DEFAULT_DATABASE).strip()
        self._container_id = (
            container or os.environ.get("COSMOS_COST_CONTAINER") or DEFAULT_CONTAINER
        ).strip()

        # Shared singleton client + control-plane-skipping container resolver.
        from utils.cached_clients import get_cosmos_client, get_cosmos_container

        self._client = get_cosmos_client(self._endpoint, credential=credential)
        self._container = get_cosmos_container(
            self._endpoint,
            self._database_id,
            self._container_id,
            PARTITION_KEY_PATH,
            credential=credential,
        )

    @property
    def db_path(self) -> str:
        host = self._endpoint.split("://", 1)[-1].rstrip("/")
        return f"cosmos://{host}/{self._database_id}/{self._container_id}"

    # ---- Writes ----

    # Cosmos transactional batch hard limit is 100 operations per call (all in
    # the same logical partition — which every cost doc is, by datasetId).
    _BATCH_SIZE = 100

    def ingest(self, records, *, dataset_id: str, manifest: dict | None = None) -> int:
        """Upsert FOCUS cost docs for a dataset; returns the count written.

        ``records`` is an iterable of docs already shaped by
        ``FocusRecord.to_cosmos_doc`` (so id/datasetId/partition are set). Upsert
        makes re-ingesting the same file idempotent (no duplicate rows). The
        optional manifest doc (docType="dataset") is written last so a partial
        failure doesn't advertise a complete dataset.

        Writes use Cosmos **transactional batch** (``execute_item_batch``) in
        chunks of 100 — all docs share the ``datasetId`` partition, which batch
        requires — so a 4k-row file is ~40 round-trips instead of 4,000 serial
        upserts. If a batch fails for any reason, that chunk falls back to
        per-row upserts so one bad row never sinks the other 99 (preserving the
        prior lenient behavior).
        """
        docs = list(records)
        written = 0
        for start in range(0, len(docs), self._BATCH_SIZE):
            chunk = docs[start:start + self._BATCH_SIZE]
            written += self._upsert_chunk(chunk, dataset_id)
        from core.persistence_policy import PersistenceUnavailableError, strict_persistence
        if strict_persistence() and written != len(docs):
            raise PersistenceUnavailableError("Required Cosmos dataset persistence incomplete")
        if manifest is not None:
            try:
                manifest = {
                    **manifest,
                    "id": f"{dataset_id}:_manifest",
                    "datasetId": dataset_id,
                    "docType": "dataset",
                    "updated_at": _now(),
                }
                self._container.upsert_item(body=manifest)
            except Exception as exc:
                if strict_persistence():
                    raise PersistenceUnavailableError("Required Cosmos dataset manifest persistence failed") from None
                logger.warning("cost_store.ingest manifest upsert failed (dataset=%s): %s", dataset_id, exc)
        return written

    def _upsert_chunk(self, chunk: list[dict], dataset_id: str) -> int:
        """Upsert up to 100 same-partition docs via one transactional batch.

        Falls back to per-row upserts if the batch call fails, so a single bad
        row doesn't fail the whole chunk. Returns the number written.
        """
        if not chunk:
            return 0
        try:
            ops = [("upsert", (doc,)) for doc in chunk]
            self._container.execute_item_batch(
                batch_operations=ops, partition_key=dataset_id
            )
            return len(chunk)
        except Exception as exc:
            logger.warning(
                "cost_store.ingest batch of %d failed (dataset=%s): %s — falling back to per-row",
                len(chunk), dataset_id, exc,
            )
            written = 0
            for doc in chunk:
                try:
                    self._container.upsert_item(body=doc)
                    written += 1
                except Exception as row_exc:
                    logger.warning("cost_store.ingest row upsert failed (dataset=%s): %s", dataset_id, row_exc)
            return written

    def delete_dataset(self, dataset_id: str) -> int:
        """Delete all docs (cost items + manifest) for a dataset. Returns count.

        Deletes the manifest doc FIRST so ``list_datasets`` stops returning the
        dataset immediately — the user-visible "is it gone yet?" signal flips
        right away, before we drain the (potentially thousands of) cost_item
        rows. Otherwise a row-deletion loop on a 4k-row file makes the UI look
        like the delete silently failed because the list refresh still shows
        the manifest while rows are being chewed through.
        """
        deleted = 0
        # 1) Manifest first — this is the doc list_datasets reads. Killing it
        #    up front means the UI sees the dataset disappear on the very next
        #    list refresh, even if the row drain below is still in flight.
        try:
            self._container.delete_item(
                item=f"{dataset_id}:_manifest", partition_key=dataset_id,
            )
            deleted += 1
        except Exception as exc:
            # Not fatal — the manifest may already be gone, or it may live
            # under a legacy id from an older upload. Fall through to the
            # by-query sweep below which will catch it either way.
            logger.debug("cost_store.delete_dataset manifest delete miss (dataset=%s): %s", dataset_id, exc)

        # 2) All remaining docs (cost_items + any straggler manifest).
        try:
            ids = list(
                self._container.query_items(
                    query="SELECT c.id FROM c WHERE c.datasetId = @d",
                    parameters=[{"name": "@d", "value": dataset_id}],
                    partition_key=dataset_id,
                )
            )
            for row in ids:
                try:
                    self._container.delete_item(item=row["id"], partition_key=dataset_id)
                    deleted += 1
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("cost_store.delete_dataset(%s) failed: %s", dataset_id, exc)
        return deleted

    # ---- Reads ----

    def list_datasets(self) -> list[dict]:
        """List dataset manifests (cross-partition — few, small docs)."""
        try:
            return list(
                self._container.query_items(
                    query="SELECT * FROM c WHERE c.docType = 'dataset' ORDER BY c.docType, c.updated_at DESC",
                    enable_cross_partition_query=True,
                )
            )
        except Exception as exc:
            logger.warning("cost_store.list_datasets failed: %s", exc)
            return []

    def query_items(self, dataset_id: str, *, limit: int = 100) -> list[dict]:
        """Return cost-item docs for one dataset (single-partition)."""
        try:
            return list(
                self._container.query_items(
                    query=(
                        "SELECT TOP @n * FROM c WHERE c.datasetId = @d AND c.docType = 'cost_item'"
                    ),
                    parameters=[
                        {"name": "@n", "value": int(limit)},
                        {"name": "@d", "value": dataset_id},
                    ],
                    partition_key=dataset_id,
                )
            )
        except Exception as exc:
            logger.warning("cost_store.query_items(%s) failed: %s", dataset_id, exc)
            return []

    def get_summary(self, dataset_id: str) -> dict[str, Any]:
        """Aggregate a dataset's spend by ServiceCategory (single-partition).

        Returns totals across the FOCUS cost metrics plus a per-category
        breakdown of EffectiveCost — the headline FinOps view.
        """
        try:
            rows = list(
                self._container.query_items(
                    query=(
                        "SELECT c.ServiceCategory AS category, "
                        "SUM(c.EffectiveCost) AS effective, "
                        "SUM(c.BilledCost) AS billed, "
                        "SUM(c.ListCost) AS list, "
                        "COUNT(1) AS items "
                        "FROM c WHERE c.datasetId = @d AND c.docType = 'cost_item' "
                        "GROUP BY c.ServiceCategory"
                    ),
                    parameters=[{"name": "@d", "value": dataset_id}],
                    partition_key=dataset_id,
                )
            )
            total_effective = sum((r.get("effective") or 0) for r in rows)
            total_billed = sum((r.get("billed") or 0) for r in rows)
            total_list = sum((r.get("list") or 0) for r in rows)
            return {
                "datasetId": dataset_id,
                "total_effective_cost": total_effective,
                "total_billed_cost": total_billed,
                "total_list_cost": total_list,
                # Commitment/negotiated savings the single-metric model can't express.
                "estimated_savings_vs_list": (total_list - total_effective),
                "by_service_category": sorted(
                    rows, key=lambda r: (r.get("effective") or 0), reverse=True
                ),
                # Daily spend trend (for the dashboard trendline). Cheap: same
                # single partition, one extra grouped query.
                "daily_trend": self.get_trend(dataset_id),
                # FinOps KPIs (best-practice, FinOps-Foundation-aligned).
                "kpis": self.get_kpis(dataset_id),
            }
        except Exception as exc:
            logger.warning("cost_store.get_summary(%s) failed: %s", dataset_id, exc)
            return {}

    def get_trend(self, dataset_id: str) -> list[dict[str, Any]]:
        """Daily EffectiveCost trend for a dataset (single-partition GROUP BY).

        FOCUS ``ChargePeriodStart`` is stored as an ISO string at day
        granularity in provider exports, so grouping on it directly yields one
        bucket per day. Returns ``[{date, effective, billed}]`` sorted ascending
        by date — ready to plot as a trendline.
        """
        try:
            rows = list(
                self._container.query_items(
                    query=(
                        "SELECT c.ChargePeriodStart AS date, "
                        "SUM(c.EffectiveCost) AS effective, "
                        "SUM(c.BilledCost) AS billed "
                        "FROM c WHERE c.datasetId = @d AND c.docType = 'cost_item' "
                        "GROUP BY c.ChargePeriodStart"
                    ),
                    parameters=[{"name": "@d", "value": dataset_id}],
                    partition_key=dataset_id,
                )
            )
            return sorted(rows, key=lambda r: (r.get("date") or ""))
        except Exception as exc:
            logger.warning("cost_store.get_trend(%s) failed: %s", dataset_id, exc)
            return []

    def get_kpis(self, dataset_id: str) -> list[dict[str, Any]]:
        """Compute FinOps KPIs for a dataset (single-partition aggregates).

        Gathers the handful of scalar aggregates the KPI math needs (totals,
        untagged spend, committed spend, credits, day count) and hands them to
        the pure ``focus_kpis.compute_kpis`` calculator. Same output feeds the
        UI KPI strip and the agent's compute_cost_kpis tool.
        """
        from services.focus_kpis import compute_kpis

        def _scalar(query: str) -> float | None:
            try:
                rows = list(
                    self._container.query_items(
                        query=query,
                        parameters=[{"name": "@d", "value": dataset_id}],
                        partition_key=dataset_id,
                    )
                )
                if not rows:
                    return None
                # ``SELECT VALUE SUM(...)`` returns a RAW scalar (e.g. 543.52),
                # not a dict — so unwrap a dict only when we actually got one.
                first = rows[0]
                val = next(iter(first.values()), None) if isinstance(first, dict) else first
                return float(val) if val is not None else None
            except Exception as exc:
                logger.debug("cost_store KPI scalar query failed: %s", exc)
                return None

        base = "FROM c WHERE c.datasetId = @d AND c.docType = 'cost_item'"
        agg: dict[str, Any] = {
            "total_effective": _scalar(f"SELECT VALUE SUM(c.EffectiveCost) {base}"),
            "total_billed": _scalar(f"SELECT VALUE SUM(c.BilledCost) {base}"),
            "total_list": _scalar(f"SELECT VALUE SUM(c.ListCost) {base}"),
            # Untagged: Tags missing, or normalized to an empty object {} by
            # FocusRecord, or an empty string from a CSV source.
            "untagged_effective": _scalar(
                f"SELECT VALUE SUM(c.EffectiveCost) {base} "
                "AND (NOT IS_DEFINED(c.Tags) OR c.Tags = {{}} OR c.Tags = '' OR c.Tags = null)"
            ),
            # Committed: a CommitmentDiscountId is present and non-empty.
            "committed_effective": _scalar(
                f"SELECT VALUE SUM(c.EffectiveCost) {base} AND IS_DEFINED(c.CommitmentDiscountId) "
                "AND c.CommitmentDiscountId != null AND c.CommitmentDiscountId != ''"
            ),
            "credits_effective": _scalar(
                f"SELECT VALUE SUM(c.EffectiveCost) {base} AND c.ChargeCategory IN ('Credit', 'Refund')"
            ),
            "day_count": _scalar(
                f"SELECT VALUE COUNT(1) FROM (SELECT DISTINCT c.ChargePeriodStart "
                f"FROM c WHERE c.datasetId = @d AND c.docType = 'cost_item')"
            ),
        }
        # Cosmos ``SELECT VALUE SUM(...)`` over ZERO matching rows returns an
        # empty result (→ None here), NOT 0. For the SUBSET sums (untagged /
        # committed / credits) "no rows matched the filter" legitimately means
        # 0 — e.g. a fully-tagged dataset has 0 untagged spend, which is a
        # green KPI, not "not computable". So once we know the dataset has data
        # (total_effective present), coalesce those subset sums None→0.0. The
        # TOTALS stay None if truly absent (→ those KPIs remain N/A).
        if agg.get("total_effective") is not None:
            for k in ("untagged_effective", "committed_effective", "credits_effective"):
                if agg.get(k) is None:
                    agg[k] = 0.0
        try:
            return compute_kpis(agg)
        except Exception as exc:
            logger.warning("cost_store.get_kpis(%s) compute failed: %s", dataset_id, exc)
            return []


# ============================================================================
# Factory (singleton)
# ============================================================================

_store = None
_store_lock = None


def _cost_backend() -> str:
    return select_backend("COST_BACKEND", default="sqlite")


def get_cost_store() -> "CosmosCostStore | _NoOpCostStore":
    """Return the durable cost store (Cosmos) or a no-op fallback.

    No-op fallback is development-only; strict deployments require Cosmos.
    """
    global _store, _store_lock
    select_backend("COST_BACKEND")
    require_cosmos_store(_store, "COST_BACKEND")
    if _store is not None:
        return require_cosmos_store(_store, "COST_BACKEND")
    import threading

    if _store_lock is None:
        _store_lock = threading.Lock()
    with _store_lock:
        if _store is not None:
            return require_cosmos_store(_store, "COST_BACKEND")
        if _cost_backend() in {"cosmos", "cosmosdb", "azure-cosmos"}:
            try:
                _store = CosmosCostStore()
                logger.info("Cost store backend: Cosmos DB (%s)", _store.db_path)
                return require_cosmos_store(_store, "COST_BACKEND")
            except Exception as exc:
                initialization_failed("COST_BACKEND")
                logger.error(
                    "COST_BACKEND=cosmos requested but init failed (%s); "
                    "ingested cost data will NOT persist.",
                    exc,
                )
        _store = _NoOpCostStore()
        return require_cosmos_store(_store, "COST_BACKEND")


def reset_cost_store() -> None:
    """Reset the singleton (tests)."""
    global _store
    _store = None


__all__ = ["CosmosCostStore", "get_cost_store", "reset_cost_store"]
