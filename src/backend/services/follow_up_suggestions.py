import json
import logging
from typing import Literal, TypedDict
from models.sse_contract import FollowUps, encode_sse

logger = logging.getLogger(__name__)

SuggestionCategory = Literal[
    "deepen_analysis",
    "explain_evidence",
    "generate_artifact",
    "take_next_action",
]


class FollowUpSuggestion(TypedDict):
    title: str
    message: str
    category: SuggestionCategory


# ---------------------------------------------------------------------------
# LLM-based suggestion generator
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You generate 2-3 follow-up prompts for an Azure FinOps AI assistant conversation.

Output ONLY valid JSON in this exact shape - nothing else:
{"suggestions":[{"title":"up to 4 word label","message":"one sentence prompt","category":"<cat>"}]}

Categories:
- deepen_analysis   - drill deeper into the data from a new angle
- explain_evidence  - ask for the reasoning or evidence behind the conclusion
- take_next_action  - apply a recommendation or run a remediation
- generate_artifact - produce a script, export, report, or presentation

Rules:
- Max 3 suggestions, min 1.
- title: up to 4 words, title-case, no punctuation.
- message: one imperative sentence starting with a verb, specific to what was discussed.
- If the assistant response was purely conceptual/educational (no data, no numbers, \
no tables, no tool results), return {"suggestions":[]}.
- Never use vague phrases like "tell me more" or "show me everything".
"""

_VALID_CATEGORIES = {"deepen_analysis", "explain_evidence", "generate_artifact", "take_next_action"}


def _llm_build_suggestions(
    user_input: str,
    assistant_text: str,
    had_chart: bool,
    had_mcp_ui: bool,
) -> list[FollowUpSuggestion] | None:
    """Call the LLM for context-aware suggestions. Returns None on any failure."""
    try:
        from openai import OpenAI
        from azure.identity import get_bearer_token_provider
        from utils.cached_clients import get_azure_credential
        import core.config as config
    except ImportError as exc:
        logger.debug("follow_up_suggestions: missing import, skipping LLM call: %s", exc)
        return None

    endpoint = config.AZURE_OPENAI_ENDPOINT
    deployment = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME
    if not endpoint or not deployment:
        logger.debug("follow_up_suggestions: AZURE_OPENAI_ENDPOINT or deployment not set, skipping LLM")
        return None

    try:
        credential = get_azure_credential()
        token_provider = get_bearer_token_provider(
            credential, "https://ai.azure.com/.default"
        )
        client = OpenAI(
            base_url=f"{endpoint.rstrip('/')}/openai/v1/",
            api_key=token_provider,
            timeout=6.0,
            max_retries=0,
        )
    except Exception as exc:
        logger.warning("follow_up_suggestions: failed to build OpenAI client: %s", exc)
        return None

    signals = []
    if had_chart:
        signals.append("a chart was rendered")
    if had_mcp_ui:
        signals.append("an interactive UI panel was shown")

    user_msg = (
        f"User asked: {user_input[:400]}\n\n"
        f"Assistant said: {assistant_text[:700]}"
    )
    if signals:
        user_msg += f"\n\nAdditional context: {', '.join(signals)}."

    payload = {
        "model": deployment,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "response_format": {"type": "json_object"},
    }
    if config.supports_sampling(deployment):
        payload["temperature"] = 0

    # Some reasoning-model deployments reject max_tokens and require
    # max_completion_tokens. Try the newer parameter first, then fallback.
    try:
        response = client.chat.completions.create(
            **payload,
            max_completion_tokens=200,
        )
    except Exception as exc:
        msg = str(exc).lower()
        if "max_completion_tokens" not in msg and "unsupported parameter" not in msg:
            logger.warning("follow_up_suggestions: LLM call failed: %s", exc)
            return None
        try:
            response = client.chat.completions.create(
                **payload,
                max_tokens=200,
            )
        except Exception as exc2:
            logger.warning("follow_up_suggestions: LLM call failed: %s", exc2)
            return None

    raw = (response.choices[0].message.content or "").strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("follow_up_suggestions: LLM returned invalid JSON: %s", raw[:200])
        return None

    items = parsed.get("suggestions")
    if not isinstance(items, list):
        return []

    result: list[FollowUpSuggestion] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        message = str(item.get("message", "")).strip()
        category = str(item.get("category", "")).strip()
        if not title or not message:
            continue
        if category not in _VALID_CATEGORIES:
            category = "deepen_analysis"
        key = message.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append({"title": title, "message": message, "category": category})  # type: ignore[arg-type]
        if len(result) == 3:
            break

    return result


# ---------------------------------------------------------------------------
# Rule-based fallback (used when LLM is unavailable or errors)
# ---------------------------------------------------------------------------

_COST_TERMS = (
    "cost",
    "spend",
    "bill",
    "budget",
    "savings",
    "reservation",
    "reserved",
    "finops",
)
_ANOMALY_TERMS = (
    "anomaly",
    "anomalies",
    "spike",
    "outlier",
    "unexpected",
    "unusual",
)
_RIGHTSIZING_TERMS = (
    "rightsize",
    "right-size",
    "rightsizing",
    "resize",
    "downsizing",
    "vm",
    "virtual machine",
)
_ARTIFACT_TERMS = (
    "recommend",
    "recommendation",
    "remed",
    "next action",
    "script",
    "export",
    "report",
    "presentation",
    "plan",
)
_PARTIAL_RESULT_MARKERS = (
    "i couldn't",
    "i could not",
    "i wasn't able",
    "i was not able",
    "unable to",
    "not enough",
    "missing",
    "not available",
    "need more",
    "need the",
    "if you share",
    "if you upload",
    "please upload",
    "please share",
    "narrow the scope",
    "try again",
)
_ERROR_MARKERS = (
    "error:",
    "internal error",
    "timed out",
    "server is currently unavailable",
    "unable to reach the server",
)


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(term in text for term in terms)


def _is_partial_result(text: str) -> bool:
    return _contains_any(text, _PARTIAL_RESULT_MARKERS)


def _is_error_result(text: str) -> bool:
    stripped = text.strip().lower()
    return stripped.startswith("❌") or _contains_any(stripped, _ERROR_MARKERS)


def _add_suggestion(
    suggestions: list[FollowUpSuggestion],
    *,
    title: str,
    message: str,
    category: SuggestionCategory,
) -> None:
    normalized_message = message.strip().lower()
    if not normalized_message:
        return
    if any(existing["message"].strip().lower() == normalized_message for existing in suggestions):
        return
    suggestions.append(
        {
            "title": title,
            "message": message,
            "category": category,
        }
    )


def _rule_based_build(
    *,
    user_input: str,
    assistant_text: str,
    had_chart: bool = False,
    had_mcp_ui: bool = False,
    partial_result: bool | None = None,
) -> list[FollowUpSuggestion]:
    user_input = user_input.strip()
    assistant_text = assistant_text.strip()
    if not user_input and not assistant_text:
        return []

    combined = f"{user_input}\n{assistant_text}".lower()
    partial = _is_partial_result(combined) if partial_result is None else partial_result
    errored = _is_error_result(assistant_text)
    is_cost = _contains_any(combined, _COST_TERMS)
    is_anomaly = _contains_any(combined, _ANOMALY_TERMS)
    is_rightsizing = _contains_any(combined, _RIGHTSIZING_TERMS)
    mentions_artifact = _contains_any(combined, _ARTIFACT_TERMS)

    suggestions: list[FollowUpSuggestion] = []

    if partial:
        if is_anomaly:
            _add_suggestion(
                suggestions,
                title="Narrow the anomaly scope",
                message="Retry this anomaly investigation for a specific subscription, service, or date range.",
                category="take_next_action",
            )
        elif is_cost or is_rightsizing:
            _add_suggestion(
                suggestions,
                title="Focus the analysis",
                message="Retry this analysis for a specific subscription, resource group, or time window.",
                category="take_next_action",
            )
        else:
            _add_suggestion(
                suggestions,
                title="Refine the request",
                message="Retry with a narrower scope so I can gather the missing evidence.",
                category="take_next_action",
            )

        _add_suggestion(
            suggestions,
            title="Show missing evidence",
            message="Tell me exactly which evidence or data source is still missing for this analysis.",
            category="explain_evidence",
        )

    if errored and not suggestions:
        _add_suggestion(
            suggestions,
            title="Retry with scope",
            message="Retry this request with a narrower scope and show which data source failed.",
            category="take_next_action",
        )

    if is_anomaly:
        if had_chart or had_mcp_ui:
            _add_suggestion(
                suggestions,
                title="Explain the anomaly",
                message="Explain the main driver in this anomaly result and quantify its impact.",
                category="explain_evidence",
            )
        _add_suggestion(
            suggestions,
            title="Correlate changes",
            message="Correlate this anomaly with recent deployments, scaling, tag, or policy changes.",
            category="deepen_analysis",
        )

    if is_cost and not is_anomaly:
        _add_suggestion(
            suggestions,
            title="Break down the driver",
            message="Break this down by subscription or resource group to isolate the main cost driver.",
            category="deepen_analysis",
        )
        if had_chart or had_mcp_ui:
            _add_suggestion(
                suggestions,
                title="Explain the evidence",
                message="Explain the main cost drivers shown here and quantify their impact.",
                category="explain_evidence",
            )

    if is_rightsizing:
        _add_suggestion(
            suggestions,
            title="Check commitments",
            message="Check commitment coverage before applying any VM resize recommendations.",
            category="explain_evidence",
        )

    if (is_cost or is_rightsizing or mentions_artifact) and not partial and not errored:
        _add_suggestion(
            suggestions,
            title="Generate a script",
            message="Generate a PowerShell or Azure CLI script for the recommended next actions.",
            category="generate_artifact",
        )

    if not suggestions and (had_chart or had_mcp_ui) and not errored:
        _add_suggestion(
            suggestions,
            title="Explain this result",
            message="Explain the main driver in this result and what I should investigate next.",
            category="explain_evidence",
        )

    if not suggestions and not errored and assistant_text:
        _add_suggestion(
            suggestions,
            title="Show the evidence",
            message="Show the evidence behind this conclusion and the next best step.",
            category="explain_evidence",
        )

    return suggestions[:3]


# ---------------------------------------------------------------------------
# Public entry point — LLM first, rule-based fallback
# ---------------------------------------------------------------------------

def build_follow_up_suggestions(
    *,
    user_input: str,
    assistant_text: str,
    had_chart: bool = False,
    had_mcp_ui: bool = False,
    partial_result: bool | None = None,
) -> list[FollowUpSuggestion]:
    """Generate context-aware follow-up suggestions.

    Tries an LLM call first (fast, low-token, JSON-mode).
    Falls back to the rule-based engine if the LLM is unavailable or errors.
    """
    result = _llm_build_suggestions(user_input, assistant_text, had_chart, had_mcp_ui)
    if result is not None:
        return result

    logger.debug("follow_up_suggestions: using rule-based fallback")
    return _rule_based_build(
        user_input=user_input,
        assistant_text=assistant_text,
        had_chart=had_chart,
        had_mcp_ui=had_mcp_ui,
        partial_result=partial_result,
    )


def format_follow_up_suggestions_sse(
    suggestions: list[FollowUpSuggestion],
    *,
    agent: str = "Haris",
) -> str:
    payload = {
        "type": "follow_up_suggestions",
        "suggestions": suggestions,
    }
    return encode_sse(FollowUps(agent=agent, content=json.dumps(payload)))
