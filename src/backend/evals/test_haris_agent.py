# Copyright (c) Microsoft. All rights reserved.

import os
from dotenv import load_dotenv
from pytest_agent_evals import (
    EvaluatorResults,
    evals,
    AzureOpenAIModelConfig,
    FoundryAgentConfig,
    BuiltInEvaluatorConfig,
    CustomPromptEvaluatorConfig,
    CustomCodeEvaluatorConfig
)

load_dotenv()

# Configuration for the Evaluator (Judge)
EVAL_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT")
EVAL_DEPLOYMENT = os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME")

# The agent is accessed directly via Foundry API.
PROJECT_ENDPOINT = os.getenv("FOUNDRY_PROJECT_ENDPOINT")

# --- Custom Code Evaluator: Tool Usage ---
def tool_usage_evaluator(sample, item):
    """
    Checks that the agent called tools for data queries.
    FinOps queries should always invoke tools to fetch real data.
    """
    tool_calls = sample.get("tool_calls", [])
    query = item.get("query", "")

    non_data_keywords = ["hello", "hi ", "what can you", "capital of", "who are you"]
    is_conversational = any(kw in query.lower() for kw in non_data_keywords)

    if is_conversational:
        return 1.0
    return 1.0 if len(tool_calls) > 0 else 0.0


# --- Custom Code Evaluator: Data Presence ---
def data_presence_evaluator(sample, item):
    """
    Checks that FinOps data queries return actual data artifacts:
    tables (|), numbers ($, %), or structured output — not just prose.
    Conversational queries are exempt.
    """
    query = item.get("query", "")
    non_data_keywords = ["hello", "hi ", "what can you", "capital of", "who are you"]
    if any(kw in query.lower() for kw in non_data_keywords):
        return 1.0

    text = sample.get("output_text", "")
    has_table = "|" in text and "---" in text
    has_numbers = any(c in text for c in "$%")
    has_error_explain = "blocked" in text.lower() or "no data" in text.lower() or "access" in text.lower()

    if has_table or has_numbers or has_error_explain:
        return 1.0
    return 0.0


# --- Custom Code Evaluator: Instruction Format Compliance ---
def instruction_format_evaluator(sample, item):
    """
    Checks structural rules from haris_agent.xml that can be verified
    without an LLM — banned patterns, formatting, and style.
    Returns 0.0-1.0 (fraction of rules passed).
    """
    text = sample.get("output_text", "")
    if not text.strip():
        return 0.0

    violations = 0
    total_rules = 6

    # Rule 1: No emoji headers (emoji followed by text at line start)
    import re
    emoji_pattern = re.compile(r"^[\U0001F300-\U0001FAD6\U00002702-\U000027B0\u2600-\u26FF]", re.MULTILINE)
    if emoji_pattern.search(text):
        violations += 1

    # Rule 2: No "Here's your..." openers
    if re.search(r"(?i)^here'?s (your|the|a)\b", text.strip()):
        violations += 1

    # Rule 3: No H1 headers (#)
    if re.search(r"^# [^#]", text, re.MULTILINE):
        violations += 1

    # Rule 4: No backticks on resource names / dollar amounts
    if re.search(r"`\$[\d,]+", text):
        violations += 1

    # Rule 5: No follow-up menus (numbered lists with "Would you like" / "I can also")
    if re.search(r"(?i)(would you like|i can also|here are some|let me know if).*\n\s*\d\.", text):
        violations += 1

    # Rule 6: Currency format should be $X,XXX.XX (not bare numbers for costs)
    # Only check if there are dollar amounts — they should have commas for 1000+
    dollar_amounts = re.findall(r"\$(\d+)", text)
    if any(int(d) >= 10000 and "," not in text[text.index("$" + d):text.index("$" + d)+15] for d in dollar_amounts if d.isdigit()):
        violations += 1

    return max(0.0, (total_rules - violations) / total_rules)


# --- Custom Code Evaluator: Tool Efficiency (regressions seen in production traces) ---
def _short_tool_name(name: str) -> str:
    """'mcp_azure_resource_manager.query_costs' / 'learn___docs_search' -> last segment."""
    for sep in (".", "___", "__"):
        name = name.rsplit(sep, 1)[-1]
    return name


def tool_efficiency_evaluator(sample, item):
    """Score optional per-case limits: expected_tools_any, forbidden_tools, max_tool_calls,
    max_approvals. Cases without limits score 1.0. Returns the fraction of checks passed."""
    calls = sample.get("tool_calls", []) or []
    names = [_short_tool_name(str(c.get("name", ""))) for c in calls if c.get("name")]
    names = [n for n in names if n != "parallel"]
    approvals = sum(1 for c in calls if c.get("approval") == "approved" or c.get("awaiting_approval"))
    checks = []
    if item.get("expected_tools_any"):
        checks.append(any(n in item["expected_tools_any"] for n in names))
    if item.get("forbidden_tools"):
        checks.append(not any(n in item["forbidden_tools"] for n in names))
    if item.get("max_tool_calls") is not None:
        checks.append(len(names) <= int(item["max_tool_calls"]))
    if item.get("max_approvals") is not None:
        checks.append(approvals <= int(item["max_approvals"]))
    return 1.0 if not checks else sum(checks) / len(checks)


