"""Required startup and job readiness, sharing factory metadata checks."""

import os

from core.persistence_policy import require_cosmos_store, select_backend, strict_persistence


def enabled(name):
    return os.getenv(name, "false").strip().lower() in {"true", "1", "yes", "on"}


def feature_configured(name):
    return os.getenv(name, "off").strip().lower() in {"preview", "public"}


def jobs_enabled():
    return enabled("HARIS_SCHEDULER_ENABLED") or (
        feature_configured("WEEKLY_INSIGHTS_MODE") and enabled("WEEKLY_INSIGHTS_GENERATION_ENABLED")
    )


def validate_job_persistence(store=None, insight_store=None):
    select_backend("HARIS_JOB_RUNS_BACKEND", default="file")
    select_backend("HARIS_INSIGHTS_BACKEND", default="file")
    if not strict_persistence():
        return
    from services.scheduler.insights import get_insight_store
    from services.scheduler.run_store import get_job_run_store

    require_cosmos_store(
        store if store is not None else get_job_run_store(), "HARIS_JOB_RUNS_BACKEND"
    )
    require_cosmos_store(
        insight_store if insight_store is not None else get_insight_store(),
        "HARIS_INSIGHTS_BACKEND",
    )


def validate_app_persistence():
    if not strict_persistence():
        return
    from services.mcp_server_store import get_mcp_server_store

    # Validate even disabled feature selectors without resolving their containers.
    for selector in (
        "MEMORY_BACKEND",
        "SESSION_STORE_BACKEND",
        "MCP_STORE_BACKEND",
        "SKILLS_BACKEND",
        "COST_BACKEND",
        "SKILL_EVAL_BACKEND",
        "ACTIONS_BACKEND",
        "HARIS_JOB_RUNS_BACKEND",
        "HARIS_INSIGHTS_BACKEND",
        "PREFLIGHT_BACKEND",
    ):
        select_backend(
            selector, fallback=None if selector == "ACTIONS_BACKEND" else "MEMORY_BACKEND"
        )
    from services.cost_store import get_cost_store
    from services.session_store import get_session_recorder
    from services.skill_store import get_skill_store

    get_cost_store()
    get_skill_store()
    get_session_recorder()
    get_mcp_server_store()
    if not enabled("MEMORY_STORE_DISABLE"):
        from services.memory_store import get_memory_store

        get_memory_store()
    if feature_configured("ACTION_CENTER_MODE") or feature_configured("SAVINGS_LEDGER_MODE"):
        from services.actions.store import get_action_store

        get_action_store()
    if jobs_enabled():
        validate_job_persistence()
    if feature_configured("PREFLIGHT_MODE") or enabled("PREFLIGHT_VERIFY_ENABLED"):
        from services.preflight_hub.store import get_preflight_store

        get_preflight_store()
        if enabled("PREFLIGHT_VERIFY_ENABLED"):
            from services.actions.store import get_action_store

            get_action_store()
