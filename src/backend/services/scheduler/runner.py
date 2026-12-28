"""Durable proactive job dispatch, execution, and optional scheduling."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from core.persistence_readiness import jobs_enabled, validate_job_persistence
from services.feature_policy import (
    IDENTITY_TENANT_UNSET,
    FeatureDisabled,
    notifications_enabled,
    require_job_access,
)
from services.scheduler import independent
from services.scheduler.digest_executor import DigestStageError, get_digest_executor
from services.scheduler.digest_sections import collect_weekly_sections
from services.scheduler.insights import get_insight_store
from services.scheduler.jobs import (
    build_cost_evidence,
    build_digest_insight,
    run_daily_anomaly_scan,
    run_monthly_close_pack,
    run_weekly_digest,
)
from services.scheduler.run_store import (
    StaleRunLeaseError,
    authorize_tenant,
    configured_cost_scope,
    current_period,
    get_job_run_store,
    new_run,
    refresh_owner_id,
    scope_owner_id,
)
from services.scheduler.synthesis import synthesize

logger = logging.getLogger(__name__)
LEASE_RENEW_SECONDS = 60
_MAX_BACKOFF_SECONDS = 3600
JOBS = {
    "daily-cost-collection": None,
    "weekly-vm-rightsizing": None,
    "daily-anomaly-scan": run_daily_anomaly_scan,
    "weekly-digest": run_weekly_digest,
    "monthly-close-pack": run_monthly_close_pack,
}
JOB_NAMES = tuple(JOBS)
MAX_REPORT_VERSION = 5


def dispatch_digest_refresh(
    source_id: str, *, tenant_id: str, requested_by: str,
    feature_tenant_id: str | None | object = IDENTITY_TENANT_UNSET,
    store=None, insight_store=None,
) -> tuple[dict[str, Any], bool]:
    """A persisted parent allocates exactly one successor per authenticated owner."""
    require_job_access(requested_by, tenant_id, feature_tenant_id=feature_tenant_id)
    authorize_tenant(tenant_id)
    scope = configured_cost_scope()
    validate_job_persistence(store, insight_store)
    owner_id = refresh_owner_id(tenant_id, scope, requested_by)
    insight_store = insight_store or get_insight_store()
    source = insight_store.get(source_id, owner_id) or insight_store.get(
        source_id, scope_owner_id(tenant_id, scope),
    )
    if source is None or source.get("job_name") != "weekly-digest":
        raise LookupError("Weekly report not found in your authorized scope.")
    details = source.get("details") or {}
    period = current_period("weekly-digest")
    source_period = details.get("report_period") or source_id.removeprefix("weekly-digest-")
    if source_period != period:
        raise ValueError("Only the current ISO week's report can be updated. Run this week's digest first.")
    revision = details.get("report_version", 1)
    if not isinstance(revision, int) or not 1 <= revision < MAX_REPORT_VERSION:
        raise ValueError(f"This report has reached the {MAX_REPORT_VERSION}-version weekly limit.")
    executor = os.getenv("HARIS_DIGEST_EXECUTOR", "foundry").strip().lower()
    if executor not in {"foundry", "demo"}:
        raise ValueError("HARIS_DIGEST_EXECUTOR must be 'foundry' or 'demo'")
    revision += 1
    # Include caller identity in both durable run and insight identities. Original
    # cron identity remains unchanged; concurrent requests for a parent conflict.
    version = f"refresh:{owner_id}:{revision}"
    run = new_run(
        tenant_id=tenant_id, owner_id=owner_id, requested_by=requested_by,
        name="weekly-digest", scope=scope, period=period, executor=executor,
        version=version,
    )
    run.update(
        report_version=revision, source_insight_id=source_id,
        insight_id=f"weekly-digest-{period}-v{revision}-{run['idempotency_key'][:20]}",
        action_owner_id=requested_by, suppress_notifications=True,
    )
    if feature_tenant_id is not IDENTITY_TENANT_UNSET:
        run["feature_tenant_id"] = feature_tenant_id
    if independent.enabled():
        independent.validate_config()
        run.update(independent_finops=True,
                   dependency_deadline=(datetime.now(timezone.utc) + timedelta(
                       seconds=independent.setting("HARIS_FINOPS_REFRESH_TIMEOUT_SECONDS", 900)
                   )).isoformat())
    return (store or get_job_run_store()).enqueue(run)


async def run_job(name: str, *, store=None, notifier=None) -> dict[str, Any]:
    """Backward-compatible synchronous runner for non-HTTP callers and tests."""
    if name not in JOBS:
        raise ValueError(f"Unknown job '{name}'. Valid jobs: {', '.join(JOB_NAMES)}")
    from services.owner_context import current_identity_tenant_id, current_owner_id, current_tenant_id

    require_job_access(
        current_owner_id(), current_tenant_id(),
        feature_tenant_id=current_identity_tenant_id(),
    )
    validate_job_persistence(insight_store=store)
    job = JOBS[name]
    if name in {"daily-cost-collection", "weekly-vm-rightsizing"} or independent.enabled():
        raise ValueError("Independent FinOps jobs require durable dispatch_job execution.")
    generated = await asyncio.to_thread(job)
    insight_store = store or get_insight_store()
    created: list[dict[str, Any]] = []
    for insight in generated:
        if await asyncio.to_thread(insight_store.create, insight):
            created.append(insight)
    notification_results = []
    if created and notifications_enabled(
        current_owner_id(), current_tenant_id(),
        feature_tenant_id=current_identity_tenant_id(),
    ):
        if notifier is None:
            from services.notify.notifier import get_notifier

            notifier = get_notifier()
        notification_results = await notifier.notify(created)
    return {
        "job_name": name,
        "created_count": len(created),
        "insights": created,
        "notifications": notification_results,
    }


def dispatch_job(
    name: str,
    *,
    tenant_id: str,
    requested_by: str,
    retry_failed: bool = False,
    feature_tenant_id: str | None | object = IDENTITY_TENANT_UNSET,
    store=None,
) -> tuple[dict[str, Any], bool]:
    if name not in JOBS:
        raise ValueError(f"Unknown job '{name}'. Valid jobs: {', '.join(JOB_NAMES)}")
    require_job_access(requested_by, tenant_id, feature_tenant_id=feature_tenant_id)
    authorize_tenant(tenant_id)
    validate_job_persistence(store)
    scope = configured_cost_scope()
    owner_id = scope_owner_id(tenant_id, scope)
    independent_path = independent.enabled() or name in {"daily-cost-collection", "weekly-vm-rightsizing"}
    cost_input = None
    version = None
    if independent_path:
        independent.validate_config()
        durable_store = store or get_job_run_store()
        if name in {"daily-cost-collection", "daily-anomaly-scan"}:
            history = durable_store.history(owner_id, "daily-cost-collection")
            cost_input = history[0] if history else None
        if name == "daily-cost-collection" and cost_input and cost_input["evidence_window"]["end"] == datetime.now(timezone.utc).date().isoformat():
            # A fresh manual generation also covers today's scheduled collection.
            # Do not resurrect an older success after the CURRENT generation failed.
            return durable_store.enqueue(cost_input, retry_failed=retry_failed)
        if name == "daily-anomaly-scan" and cost_input:
            version = f"{independent.INDEPENDENT_VERSION}:input:{cost_input['run_id']}"
    executor = (
        os.getenv("HARIS_DIGEST_EXECUTOR", "foundry").strip().lower()
        if name == "weekly-digest"
        else "deterministic"
    )
    if name == "weekly-digest" and executor not in {"foundry", "demo"}:
        raise ValueError("HARIS_DIGEST_EXECUTOR must be 'foundry' or 'demo'")
    run = new_run(
        tenant_id=tenant_id,
        owner_id=owner_id,
        requested_by=requested_by,
        name=name,
        scope=scope,
        period=current_period(name),
        executor=executor,
        **({"version": version} if version else {}),
    )
    if feature_tenant_id is not IDENTITY_TENANT_UNSET:
        run["feature_tenant_id"] = feature_tenant_id
    if independent_path:
        run["independent_finops"] = True
        if name == "daily-cost-collection":
            independent.inherit_cost_backoff(run, history)
        if name == "daily-anomaly-scan" and cost_input:
            run["cost_input_run_id"] = cost_input["run_id"]
    return (store or get_job_run_store()).enqueue(run, retry_failed=retry_failed)


def retry_run(
    run: dict[str, Any],
    *,
    requested_by: str,
    feature_tenant_id: str | None | object = IDENTITY_TENANT_UNSET,
    store=None,
) -> tuple[dict[str, Any], bool]:
    """Retry the original frozen period, scope, owner, and executor."""
    retrying_notification = run["status"] == "completed" and run.get("notification_status") == "failed"
    if retrying_notification:
        if not notifications_enabled(
            requested_by, run["tenant_id"], feature_tenant_id=feature_tenant_id,
        ):
            raise FeatureDisabled("weekly_insights_notifications")
    else:
        validate_job_persistence(store)
    require_job_access(requested_by, run["tenant_id"], feature_tenant_id=feature_tenant_id)
    authorize_tenant(run["tenant_id"])
    scope = configured_cost_scope()
    expected_owner = scope_owner_id(run["tenant_id"], scope)
    if run.get("suppress_notifications"):
        expected_owner = refresh_owner_id(run["tenant_id"], scope, requested_by)
        if run.get("action_owner_id") != requested_by:
            raise PermissionError("Only the report owner can retry an updated report.")
    if scope != run["scope"] or expected_owner != run["ownerId"]:
        raise PermissionError("The original cost scope is no longer authorized.")
    if run["status"] == "completed" and run.get("notification_status") == "failed":
        if not run.get("notification_payload"):
            raise ValueError("This run does not contain a durable notification payload.")
        run.update(
            status="queued",
            stage="notification",
            attempt=0,
            requested_by=requested_by,
            available_at=datetime.now(timezone.utc).isoformat(),
            lease_expires_at=None,
            worker_id=None,
            correlation_id=str(uuid.uuid4()),
            notification_status="pending",
            notification_error=None,
        )
        (store or get_job_run_store()).update(run)
        return run, True
    candidate = {
        **run,
        "requested_by": requested_by,
        "period": run["period"],
        "scope": run["scope"],
        "ownerId": run["ownerId"],
        "executor": run["executor"],
    }
    return (store or get_job_run_store()).enqueue(candidate, retry_failed=True)


async def execute_claimed_run(run: dict[str, Any], *, run_store=None, insight_store=None) -> None:
    validate_job_persistence(run_store, insight_store)
    run_store = run_store or get_job_run_store()
    collection_acquired = False
    if run.get("notification_status") == "pending" and run.get("notification_payload"):
        try:
            await _notify(run, run["notification_payload"], run_store)
        except Exception:
            logger.exception(
                "Notification state update failed for run %s correlation_id=%s",
                run["run_id"], run["correlation_id"],
            )
        return
    try:
        try:
            require_job_access(
                run.get("action_owner_id") or run.get("requested_by"), run.get("tenant_id"),
                feature_tenant_id=run.get("feature_tenant_id", IDENTITY_TENANT_UNSET),
            )
        except FeatureDisabled as exc:
            raise DigestStageError("authorization", "feature_disabled", "FinOps background generation is disabled.", retryable=False) from exc
        if run.get("independent_finops"):
            try:
                authorize_tenant(run["tenant_id"])
                scope = configured_cost_scope()
                expected_owner = scope_owner_id(run["tenant_id"], scope)
                if run.get("action_owner_id"):
                    expected_owner = refresh_owner_id(run["tenant_id"], scope, run["action_owner_id"])
                if run["scope"] != scope or run["ownerId"] != expected_owner:
                    raise PermissionError("Frozen job scope/owner no longer authorized.")
            except (PermissionError, ValueError):
                raise DigestStageError("authorization", "job_scope_not_authorized",
                                       "Frozen job tenant, scope or owner is no longer authorized.") from None
        run["stage"] = "upstream"
        run_store.update(run)
        if run.get("independent_finops") and run["job_name"] in independent.PRODUCERS:
            if run["job_name"] == "daily-cost-collection":
                if await _defer_scope_collection(run, run_store):
                    return
                collection_acquired = True
            if run["job_name"] == "daily-anomaly-scan":
                owner = scope_owner_id(run["tenant_id"], run["scope"])
                reference = run.get("cost_input_run_id")
                history = run_store.history(owner, "daily-cost-collection") if not reference else []
                source = run_store.get(reference, owner) if reference else (history[0] if history else None)
                if source and source["status"] in {"queued", "running"}:
                    if await _defer_inputs(run, run_store):
                        return
                    raise DigestStageError("upstream", "dependency_timeout", "Cost collection did not complete before the input deadline.")
            try:
                result = await _produce_with_deadline(run, run_store)
            except TimeoutError as exc:
                raise DigestStageError("upstream", "job_timeout", "Read-only evidence job timed out.") from exc
            except (DigestStageError, StaleRunLeaseError):
                raise
            except Exception as exc:
                # Upstream SDK bodies can contain private identifiers. Persist/log
                # only bounded public error classifications on this new path.
                raise independent.public_failure(exc) from None
            run.update(status="completed", stage="completed", result=result, error=None,
                       lease_expires_at=None, worker_id=None, notification_status="suppressed")
            independent.record_attempt(run, "completed")
            run_store.update(run)
            return
        if run["job_name"] == "weekly-digest" and run.get("independent_finops"):
            if run.get("suppress_notifications"):
                if not run.get("input_runs"):
                    run["input_runs"] = await asyncio.to_thread(independent.dispatch_refresh_inputs, run, run_store)
                    run_store.update(run)
                if await asyncio.to_thread(independent.dependencies_pending, run, run_store):
                    if await _defer_inputs(run, run_store):
                        return
            try:
                evidence, sections, rendered = await asyncio.wait_for(
                    _to_thread_with_lease(run, run_store, independent.compose, run, run_store),
                    timeout=independent.setting("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", 600),
                )
            except TimeoutError as exc:
                raise DigestStageError("upstream", "job_timeout", "Evidence composition timed out.") from exc
            if run.get("dependencies_timed_out"):
                sections["refresh"] = {"status": "unavailable", "reason": "refresh_timeout",
                                       "rendered": "unavailable:refresh_timeout; pending inputs are not fresh findings."}
                rendered += "\n\n## Refresh\n" + sections["refresh"]["rendered"]
            evidence = evidence or {"insight_id": run.get("insight_id") or f"weekly-digest-{run['period']}",
                                    "job_name": "weekly-digest", "period": run["period"], "days": 7}
            run["stage"] = "model"
            run_store.update(run)
            try:
                artifact = await asyncio.wait_for(
                    _await_with_lease(run, run_store, synthesize(run, sections)),
                    timeout=independent.setting("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", 600),
                )
            except TimeoutError:
                raise DigestStageError("model", "synthesis_timeout", "Haris synthesis timed out; no fallback report was published.") from None
            await asyncio.to_thread(independent.validate_composed_inputs, run, sections, run_store)
            generated = [build_digest_insight(
                evidence=evidence, title="Weekly FinOps digest",
                summary=artifact.executive_summary,
                observations=[], evidence_refs=artifact.evidence_refs, executor=artifact.executor,
                owner_id=run["ownerId"], correlation_id=run["correlation_id"],
                sections=sections, rendered_sections=artifact.final_response,
            )]
            generated[0]["details"]["synthesis"] = artifact.model_dump()
            generated[0]["details"]["agent_response"] = {
                "content": artifact.final_response,
                "prompt_version": artifact.prompt_version,
                "executor": artifact.executor,
            }
            generated[0]["details"].update(report_period=run["period"], report_version=run.get("report_version", 1),
                                          scope=run["scope"], evidence_window=run["evidence_window"],
                                          action_owner_id=run.get("action_owner_id"), input_runs=run.get("input_runs"))
            if run.get("source_insight_id"):
                generated[0]["details"]["source_insight_id"] = run["source_insight_id"]
        elif run["job_name"] == "monthly-close-pack" and run.get("independent_finops"):
            evidence, section = await asyncio.wait_for(
                _to_thread_with_lease(run, run_store, independent.compose_cost_only, run, run_store),
                timeout=independent.setting("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", 600),
            )
            generated = [build_digest_insight(
                evidence=evidence, title="Monthly close pack", summary="Persisted coordinated cost evidence.",
                observations=[], evidence_refs=[], executor="independent_evidence",
                owner_id=run["ownerId"], correlation_id=run["correlation_id"],
                sections={"cost": section}, rendered_sections=section["rendered"],
            )]
        elif run["job_name"] == "weekly-digest":
            cost_error = None
            try:
                evidence = await _to_thread_with_lease(
                    run, run_store, build_cost_evidence, "weekly-digest",
                    int(run["evidence_window"]["days"]), scope=run["scope"],
                    range_start=run["evidence_window"]["start"],
                    range_end=run["evidence_window"]["end"], frozen_period=run["period"],
                )
            except DigestStageError as exc:
                evidence, cost_error = None, exc
            except StaleRunLeaseError:
                raise
            except Exception:
                logger.exception("Weekly cost section failed for run %s", run["run_id"])
                evidence = None
                cost_error = DigestStageError(
                    "upstream", "invalid_cost_evidence",
                    "Weekly cost evidence could not be read.",
                )
            sections, rendered = await _to_thread_with_lease(
                run, run_store, collect_weekly_sections, run, evidence,
                cost_error=cost_error,
            )
            if evidence is not None and sections["cost"]["status"] == "available":
                run["stage"] = "model"
                run_store.update(run)
                try:
                    executor = get_digest_executor(run["executor"])
                    narrative = await _to_thread_with_lease(
                        run, run_store, executor.analyze, evidence
                    )
                    title, summary = narrative.title, narrative.executive_summary
                    observations, refs = narrative.observations, narrative.evidence_refs
                    executor_name = executor.name
                except StaleRunLeaseError:
                    raise
                except Exception as exc:
                    if run["executor"] == "foundry":
                        if isinstance(exc, DigestStageError):
                            raise
                        raise DigestStageError("model", "haris_synthesis_failed", "Haris live narrative failed; no fallback report was published.") from None
                    # Narrative is optional; deterministic section evidence is
                    # preserved for explicit legacy offline execution only.
                    sections["model_narrative"] = {
                        "status": "unavailable", "reason": "model_analysis_failed",
                        "rendered": "unavailable:model_analysis_failed",
                        "requested_executor": run["executor"],
                    }
                    rendered += "\n\n## Model Narrative\nunavailable:model_analysis_failed"
                    title = "Weekly FinOps digest"
                    summary = "Deterministic evidence preserved; model narrative unavailable."
                    observations = []
                    refs = ["period", "days", "total_cost", "currency", "row_count"]
                    executor_name = "deterministic_sections"
            else:
                evidence = {
                    "insight_id": f"weekly-digest-{run['period']}",
                    "job_name": "weekly-digest", "period": run["period"],
                    "days": int(run["evidence_window"]["days"]),
                }
                title, summary = "Weekly FinOps digest", "Read-only section evidence is available."
                observations, refs, executor_name = [], [], "deterministic_sections"
            if run.get("insight_id"):
                evidence = {**evidence, "insight_id": run["insight_id"]}
            generated = [
                build_digest_insight(
                    evidence=evidence,
                    title=title, summary=summary, observations=observations,
                    evidence_refs=refs, executor=executor_name,
                    owner_id=run["ownerId"],
                    correlation_id=run["correlation_id"],
                    sections=sections, rendered_sections=rendered,
                )
            ]
            if run.get("report_version"):
                generated[0]["details"].update(
                    report_version=run["report_version"],
                    report_period=run["period"],
                    source_insight_id=run["source_insight_id"],
                    evidence_window=run["evidence_window"],
                    action_owner_id=run["action_owner_id"],
                    scope=run["scope"],
                )
        else:
            generated = await _to_thread_with_lease(
                run, run_store, JOBS[run["job_name"]]
            )
            for insight in generated:
                insight["ownerId"] = run["ownerId"]

        run["stage"] = "storage"
        run_store.update(run)
        insight_store = insight_store or get_insight_store()
        created: list[dict[str, Any]] = []
        for insight in generated:
            if run.get("independent_finops") and len(json.dumps(insight, ensure_ascii=True, allow_nan=False)) > 1_400_000:
                raise DigestStageError("storage", "digest_artifact_size_limit", "The validated report exceeded durable artifact size limits; no partial report was published.")
            if await asyncio.to_thread(insight_store.create, insight):
                created.append(insight)

        should_notify = bool(created) and not run.get("suppress_notifications")
        run.update(
            status="running" if should_notify else "completed",
            error=None,
            stage="notification" if should_notify else "completed",
            lease_expires_at=run.get("lease_expires_at") if should_notify else None,
            worker_id=run.get("worker_id") if should_notify else None,
            lease_token=run.get("lease_token"),
            result={
                "created_count": len(created),
                "message": (
                    "Digest persisted."
                    if created
                    else "An existing digest already covers this period."
                ),
                "insight_id": created[0]["id"] if created else generated[0]["id"],
            },
            notification_status=(
                "suppressed" if run.get("suppress_notifications")
                else "pending" if created else "not_needed"
            ),
            notification_payload=created if should_notify else [],
        )
        if run.get("independent_finops"):
            independent.record_attempt(run, "completed")
        run_store.update(run)
        if should_notify:
            try:
                await _notify(run, created, run_store)
            except Exception:
                logger.exception(
                    "Notification state update failed for run %s correlation_id=%s",
                    run["run_id"],
                    run["correlation_id"],
                )
    except StaleRunLeaseError:
        raise
    except DigestStageError as exc:
        await _record_failure(run, exc, run_store)
    except Exception:
        logger.exception(
            "Proactive run %s failed at stage %s correlation_id=%s",
            run["run_id"],
            run.get("stage"),
            run["correlation_id"],
        )
        stage = run.get("stage") or "worker"
        public = {
            "upstream": "Azure Cost Management data could not be read.",
            "storage": "The digest could not be persisted.",
            "notification": "The digest was saved, but notification delivery failed.",
        }.get(stage, "The digest worker could not complete this run.")
        await _record_failure(
            run,
            DigestStageError(stage, f"{stage}_failed", public, retryable=False),
            run_store,
        )
    finally:
        if collection_acquired:
            await asyncio.to_thread(run_store.collection_lease, run, "release")


async def _defer_scope_collection(run, run_store):
    """One scope-wide collection at a time, including durable server backoff."""
    now = datetime.now(timezone.utc)
    history = await asyncio.to_thread(run_store.history, run["ownerId"], "daily-cost-collection")
    blockers = []
    for other in history:
        backoff = other.get("scope_backoff_until")
        if backoff and datetime.fromisoformat(backoff) > now:
            blockers.append((datetime.fromisoformat(backoff), other))
    if not blockers:
        if await asyncio.to_thread(run_store.collection_lease, run, "acquire"):
            return False
        blockers.append((now + timedelta(seconds=2), run))
    until, blocker = max(blockers, key=lambda item: item[0])
    run.update(status="queued", stage="waiting_for_scope_cost", attempt=max(0, run["attempt"] - 1),
               available_at=until.isoformat(), lease_expires_at=None, worker_id=None,
               blocked_by_run_id=blocker["run_id"], error=blocker.get("error"),
               scope_wait_count=run.get("scope_wait_count", 0) + 1)
    if blocker.get("scope_backoff_until"):
        run["scope_backoff_until"] = blocker["scope_backoff_until"]
    run_store.update(run)
    return True


async def _produce_with_deadline(run, run_store):
    timeout = independent.setting("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", 600)
    run["production_deadline"] = (datetime.now(timezone.utc) + timedelta(seconds=timeout)).isoformat()
    task = asyncio.create_task(asyncio.to_thread(independent.produce, run, run_store))
    timed_out = False
    try:
        while not task.done():
            remaining = (datetime.fromisoformat(run["production_deadline"]) - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                timed_out = True
            await asyncio.wait({task}, timeout=min(LEASE_RENEW_SECONDS, max(0.01, remaining)) if not timed_out else LEASE_RENEW_SECONDS)
            if not task.done():
                await asyncio.to_thread(run_store.renew, run)
                if run.get("collection_token"):
                    await asyncio.to_thread(run_store.collection_lease, run, "renew")
        if timed_out:
            # A Python thread cannot be cancelled. Drain it under both leases;
            # produce checks its deadline before publishing persisted evidence.
            try:
                task.result()
            except Exception:
                logger.warning("Timed-out evidence thread drained run_id=%s", run["run_id"])
            raise TimeoutError
        return task.result()
    except asyncio.CancelledError:
        # Cancellation must not release the scope lock while the SDK call lives.
        while not task.done():
            await asyncio.wait({task}, timeout=LEASE_RENEW_SECONDS)
            if not task.done():
                await asyncio.to_thread(run_store.renew, run)
                if run.get("collection_token"):
                    await asyncio.to_thread(run_store.collection_lease, run, "renew")
        raise


async def _defer_inputs(run, run_store):
    """Release the parent lease so a single API worker can run its children."""
    now = datetime.now(timezone.utc)
    deadline = run.get("dependency_deadline")
    if deadline is None:
        deadline = (now + timedelta(seconds=independent.setting("HARIS_FINOPS_REFRESH_TIMEOUT_SECONDS", 900))).isoformat()
        run["dependency_deadline"] = deadline
    if now >= datetime.fromisoformat(deadline):
        run["dependencies_timed_out"] = True
        run_store.update(run)
        return False
    run.update(status="queued", stage="waiting_for_inputs", attempt=max(0, run["attempt"] - 1),
               available_at=(now + timedelta(seconds=2)).isoformat(), lease_expires_at=None,
               worker_id=None, dependency_wait_count=run.get("dependency_wait_count", 0) + 1)
    run_store.update(run)
    return True


async def _record_failure(run: dict[str, Any], exc: DigestStageError, run_store) -> None:
    retry = exc.retryable and int(run["attempt"]) < int(run["max_attempts"])
    attempt = int(run["attempt"])
    if exc.stage == "upstream":
        # Cost Management throttles per scope for tens of seconds; a 2-4s
        # durable backoff burns every attempt inside one throttle window.
        delay = min(_MAX_BACKOFF_SECONDS, 30 * 2 ** max(0, attempt - 1))
    else:
        delay = min(60, 2 ** attempt)
    server_wait = getattr(exc, "retry_after_seconds", None)
    if server_wait is not None:
        # Only our own backoff is capped; the server minimum is never shortened.
        delay = max(delay, server_wait + 1)
    error = {
        "code": exc.code,
        "message": exc.public_message,
        "retryable": exc.retryable,
    }
    try:
        available_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
    except OverflowError:
        retry = False
        available_at = datetime.now(timezone.utc)
        error = {
            "code": "retry_after_unschedulable",
            "message": "The upstream service asked to wait longer than can be scheduled; retry manually later.",
            "retryable": False,
        }
    run.update(
        status="queued" if retry else "failed",
        stage="queued" if retry else exc.stage,
        lease_expires_at=None,
        worker_id=None,
        available_at=available_at.isoformat(),
        error=error,
    )
    if run.get("independent_finops"):
        if run["job_name"] == "daily-cost-collection" and (exc.retryable or server_wait is not None):
            run["scope_backoff_until"] = available_at.isoformat()
        independent.record_attempt(run, "retry_scheduled" if retry else "failed")
    run_store.update(run)
    logger.warning(
        "Proactive run %s %s at %s correlation_id=%s code=%s retry_in=%s",
        run["run_id"],
        "will retry" if retry else "failed",
        exc.stage,
        run["correlation_id"],
        exc.code,
        f"{delay:.0f}s" if retry else "none",
    )


async def _to_thread_with_lease(run, run_store, function, *args, **kwargs):
    return await _await_with_lease(
        run,
        run_store,
        asyncio.to_thread(function, *args, **kwargs),
    )


async def _await_with_lease(run, run_store, awaitable):
    task = asyncio.create_task(awaitable)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=LEASE_RENEW_SECONDS)
            if task in done:
                return task.result()
            await asyncio.to_thread(run_store.renew, run)
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


async def _notify(run: dict[str, Any], insights: list[dict[str, Any]], run_store) -> None:
    if not notifications_enabled(
        run.get("action_owner_id") or run.get("requested_by"), run.get("tenant_id"),
        feature_tenant_id=run.get("feature_tenant_id", IDENTITY_TENANT_UNSET),
    ):
        run.update(status="completed", stage="completed", lease_expires_at=None, worker_id=None,
                   notification_status="suppressed", notification_error=None, notification_payload=[])
        run_store.update(run)
        return
    from services.notify.notifier import get_notifier

    try:
        notifier = get_notifier()
        pending_channels = run.get("notification_channels")
        if pending_channels and hasattr(notifier, "notify_channels"):
            operation = notifier.notify_channels(insights, pending_channels)
        else:
            operation = notifier.notify(insights)
        results = await _await_with_lease(run, run_store, operation)
        failed = [item for item in results if item.get("status") == "failed"]
        failed_channels = sorted(
            {str(item["channel"]) for item in failed if item.get("channel")}
        )
        run.update(
            status="completed",
            stage="completed",
            lease_expires_at=None,
            worker_id=None,
            notification_status="failed" if failed else "completed",
            notification_error=(
                "One or more notification channels failed." if failed else None
            ),
            notification_channels=failed_channels,
        )
        if run.get("result") is not None:
            run["result"]["notifications"] = results
    except Exception:
        logger.exception(
            "Notification failed for run %s correlation_id=%s",
            run["run_id"],
            run["correlation_id"],
        )
        run.update(
            status="completed",
            stage="completed",
            lease_expires_at=None,
            worker_id=None,
            notification_status="failed",
            notification_error="Notification delivery failed after the digest was persisted.",
            notification_channels=run.get("notification_channels") or [],
        )
    run_store.update(run)


def _worker_idle_max_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("HARIS_WORKER_IDLE_MAX_SECONDS", "30")))
    except ValueError:
        return 30.0


async def _worker_loop() -> None:
    worker_id = f"{socket.gethostname()}-{uuid.uuid4()}"
    store = get_job_run_store()
    idle_delay = 1.0
    while True:
        try:
            run = await asyncio.to_thread(store.claim_next, worker_id)
            if run is None:
                # Back off while idle: each poll is a cross-partition Cosmos query.
                await asyncio.sleep(idle_delay)
                idle_delay = min(idle_delay * 2, _worker_idle_max_seconds())
                continue
            idle_delay = 1.0
            await execute_claimed_run(run, run_store=store)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Durable proactive worker loop failed")
            await asyncio.sleep(2)


def _next_run(name: str, now: datetime) -> datetime:
    if name in {"daily-cost-collection", "daily-anomaly-scan"}:
        candidate = now.replace(hour=1 if name == "daily-cost-collection" else 2, minute=0, second=0, microsecond=0)
        return candidate if candidate > now else candidate + timedelta(days=1)
    if name in {"weekly-digest", "weekly-vm-rightsizing"}:
        days_until_monday = (7 - now.weekday()) % 7
        candidate = (now + timedelta(days=days_until_monday)).replace(
            hour=5 if name == "weekly-vm-rightsizing" else 6, minute=0, second=0, microsecond=0
        )
        return candidate if candidate > now else candidate + timedelta(days=7)
    next_month = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
    return next_month.replace(hour=7, minute=0, second=0, microsecond=0)


async def _scheduled_loop(name: str) -> None:
    while True:
        now = datetime.now(timezone.utc)
        await asyncio.sleep(max(0.0, (_next_run(name, now) - now).total_seconds()))
        try:
            run, created = await asyncio.to_thread(
                dispatch_job,
                name,
                tenant_id=os.getenv("DEFAULT_TENANT_ID", "default"),
                requested_by="scheduler",
            )
            logger.info(
                "Scheduled job %s %s run_id=%s",
                name,
                "queued" if created else "deduplicated",
                run["run_id"],
            )
        except Exception:
            logger.exception("Scheduled dispatch %s failed", name)


def start_job_worker() -> list[asyncio.Task]:
    if not jobs_enabled():
        return []
    validate_job_persistence()
    return [asyncio.create_task(_worker_loop(), name="haris-proactive-worker")]


def start_scheduler() -> list[asyncio.Task]:
    tasks: list[asyncio.Task] = []
    enabled = os.getenv("HARIS_SCHEDULER_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if enabled:
        validate_job_persistence()
        tasks.extend(
            asyncio.create_task(_scheduled_loop(name), name=f"haris-schedule-{name}")
            for name in JOB_NAMES
            if independent.enabled() or name not in {"daily-cost-collection", "weekly-vm-rightsizing"}
        )
        logger.info("Started calendar scheduler for proactive jobs")
    else:
        logger.info("Calendar scheduler disabled")
    from services.preflight_hub import verify as preflight_verify

    if preflight_verify.verify_enabled():
        from core.persistence_readiness import validate_app_persistence
        validate_app_persistence()
    if preflight_verify.verify_enabled():  # its own switch, independent of HARIS_SCHEDULER_ENABLED
        tasks.append(asyncio.create_task(preflight_verify.scheduled_loop(), name="haris-schedule-preflight-verify"))
        logger.info("Started daily Preflight verification")
    return tasks


async def stop_scheduler(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