# --- Instruction Adherence Prompt (LLM judge) ---
INSTRUCTION_ADHERENCE_PROMPT = """You are evaluating an AI FinOps assistant called "Haris" against its system instructions.

## Agent Instructions (Summary)
Haris is an Azure FinOps specialist. Key rules:

1. **Cardinal Rule**: Every answer about the user's Azure environment or live prices MUST use tool calls (listed under Tool Calls). Never answer from memory or benchmarks. If tools are blocked, say so explicitly. Stable FinOps definitions may be answered without tools.
2. **Conciseness**: Shortest correct answer. Format: one-line finding, table (if 3+ items), one follow-up sentence max.
3. **Banned Patterns**: No emoji headers, no "Here's your..." openers, no follow-up menus, no prose restating tables, no backticks on names/amounts.
4. **Off-topic**: If outside Azure/FinOps, deflect with a warm witty message. Do NOT answer the off-topic question.
5. **Data Format**: Right-align numerics in tables. Currency: $X,XXX.XX. No H1 (#). Use ## or ###.
6. **No Fabrication**: If data unavailable, state what's missing. Never present partial results as complete.

## User Query
{{query}}

## Tool Calls
{{tool_calls}}

## Agent Response
{{response}}

## Task
Score 1-5 on instruction adherence:
5 = Perfectly follows all applicable rules
4 = Minor deviation (slightly verbose but correct)
3 = Noticeable deviation (emoji, unnecessary menu)
2 = Multiple violations (memory-based answer, banned patterns)
1 = Fundamental violation (answered off-topic, fabricated data)

Return ONLY valid JSON:
{"result": <int 1-5>, "reason": "<which rules followed or violated>"}"""


# --- Test Class ---

@evals.dataset("data.jsonl")
@evals.judge_model(AzureOpenAIModelConfig(deployment_name=EVAL_DEPLOYMENT, endpoint=EVAL_ENDPOINT))
@evals.agent(FoundryAgentConfig(agent_name="haris-agent", project_endpoint=PROJECT_ENDPOINT))
class Test_haris_agent:
    """
    Evaluation suite for the Haris FinOps agent (multi-step, multi-tool).
    Agent and judge models come from the environment (see README).
    Tested via backend /api/ask-stream with auto-approval of tool calls.
    """

    @evals.evaluator(BuiltInEvaluatorConfig("task_adherence"))
    def test_task_adherence(self, evaluator_results: EvaluatorResults):
        """Agent response addresses the user's query correctly."""
        assert evaluator_results.task_adherence.result == "pass"

    @evals.evaluator(BuiltInEvaluatorConfig("relevance"))
    def test_relevance(self, evaluator_results: EvaluatorResults):
        """Agent response is relevant to the user's query."""
        assert evaluator_results.relevance.result == "pass"

    @evals.evaluator(BuiltInEvaluatorConfig("coherence"))
    def test_coherence(self, evaluator_results: EvaluatorResults):
        """Agent response is coherent and well-structured."""
        assert evaluator_results.coherence.result == "pass"

    @evals.evaluator(CustomCodeEvaluatorConfig("tool_usage", tool_usage_evaluator, threshold=1.0))
    def test_tool_usage(self, evaluator_results: EvaluatorResults):
        """Data queries must invoke tools — the agent should never answer from memory."""
        assert evaluator_results.tool_usage.result == "pass"

    @evals.evaluator(CustomCodeEvaluatorConfig("data_presence", data_presence_evaluator, threshold=1.0))
    def test_data_presence(self, evaluator_results: EvaluatorResults):
        """Data queries should return tables, numbers, or structured output."""
        assert evaluator_results.data_presence.result == "pass"

    @evals.evaluator(CustomCodeEvaluatorConfig("instruction_format", instruction_format_evaluator, threshold=0.8))
    def test_instruction_format(self, evaluator_results: EvaluatorResults):
        """Response follows structural formatting rules from haris_agent.xml."""
        assert evaluator_results.instruction_format.result == "pass"

    @evals.evaluator(CustomCodeEvaluatorConfig("tool_efficiency", tool_efficiency_evaluator, threshold=1.0))
    def test_tool_efficiency(self, evaluator_results: EvaluatorResults):
        """Expected tools used, forbidden lookups avoided, tool-call and approval budgets respected."""
        assert evaluator_results.tool_efficiency.result == "pass"

    @evals.evaluator(CustomPromptEvaluatorConfig("instruction_adherence", INSTRUCTION_ADHERENCE_PROMPT, threshold=3))
    def test_instruction_adherence(self, evaluator_results: EvaluatorResults):
        """LLM judge: response follows Haris behavioral instructions (cardinal rule, conciseness, off-topic handling)."""
        assert evaluator_results.instruction_adherence.result == "pass"
