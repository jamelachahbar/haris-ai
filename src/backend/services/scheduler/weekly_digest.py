"""One-shot Container Apps Job entrypoint; never starts the API or action worker."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid

logger = logging.getLogger(__name__)


async def run_once(*, store=None, poll_seconds: float = 1.0, job_name: str = "weekly-digest") -> int:
    # Set before importing any services that cache execution configuration.
    os.environ["HARIS_ACTIONS_EXECUTE"] = "false"
    os.environ["HARIS_EXECUTION_IDENTITY"] = "managed_identity"
    os.environ["HARIS_SCHEDULER_ENABLED"] = "false"
    if job_name != "weekly-digest":
        os.environ["HARIS_INDEPENDENT_FINOPS_ENABLED"] = "true"
    from core.persistence_readiness import validate_job_persistence
    from services.scheduler.independent import setting
    from services.scheduler.run_store import get_job_run_store
    from services.scheduler.runner import dispatch_job, execute_claimed_run
    validate_job_persistence(store)
    store = store or get_job_run_store()
    tenant_id = (
        os.getenv("DEFAULT_TENANT_ID")
        or os.getenv("ENTRA_TENANT_ID")
        or os.getenv("AZURE_TENANT_ID")
        or "default"
    )
    run, _ = dispatch_job(
        job_name,
        tenant_id=tenant_id,
        requested_by="container-apps-job",
        retry_failed=True,
        store=store,
    )
    worker_id = f"{job_name}-{socket.gethostname()}-{uuid.uuid4()}"
    deadline = asyncio.get_running_loop().time() + setting("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", 600)
    while True:
        current = store.get(run["run_id"], run["ownerId"])
        if current is None:
            raise RuntimeError("The durable FinOps run disappeared.")
        if current["status"] == "completed":
            logger.info("%s %s completed (or already generated).", job_name, run["period"])
            return 0
        if current["status"] == "failed":
            logger.error("%s %s failed: %s", job_name, run["period"], current.get("error"))
            return 1
        if asyncio.get_running_loop().time() >= deadline:
            # Never shorten a persisted Retry-After or steal another replica's lease.
            logger.error("%s invocation timed out; durable run/backoff retained.", job_name)
            return 1
        claimed = store.claim_next(
            worker_id, run_id=run["run_id"], owner_id=run["ownerId"]
        )
        if claimed:
            await execute_claimed_run(claimed, run_store=store)
        else:
            # Another replica/API worker holds the fenced lease, or durable backoff
            # has not elapsed. Only process this invocation's run.
            await asyncio.sleep(poll_seconds)


def main(job_name: str = "weekly-digest") -> int:
    logging.basicConfig(level=logging.INFO)
    try:
        return asyncio.run(run_once() if job_name == "weekly-digest" else run_once(job_name=job_name))
    except Exception:
        logger.exception("%s job failed.", job_name)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
