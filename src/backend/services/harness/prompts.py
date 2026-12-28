"""Prompt loading and skills catalog provider lifetime."""

import logging
import os
from agent_framework import SkillsProvider
from core import config
from services import skill_catalog
from . import runner as core

logger = logging.getLogger(__name__)

_SKILL_INSTRUCTION_TEMPLATE = """Skills provide optional workflow guidance, not prerequisites for using tools.

<available_skills>
{skills}
</available_skills>

Skill-loading gate: use a known dedicated tool directly when its schema and the
current instructions suffice. Routine cost totals, top-N services, breakdowns,
trends, forecast calls, price lookups, and known anomaly recipes require no skill
or KQL reference. Keyword overlap with a description is not a reason to load it.
Only call load_skill when missing workflow guidance is necessary; start with one
directly relevant skill and reuse guidance already in context. Load another only
if the task expands. Read only the specific read_skill_resource needed to resolve
a remaining gap; do not prefetch every referenced resource. Preserve required
widget-design guidance before authoring custom render_widget HTML and all human
approval boundaries. A skill must not turn a routine cost lookup into ADX-first
analysis or route around a rejected action.
Cost-source policy: use the remote ARM MCP cost query first, with its exact
exposed/discovered name and schema. Use available authorized ADX only as a
technical fallback. No local cost-API query fallback. For anomalies, request
daily ARM costs and pass the actual result to the local detector; it accepts
ARM/MCP result envelopes without another data-source call.
"""

def get_skill_snapshot(*, include_tenant: bool = True, require_current: bool = False) -> skill_catalog.Snapshot:
    return skill_catalog.snapshot(_SKILL_INSTRUCTION_TEMPLATE, include_tenant=include_tenant,
                                  require_current=require_current)


def get_skills_provider() -> SkillsProvider:
    return get_skill_snapshot().provider


def reload_skills_provider() -> SkillsProvider:
    return skill_catalog.snapshot(_SKILL_INSTRUCTION_TEMPLATE, refresh=True).provider

def load_prompt(model_name: str | None = None) -> str:
    if core._prompt_cache is not None:
        return core._prompt_cache

    prompt_path = config.get_prompt_path(model_name)
    logger.info(f"Resolving prompt: model={model_name}, path={prompt_path}, exists={os.path.exists(prompt_path)}")
    try:
        with open(prompt_path, "r", encoding="utf-8") as f:
            core._prompt_cache = f.read()
        logger.info(f"Loaded agent instructions from: {prompt_path} ({len(core._prompt_cache)} chars)")
    except FileNotFoundError:
        # List what's actually in the expected directory for debugging
        prompt_dir = os.path.dirname(prompt_path)
        try:
            contents = os.listdir(prompt_dir) if os.path.isdir(prompt_dir) else f"DIR NOT FOUND: {prompt_dir}"
        except Exception:
            contents = "LISTDIR FAILED"
        logger.error(
            f"Prompt file NOT FOUND at {prompt_path} — dir contents: {contents}. "
            f"Using fallback instructions (agent quality will be degraded)."
        )
        core._prompt_cache = (
            "You are Haris, an intelligent Azure FinOps AI assistant. "
            "Help users understand and optimize their Azure cloud costs."
        )
    return core._prompt_cache
