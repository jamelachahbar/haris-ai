"""Agent-callable proposals. Only the human review API can publish them."""

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)


def _submit(propose: Callable[[], dict]) -> str:
    from services.skill_store import SkillOutcomeUnknown

    try:
        result = propose()
    except SkillOutcomeUnknown as exc:
        return str(exc)
    except Exception:
        logger.warning("Skill proposal service unavailable")
        return "Error proposing skill: skill service unavailable."
    return _message(result)


def propose_new_skill(
    skill_name: str,
    category: str,
    description: str,
    workflow_steps: str,
    examples: str,
    tags: str = "",
    reason: str = "",
) -> str:
    """Propose a new reusable workflow only on explicit user request.

    Never for routine cost questions. For a past workflow, find the chat with
    session_search and inspect its tool steps with session_scroll first. Use
    propose_skill_update if an existing skill fits. Omit private details.
    The draft is private until its owner explicitly shares it for review.
    This cannot activate a skill.

    Args:
        skill_name: Short kebab-case name for the skill.
        category: FinOps domain category such as cost-analysis.
        description: One sentence about the task and when to use this skill.
        workflow_steps: Pipe-separated steps including the actual tools used.
        examples: Pipe-separated example requests for this workflow.
        tags: Optional pipe-separated tags.
        reason: Why this workflow should be shared with the team.
    """
    from services.skill_factory import get_skill_factory

    steps = [step.strip() for step in workflow_steps.split("|") if step.strip()]
    if not steps:
        return "Error: workflow_steps must contain at least one step."
    if not skill_name or not category or not description:
        return "Error: skill_name, category, and description are required."
    return _submit(lambda: get_skill_factory().propose_skill(
        skill_name=skill_name,
        category=category,
        description=description,
        workflow_steps=steps,
        examples=[example.strip() for example in examples.split("|") if example.strip()],
        tags=[tag.strip() for tag in tags.split("|") if tag.strip()],
        reason=reason,
    ))


def propose_skill_update(skill_name: str, change: str, reason: str) -> str:
    """Propose a correction to a shared skill for human review, never activate it.

    Use for a user correction to reusable guidance or an explicit skill update
    request, not routine questions. The draft is private until its owner shares it.
    Omit customer details, identifiers and secrets.

    Args:
        skill_name: Existing skill's exact name.
        change: What to correct in the reusable workflow.
        reason: Why the correction is needed.
    """
    from services.skill_factory import get_skill_factory

    return _submit(lambda: get_skill_factory().propose_skill_update(
        skill_name=skill_name, change=change, reason=reason,
    ))


def _message(result: dict) -> str:
    if result.get("success"):
        authored_by = result.get("authored_by", "unknown")
        return (
            f"Skill '{result['skill_name']}' proposed successfully (authored by {authored_by}). "
            "Review and explicitly share your private draft for human approval."
        )
    return f"Failed to propose skill: {result.get('error', 'unknown error')}"