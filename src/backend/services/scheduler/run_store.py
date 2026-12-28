"""Durable, owner-scoped state for proactive job runs."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend

TERMINAL_STATUSES = {"completed", "failed"}
RUN_VERSION = "v2"
LEASE_DURATION = timedelta(minutes=5)


class StaleRunLeaseError(RuntimeError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


def _scope_lease_change(current, run, action):
    now = utc_now()
    token = run.get("collection_token")
    if action == "acquire":
        if current and any(
            current.get(key) and datetime.fromisoformat(current[key]) > now
            for key in ("expires_at", "backoff_until")
        ):
            return None
        return {
            "id": "finops-cost-lease", "ownerId": run["ownerId"],
            "docType": "finops_cost_lease", "token": str(uuid.uuid4()),
            "run_id": run["run_id"], "expires_at": (now + LEASE_DURATION).isoformat(),
            "backoff_until": None,
        }
    if not current or not token or current.get("token") != token:
        raise StaleRunLeaseError("Cost collection scope lease is stale.")
    if action in {"renew", "check"}:
        if datetime.fromisoformat(current["expires_at"]) <= now:
            raise StaleRunLeaseError("Cost collection scope lease expired.")
        return {**current, "expires_at": (now + LEASE_DURATION).isoformat()} if action == "renew" else current
    return {**current, "expires_at": now.isoformat(), "token": None,
            "backoff_until": run.get("scope_backoff_until")}


def retry_available_at(run: dict[str, Any]) -> str:
    backoff = run.get("scope_backoff_until")
    if backoff and datetime.fromisoformat(backoff) > utc_now():
        return backoff
    return iso_now()


def configured_cost_scope() -> str:
    scope = (os.getenv("HARIS_COST_SCOPE") or "").strip().rstrip("/").lower()
    if not scope:
        subscription = (os.getenv("AZURE_SUBSCRIPTION_ID") or "").strip()
        if subscription:
            scope = f"/subscriptions/{subscription.lower()}"
    if not scope and os.getenv("HARIS_DIGEST_EXECUTOR", "foundry").strip().lower() == "demo":
        scope = "/subscriptions/offline-demo"
    if not scope:
        raise ValueError("No authorized cost scope is configured for proactive jobs.")
    allowed = {
        item.strip().rstrip("/").lower()
        for item in os.getenv("HARIS_ALLOWED_COST_SCOPES", "").split(",")
        if item.strip()
    }
    if allowed and scope not in allowed:
        raise PermissionError("Configured cost scope is outside HARIS_ALLOWED_COST_SCOPES.")
    return scope


def authorize_tenant(tenant_id: str) -> None:
    allowed = {
        item.strip()
        for item in os.getenv("HARIS_DIGEST_ALLOWED_TENANTS", "").split(",")
        if item.strip()
    }
    if allowed and tenant_id not in allowed:
        raise PermissionError("This tenant is not authorized to run proactive cost analysis.")


def scope_owner_id(tenant_id: str, scope: str) -> str:
    digest = hashlib.sha256(scope.strip().rstrip("/").lower().encode("utf-8")).hexdigest()[:20]
    return f"digest:{tenant_id}:{digest}"


def refresh_owner_id(tenant_id: str, scope: str, user_id: str) -> str:
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:20]
    return f"{scope_owner_id(tenant_id, scope)}:user:{digest}"


def current_period(name: str, now: datetime | None = None) -> str:
    now = now or utc_now()
    day = now.date()
    if name in {"weekly-digest", "weekly-vm-rightsizing"}:
        calendar = day.isocalendar()
        return f"{calendar.year}-W{calendar.week:02d}"
    if name == "monthly-close-pack":
        return f"{day.year:04d}-{day.month:02d}"
    return day.isoformat()


def idempotency_key(
    *,
    tenant_id: str,
    scope: str,
    name: str,
    period: str,
    version: str = RUN_VERSION,
) -> str:
    raw = "\x1f".join((tenant_id, scope.strip().rstrip("/").lower(), name, period, version))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_run(
    *,
    tenant_id: str,
    owner_id: str,
    requested_by: str,
    name: str,
    scope: str,
    period: str,
    executor: str,
    version: str = RUN_VERSION,
) -> dict[str, Any]:
    created = utc_now()
    scope = scope.strip().rstrip("/").lower()
    now = created.isoformat()
    days = 45 if name == "daily-cost-collection" else 7 if name in {"weekly-digest", "weekly-vm-rightsizing"} else 30 if name == "monthly-close-pack" else 1
    window_end = created.date()
    window_start = window_end - timedelta(days=days)
    key = idempotency_key(
        tenant_id=tenant_id,
        scope=scope,
        name=name,
        period=period,
        version=version,
    )
    return {
        "id": f"jobrun-{key}",
        "ownerId": owner_id,
        "docType": "job_run",
        "run_id": str(uuid.uuid4()),
        "idempotency_key": key,
        "version": version,
        "tenant_id": tenant_id,
        "requested_by": requested_by,
        "job_name": name,
        "scope": scope,
        "period": period,
        "evidence_window": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "days": days,
        },
        "executor": executor,
        "status": "queued",
        "stage": "queued",
        "attempt": 0,
        "max_attempts": max(1, min(int(os.getenv("HARIS_JOB_MAX_ATTEMPTS", "3")), 5)),
        "created_at": now,
        "updated_at": now,
        "available_at": now,
        "lease_expires_at": None,
        "correlation_id": str(uuid.uuid4()),
        "result": None,
        "error": None,
        "notification_status": "not_started",
        "notification_error": None,
    }


class JsonJobRunStore:
    """Atomic local JSON store used for development and single-host installs."""

    _locks: dict[str, threading.RLock] = {}
    _locks_guard = threading.Lock()

    def __init__(self, path: str | Path | None = None) -> None:
        home = Path(os.getenv("HARIS_HOME") or Path.home() / ".haris")
        self.path = Path(
            path or os.getenv("HARIS_JOB_RUNS_FILE") or home / "job-runs.json"
        ).resolve()
        key = str(self.path).casefold()
        with self._locks_guard:
            self._lock = self._locks.setdefault(key, threading.RLock())

    def enqueue(self, run: dict[str, Any], *, retry_failed: bool = False) -> tuple[dict[str, Any], bool]:
        with self._transaction():
            rows = self._read()
            existing = next(
                (row for row in rows if row["idempotency_key"] == run["idempotency_key"]),
                None,
            )
            if existing is not None:
                if retry_failed and existing["status"] == "failed":
                    existing.update(
                        status="queued",
                        stage="queued",
                        attempt=0,
                        requested_by=run["requested_by"],
                        updated_at=iso_now(),
                        available_at=retry_available_at(existing),
                        lease_expires_at=None,
                        worker_id=None,
                        lease_token=None,
                        lease_fence=None,
                        correlation_id=str(uuid.uuid4()),
                        error=None,
                        notification_status="not_started",
                        notification_error=None,
                    )
                    self._write(rows)
                    return dict(existing), True
                return dict(existing), False
            rows.append(dict(run))
            self._write(rows)
            return dict(run), True

    def get(self, run_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._transaction():
            row = next(
                (
                    item
                    for item in self._read()
                    if item["run_id"] == run_id and item["ownerId"] == owner_id
                ),
                None,
            )
            return dict(row) if row else None

    def history(self, owner_id: str, name: str, limit: int = 32) -> list[dict[str, Any]]:
        with self._transaction():
            rows = [row for row in self._read()
                    if row["ownerId"] == owner_id and row["job_name"] == name]
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)[:limit]

    def collection_lease(self, run, action):
        with self._transaction():
            path = self.path.with_suffix(".cost-leases.json")
            leases = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            changed = _scope_lease_change(leases.get(run["ownerId"]), run, action)
            if changed is None:
                return False
            if action == "check":
                return True
            leases[run["ownerId"]] = changed
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(leases), encoding="utf-8")
            os.replace(temporary, path)
            if action == "acquire":
                run["collection_token"] = changed["token"]
            return True


    def claim_next(
        self, worker_id: str, *, run_id: str | None = None, owner_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._transaction():
            rows = self._read()
            now = utc_now()
            self._recover(
                [
                    row for row in rows
                    if (run_id is None or row["run_id"] == run_id)
                    and (owner_id is None or row["ownerId"] == owner_id)
                ],
                now,
            )
            queued = sorted(
                (
                    row
                    for row in rows
                    if row["status"] == "queued"
                    and datetime.fromisoformat(row["available_at"]) <= now
                    and (run_id is None or row["run_id"] == run_id)
                    and (owner_id is None or row["ownerId"] == owner_id)
                ),
                key=lambda row: row["created_at"],
            )
            if not queued:
                self._write(rows)
                return None
            row = queued[0]
            row.update(
                status="running",
                stage="analysis",
                attempt=int(row.get("attempt", 0)) + 1,
                worker_id=worker_id,
                lease_token=str(uuid.uuid4()),
                updated_at=iso_now(),
                lease_expires_at=(now + LEASE_DURATION).isoformat(),
            )
            row["lease_fence"] = row["lease_token"]
            self._write(rows)
            return dict(row)

    def update(self, run: dict[str, Any]) -> None:
        with self._transaction():
            rows = self._read()
            for index, row in enumerate(rows):
                if row["run_id"] == run["run_id"]:
                    current_fence = row.get("lease_fence") or row.get("lease_token")
                    incoming_fence = run.get("lease_token") or run.get("lease_fence")
                    if current_fence and incoming_fence != current_fence:
                        raise StaleRunLeaseError(
                            f"Worker lease is stale for job run {run['run_id']}"
                        )
                    updated = {**run, "updated_at": iso_now()}
                    if updated.get("lease_token"):
                        updated["lease_fence"] = updated["lease_token"]
                    if updated.get("status") != "running":
                        updated["lease_token"] = None
                    rows[index] = updated
                    self._write(rows)
                    run.clear()
                    run.update(updated)
                    return
            raise KeyError(f"Unknown job run: {run['run_id']}")

    def renew(self, run: dict[str, Any]) -> None:
        with self._transaction():
            rows = self._read()
            for index, row in enumerate(rows):
                if row["run_id"] != run["run_id"]:
                    continue
                if not run.get("lease_token") or run["lease_token"] != row.get("lease_token"):
                    raise StaleRunLeaseError(
                        f"Worker lease is stale for job run {run['run_id']}"
                    )
                row["lease_expires_at"] = (utc_now() + LEASE_DURATION).isoformat()
                row["updated_at"] = iso_now()
                rows[index] = row
                self._write(rows)
                run.update(row)
                return
            raise KeyError(f"Unknown job run: {run['run_id']}")

    def _recover(self, rows: list[dict[str, Any]], now: datetime) -> None:
        for row in rows:
            lease = row.get("lease_expires_at")
            if row["status"] != "running" or not lease:
                continue
            if datetime.fromisoformat(lease) > now:
                continue
            if int(row.get("attempt", 0)) >= int(row.get("max_attempts", 3)):
                row.update(
                    status="failed",
                    stage="worker",
                    error={
                        "code": "worker_lease_expired",
                        "message": "The digest worker stopped before completing this run.",
                        "retryable": True,
                    },
                )
            else:
                row.update(
                    status="queued",
                    stage="queued",
                    available_at=now.isoformat(),
                )
            row["lease_expires_at"] = None
            row["worker_id"] = None
            row["lease_token"] = None
            row["lease_fence"] = str(uuid.uuid4())
            row["updated_at"] = iso_now()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(f"{self.path.suffix}.lock")
            with lock_path.open("a+b") as handle:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    handle.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError(f"Job run file must contain a JSON array: {self.path}")
        return data

    def _write(self, rows: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        temporary.write_text(json.dumps(rows, indent=2, ensure_ascii=True), encoding="utf-8")
        os.replace(temporary, self.path)


class CosmosJobRunStore:
    """Cosmos implementation using optimistic concurrency for worker claims."""

    def __init__(self, container=None) -> None:
        if container is None:
            endpoint = os.getenv("COSMOS_ENDPOINT", "").strip()
            if not endpoint:
                raise ValueError("COSMOS_ENDPOINT is required for the Cosmos job run backend")
            from utils.cached_clients import get_cosmos_container

            container = get_cosmos_container(
                endpoint,
                os.getenv("COSMOS_DATABASE", "haris").strip() or "haris",
                os.getenv("COSMOS_INSIGHTS_CONTAINER", "insights").strip() or "insights",
                "/ownerId",
            )
        self._container = container

    def collection_lease(self, run, action):
        try:
            current = self._container.read_item(item="finops-cost-lease", partition_key=run["ownerId"])
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            current = None
        changed = _scope_lease_change(current, run, action)
        if changed is None:
            return False
        if action == "check":
            return True
        try:
            if current is None:
                self._container.create_item(body=changed)
            else:
                changed["_etag"] = current["_etag"]
                self._replace(changed)
        except Exception as exc:
            if getattr(exc, "status_code", None) in {409, 412}:
                if action == "acquire":
                    return False
                raise StaleRunLeaseError("Cost collection scope lease was superseded.") from None
            raise
        if action == "acquire":
            run["collection_token"] = changed["token"]
        return True

    def enqueue(self, run: dict[str, Any], *, retry_failed: bool = False) -> tuple[dict[str, Any], bool]:
        try:
            created = self._container.create_item(body=run)
            return dict(created or run), True
        except Exception as exc:
            if getattr(exc, "status_code", None) != 409:
                raise
        existing = self._container.read_item(item=run["id"], partition_key=run["ownerId"])
        if retry_failed and existing["status"] == "failed":
            existing.update(
                status="queued",
                stage="queued",
                attempt=0,
                requested_by=run["requested_by"],
                updated_at=iso_now(),
                available_at=retry_available_at(existing),
                lease_expires_at=None,
                worker_id=None,
                lease_token=None,
                lease_fence=None,
                correlation_id=str(uuid.uuid4()),
                error=None,
                notification_status="not_started",
                notification_error=None,
            )
            return self._replace(existing), True
        return existing, False

    def get(self, run_id: str, owner_id: str) -> dict[str, Any] | None:
        rows = list(
            self._container.query_items(
                query=(
                    "SELECT * FROM c WHERE c.ownerId = @owner AND c.docType = @type "
                    "AND c.run_id = @run"
                ),
                parameters=[
                    {"name": "@owner", "value": owner_id},
                    {"name": "@type", "value": "job_run"},
                    {"name": "@run", "value": run_id},
                ],
                partition_key=owner_id,
            )
        )
        return rows[0] if rows else None

    def history(self, owner_id: str, name: str, limit: int = 32) -> list[dict[str, Any]]:
        return list(self._container.query_items(
            query=(f"SELECT TOP {max(1, min(int(limit), 100))} * FROM c "
                   "WHERE c.ownerId = @owner AND c.docType = @type "
                   "AND c.job_name = @name ORDER BY c.created_at DESC"),
            parameters=[{"name": "@owner", "value": owner_id},
                        {"name": "@type", "value": "job_run"},
                        {"name": "@name", "value": name}],
            partition_key=owner_id,
        ))

    def claim_next(
        self, worker_id: str, *, run_id: str | None = None, owner_id: str | None = None
    ) -> dict[str, Any] | None:
        now = utc_now()
        filters = ""
        parameters = [
            {"name": "@type", "value": "job_run"},
            {"name": "@queued", "value": "queued"},
            {"name": "@running", "value": "running"},
        ]
        if run_id is not None:
            filters += " AND c.run_id = @run"
            parameters.append({"name": "@run", "value": run_id})
        if owner_id is not None:
            filters += " AND c.ownerId = @owner"
            parameters.append({"name": "@owner", "value": owner_id})
        rows = list(
            self._container.query_items(
                query=(
                    "SELECT * FROM c WHERE c.docType = @type "
                    "AND (c.status = @queued OR c.status = @running)" + filters
                ),
                parameters=parameters,
                **(
                    {"partition_key": owner_id}
                    if owner_id is not None
                    else {"enable_cross_partition_query": True}
                ),
            )
        )
        rows.sort(key=lambda row: row["created_at"])
        for row in rows:
            lease = row.get("lease_expires_at")
            if row["status"] == "running" and lease and datetime.fromisoformat(lease) > now:
                continue
            if row["status"] == "queued" and datetime.fromisoformat(row["available_at"]) > now:
                continue
            if row["status"] == "running" and int(row.get("attempt", 0)) >= int(
                row.get("max_attempts", 3)
            ):
                row.update(
                    status="failed",
                    stage="worker",
                    lease_expires_at=None,
                    worker_id=None,
                    lease_token=None,
                    error={
                        "code": "worker_lease_expired",
                        "message": "The digest worker stopped before completing this run.",
                        "retryable": True,
                    },
                )
                try:
                    self._replace(row)
                except Exception as exc:
                    if getattr(exc, "status_code", None) not in {409, 412}:
                        raise
                continue
            row.update(
                status="running",
                stage="analysis",
                attempt=int(row.get("attempt", 0)) + 1,
                worker_id=worker_id,
                lease_token=str(uuid.uuid4()),
                updated_at=iso_now(),
                lease_expires_at=(now + LEASE_DURATION).isoformat(),
            )
            row["lease_fence"] = row["lease_token"]
            try:
                return self._replace(row)
            except Exception as exc:
                if getattr(exc, "status_code", None) in {409, 412}:
                    continue
                raise
        return None

    def update(self, run: dict[str, Any]) -> None:
        run["updated_at"] = iso_now()
        if run.get("status") != "running":
            run["lease_token"] = None
        try:
            updated = self._replace(run)
        except Exception as exc:
            if getattr(exc, "status_code", None) in {409, 412}:
                raise StaleRunLeaseError("Worker lease is stale for this job run.") from None
            raise
        run.clear()
        run.update(updated)

    def renew(self, run: dict[str, Any]) -> None:
        if not run.get("lease_token"):
            raise StaleRunLeaseError(
                f"Worker lease is missing for job run {run['run_id']}"
            )
        run["lease_expires_at"] = (utc_now() + LEASE_DURATION).isoformat()
        self.update(run)

    def _replace(self, run: dict[str, Any]) -> dict[str, Any]:
        etag = run.get("_etag")
        kwargs: dict[str, Any] = {
            "item": run["id"],
            "body": {
                key: value for key, value in run.items()
                if not key.startswith("_")
            },
        }
        if etag:
            from azure.core import MatchConditions

            kwargs.update(etag=etag, match_condition=MatchConditions.IfNotModified)
        return self._container.replace_item(**kwargs)


@lru_cache(maxsize=1)
def _cached_get_job_run_store(backend):
    if backend in {"cosmos", "cosmosdb", "azure-cosmos"}:
        try:
            return CosmosJobRunStore()
        except Exception:
            initialization_failed("HARIS_JOB_RUNS_BACKEND")
            raise
    return JsonJobRunStore()


def get_job_run_store():
    backend = select_backend("HARIS_JOB_RUNS_BACKEND", default="file")
    explicit = os.getenv("HARIS_JOB_RUNS_BACKEND", "").strip().lower()
    if explicit and explicit not in {"cosmos", "cosmosdb", "azure-cosmos", "file"}:
        raise ValueError("HARIS_JOB_RUNS_BACKEND must select cosmos or file")
    if backend not in {"cosmos", "cosmosdb", "azure-cosmos"}:
        backend = "file"
    return require_cosmos_store(_cached_get_job_run_store(backend), "HARIS_JOB_RUNS_BACKEND")


get_job_run_store.cache_clear = _cached_get_job_run_store.cache_clear
get_job_run_store.cache_info = _cached_get_job_run_store.cache_info
