from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter

pytestmark = pytest.mark.usefixtures("enabled_finops_features")

from models.sse_contract import SseEvent
from services import prompt_execution
from services.owner_context import current_owner_id, current_tenant_id
from services.scheduler import runner, synthesis
from services.scheduler.digest_executor import DigestStageError, FoundryDigestExecutor
from tests.unit.test_independent_finops import setup, dispatch, execute

pytestmark = pytest.mark.usefixtures("enabled_finops_features")


def collected_sections(setup):
    from services.scheduler import independent
    for name in independent.PRODUCERS:
        execute(setup, dispatch(setup, name))
    run = dispatch(setup, "weekly-digest")
    _, sections, _ = independent.compose(run, setup.store)
    return run, sections


def response_and_outputs(run, sections):
    snapshot = synthesis.evidence_snapshot(run, sections)
    choices = synthesis.narrative_choices(snapshot)
    response = {"schema_version": "1.0", "prompt_version": synthesis.PROMPT_VERSION,
                "executive_summary": choices["executive_summary"][0],
                "sections": {key: items[0] for key, items in choices["sections"].items()},
                "evidence_refs": [f"sections.{name}" for name in synthesis.SECTION_KEYS.values()]}
    outputs = [{"call_id": f"call-{name}", "tool_name": "read_persisted_finops_evidence",
                "invocation": "context_read",
                "arguments": {"section": name}, "result": copy.deepcopy(section)}
               for name, section in snapshot.items()]
    return response, outputs


def actual_tool_outputs(kwargs):
    return copy.deepcopy(kwargs["context_outputs"])


@pytest.mark.parametrize("body_fails", [False, True])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_read_only_agent_closes_client_without_masking_request_failure(body_fails, cleanup_fails):
    closed = []
    async def close():
        closed.append(True)
        if cleanup_fails:
            raise RuntimeError("cleanup failed")
    agent = SimpleNamespace(client=SimpleNamespace(_close_client_if_needed=close))
    harness = SimpleNamespace(_create_agent=lambda tools, evidence_only: agent)
    async def request():
        async with prompt_execution._read_only_agent(harness) as selected:
            assert selected is agent
            if body_fails:
                raise ValueError("request failed")
    if body_fails:
        with pytest.raises(ValueError, match="request failed"):
            asyncio.run(request())
    else:
        asyncio.run(request())
    assert closed == [True]


def test_explicit_offline_synthesis_is_validated_and_chat_compatible(setup):
    run, sections = collected_sections(setup)
    artifact = asyncio.run(synthesis.synthesize(run, sections))
    assert artifact.executor == "demo" and artifact.status == "validated"
    assert artifact.trace["adapter"] == "explicit-offline-demo"
    assert artifact.tool_outputs == []  # never claim simulated tools were actually called
    assert "## Executive Summary" in artifact.final_response
    for label in ("Spend", "Savings", "Cost Review", "Rightsizing", "Anomalies"):
        assert f"## {label}" in artifact.final_response
    assert "qualified observed monthly run-rate delta" in artifact.final_response
    assert "not invoice-reconciled savings or proof of causation" in artifact.final_response
    assert "700.00 USD" in artifact.final_response
    assert artifact.provenance["numeric_source"] == "deterministic_persisted_evidence"
    for event in artifact.events:
        TypeAdapter(SseEvent).validate_python(event)


@pytest.mark.parametrize("failure,code", [
    (DigestStageError("model", "invalid_structured_output", "Unsupported model response."), "invalid_structured_output"),
    (ValueError("BearerSecretToken123"), "haris_synthesis_failed"),
])
def test_legacy_live_executor_malformed_output_also_fails_closed(setup, monkeypatch, failure, code):
    monkeypatch.delenv("HARIS_INDEPENDENT_FINOPS_ENABLED")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "foundry")
    run = dispatch(setup, "weekly-digest")
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: {"insight_id": f"weekly-digest-{run['period']}", "job_name": "weekly-digest",
                       "period": run["period"], "days": 7, "total_cost": 700, "currency": "USD", "row_count": 7})
    class Malformed:
        name = "foundry"
        def analyze(self, evidence):
            raise failure
    monkeypatch.setattr(runner, "get_digest_executor", lambda mode: Malformed())
    failed = execute(setup, run)
    assert failed["status"] == "failed" and failed["error"]["code"] == code
    assert "BearerSecretToken123" not in json.dumps(failed)
    assert setup.inbox.list(owner_id=run["ownerId"]) == []


def test_live_synthesis_reuses_prompt_adapter_reads_exact_owner_bound_evidence(setup):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, outputs = response_and_outputs(run, sections)
    calls = []
    async def adapter(prompt, **kwargs):
        calls.append((prompt, kwargs))
        assert kwargs["owner_id"] == run["ownerId"] and kwargs["tenant_id"] == run["tenant_id"]
        assert "tools" not in kwargs
        assert kwargs["context_outputs"] == [dict(output, call_id=f"context-{output['arguments']['section']}") for output in outputs]
        return prompt_execution.PromptCapture(response_text=json.dumps(response), tool_outputs=actual_tool_outputs(kwargs),
                                             trace={"adapter": "haris-live-prompt", "agent": "Haris", "session_id": kwargs["session_id"]})
    artifact = asyncio.run(synthesis.synthesize(run, sections, adapter=adapter))
    assert len(calls) == 1 and artifact.executor == "haris-live"
    assert len(artifact.tool_outputs) == 5
    assert artifact.response_text == json.dumps(response)
    assert artifact.provenance["scope"] == run["scope"]
    assert synthesis.PROMPT_VERSION in calls[0][0]
    assert "No actions" in artifact.final_response
    assert "raw_data" not in calls[0][0] and "change_evidence" not in calls[0][0]


def test_live_synthesis_accepts_original_interpretation_with_authoritative_fact_references(setup):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, outputs = response_and_outputs(run, sections)
    path = "sections.cost.data.total_cost"
    response["executive_summary"] = (
        f"Recorded spend is {{{{fact:{path}}}}} USD. Prioritize the compute service review "
        "before considering commitments: validate workload stability and confirm that eligible "
        "proposals remain estimates rather than realized savings."
    )
    response["sections"]["rightsizing"] = (
        "Review Advisor candidates against application requirements before changing capacity. "
        "Start with a read-only inventory review; unavailable utilization is not evidence of low usage."
    )
    response["fact_refs"] = [path]

    async def adapter(*args, **kwargs):
        assert "Select an executive_summary" not in args[0]
        return prompt_execution.PromptCapture(
            response_text=json.dumps(response), tool_outputs=actual_tool_outputs(kwargs)
        )

    artifact = asyncio.run(synthesis.synthesize(run, sections, adapter=adapter))
    assert "Recorded spend is 700.00 USD" in artifact.final_response
    assert "validate workload stability" in artifact.executive_summary
    assert "application requirements" in artifact.sections.rightsizing
    assert "{{fact:" not in artifact.final_response


def test_synthesis_rejects_cross_section_or_undeclared_numeric_fact(setup):
    run, sections = collected_sections(setup)
    response, _ = response_and_outputs(run, sections)
    snapshot = synthesis.evidence_snapshot(run, sections)
    choices = synthesis.narrative_choices(snapshot)
    response["sections"]["savings"] = "{{fact:sections.cost.data.total_cost}} USD saved."
    response["fact_refs"] = ["sections.cost.data.total_cost"]
    with pytest.raises(DigestStageError, match="malformed or unsupported"):
        synthesis.validate_response(json.dumps(response), snapshot, choices)


@pytest.mark.parametrize("corrupt", ["summary_number", "savings_realized", "missing_section", "extra_field", "wrong_ref", "duplicate_ref", "wrong_version", "nonjson"])
def test_unsupported_or_malformed_response_never_publishes_success(setup, monkeypatch, corrupt):
    run, sections = collected_sections(setup)
    # Requeue the existing original run with the live executor before its first claim.
    run["executor"] = "foundry"
    setup.store.update(run)
    response, outputs = response_and_outputs(run, sections)
    if corrupt == "summary_number":
        response["executive_summary"] = "Spend was 999999 USD and we saved 100%."
    elif corrupt == "savings_realized":
        response["sections"]["savings"] = "All proposed savings are realized; execute rightsizing immediately."
    elif corrupt == "missing_section":
        del response["sections"]["anomalies"]
    elif corrupt == "extra_field":
        response["action_execution"] = True
    elif corrupt == "wrong_ref":
        response["evidence_refs"][0] = "another_tenant.cost"
    elif corrupt == "duplicate_ref":
        response["evidence_refs"][0] = response["evidence_refs"][1]
    elif corrupt == "wrong_version":
        response["prompt_version"] = "future-unsupported"
    raw = "not JSON" if corrupt == "nonjson" else json.dumps(response)
    async def adapter(*args, **kwargs):
        return prompt_execution.PromptCapture(response_text=raw, tool_outputs=actual_tool_outputs(kwargs))
    monkeypatch.setattr(synthesis, "execute_read_only_prompt", adapter)
    failed = execute(setup, run)
    assert failed["status"] == "failed" and failed["error"]["code"] == "invalid_synthesis_output"
    assert failed["stage"] == "model"
    assert setup.inbox.list(owner_id=run["ownerId"]) == []
    assert len(setup.sources.cost_calls) == 1


@pytest.mark.parametrize("fence", ["```json\n{}\n```", "```\n{}\n```", "  ```JSON\n{}\n```  \n"])
def test_single_surrounding_code_fence_is_tolerated(setup, fence):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, _ = response_and_outputs(run, sections)
    calls = []
    async def adapter(prompt, **kwargs):
        calls.append(prompt)
        return prompt_execution.PromptCapture(response_text=fence.replace("{}", json.dumps(response)),
                                             tool_outputs=actual_tool_outputs(kwargs))
    artifact = asyncio.run(synthesis.synthesize(run, sections, adapter=adapter))
    assert artifact.status == "validated" and len(calls) == 1


@pytest.mark.parametrize("raw", [
    "Here is the JSON:\n```json\n{}\n```",
    "```json\n{}\n```\nLet me know if you need more.",
    "```json\n```json\n{}\n```\n```\nTrailing prose.",
    "```json\n```\n{}\n```\nInner prose.\n```",
])
def test_fence_with_surrounding_or_nested_prose_is_rejected(setup, raw):
    run, sections = collected_sections(setup)
    response, _ = response_and_outputs(run, sections)
    snapshot = synthesis.evidence_snapshot(run, sections)
    choices = synthesis.narrative_choices(snapshot)
    with pytest.raises(DigestStageError) as raised:
        synthesis.validate_response(raw.replace("{}", json.dumps(response)), snapshot, choices)
    assert raised.value.code == "invalid_synthesis_output"


def test_list_numbering_exemption_allows_small_ordinals_only(setup):
    run, sections = collected_sections(setup)
    response, _ = response_and_outputs(run, sections)
    snapshot = synthesis.evidence_snapshot(run, sections)
    choices = synthesis.narrative_choices(snapshot)
    response["sections"]["rightsizing"] = "Next steps:\n1. Review candidates.\n2) Confirm uptime.\n12. Check RI fit."
    assert synthesis.validate_response(json.dumps(response), snapshot, choices)
    response["sections"]["rightsizing"] = "Review candidates.\n999999) USD saved"
    with pytest.raises(DigestStageError) as raised:
        synthesis.validate_response(json.dumps(response), snapshot, choices)
    assert raised.value.code == "invalid_synthesis_output"


def _response_from_examples(examples):
    import re
    texts = [examples["executive_summary"][0], *(items[0] for items in examples["sections"].values())]
    refs = sorted({path for text in texts for path in re.findall(r"\{\{fact:([^{}]+)\}\}", text)})
    return {"schema_version": "1.0", "prompt_version": synthesis.PROMPT_VERSION,
            "executive_summary": examples["executive_summary"][0],
            "sections": {key: items[0] for key, items in examples["sections"].items()},
            "evidence_refs": [f"sections.{name}" for name in synthesis.SECTION_KEYS.values()], "fact_refs": refs}


@pytest.mark.parametrize("unavailable", [None, "cost"])
def test_prompt_states_validation_rules_and_examples_obey_them(setup, unavailable):
    run, sections = collected_sections(setup)
    snapshot = synthesis.evidence_snapshot(run, sections)
    if unavailable:
        snapshot[unavailable].update(status="unavailable", reason="input_unavailable", data=None)
    prompt = synthesis.build_prompt(run, snapshot)
    assert "Validation rules" in prompt
    assert "No digits 0-9 anywhere in prose; express every number only via {{fact:PATH}}" in prompt
    assert "spend->header, savings->savings, cost_review->cost, rightsizing->vm_rightsizing, anomalies->cost_anomalies" in prompt
    expected = unavailable or "none (do not use {{status:...}})"
    assert f"Unavailable internal section keys for this run: {expected}." in prompt
    assert "no markdown code fences" in prompt and "even when negated" in prompt
    envelope = json.loads(prompt.split("\n", 1)[1])
    examples = envelope["example_narratives"]
    raw = json.dumps(_response_from_examples(examples))
    # Examples must pass the same validator the model output faces (no exact-choice bypass).
    assert synthesis.validate_response(raw, snapshot, {"executive_summary": [], "sections": {key: [] for key in synthesis.SECTION_KEYS}})


def _live_adapter(raws, calls):
    async def adapter(prompt, **kwargs):
        calls.append(prompt)
        return prompt_execution.PromptCapture(response_text=raws[len(calls) - 1], tool_outputs=actual_tool_outputs(kwargs))
    return adapter


def test_invalid_output_gets_one_corrective_reask_without_echoing_output(setup, caplog):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, _ = response_and_outputs(run, sections)
    bad = dict(response, executive_summary="ZQXLEAKTOKEN spend rose during week 41.")
    calls = []
    with caplog.at_level("WARNING", logger="services.scheduler.synthesis"):
        artifact = asyncio.run(synthesis.synthesize(run, sections, adapter=_live_adapter([json.dumps(bad), json.dumps(response)], calls)))
    assert artifact.status == "validated" and len(calls) == 2
    assert calls[1].startswith(calls[0])
    note = calls[1][len(calls[0]):]
    assert "unreferenced quantitative claim" in note
    assert "ZQXLEAKTOKEN" not in note and "ZQXLEAKTOKEN" not in calls[1]
    assert artifact.response_text == json.dumps(response)
    assert "unreferenced quantitative claim" in caplog.text and "ZQXLEAKTOKEN" not in caplog.text


def test_two_invalid_outputs_fail_closed_after_exactly_two_calls_and_log_without_content(setup, caplog):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, _ = response_and_outputs(run, sections)
    bad = json.dumps(dict(response, executive_summary="ZQXLEAKTOKEN saved 100%."))
    schema_bad = json.dumps(dict(response, unexpected_field=True, executive_summary="ZQXLEAKTOKEN"))
    calls = []
    with caplog.at_level("WARNING", logger="services.scheduler.synthesis"):
        with pytest.raises(DigestStageError) as raised:
            asyncio.run(synthesis.synthesize(run, sections, adapter=_live_adapter([bad, schema_bad], calls)))
    assert raised.value.code == "invalid_synthesis_output" and raised.value.stage == "model"
    assert not raised.value.retryable and len(calls) == 2
    assert "ZQXLEAKTOKEN" not in calls[1]
    records = [record for record in caplog.records if "validation failed" in record.getMessage()]
    assert len(records) == 2
    assert "unreferenced quantitative claim" in records[0].getMessage()
    assert "extra_forbidden" in records[1].getMessage()
    assert run["run_id"] in records[0].getMessage()
    assert "ZQXLEAKTOKEN" not in caplog.text
    assert "saved" not in caplog.text and "100%" not in caplog.text


def test_extra_key_name_never_reaches_logs_or_corrective_note(setup, caplog):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, _ = response_and_outputs(run, sections)
    bad = dict(response, ZQXLEAKTOKEN=1)
    calls = []
    with caplog.at_level("WARNING", logger="services.scheduler.synthesis"):
        artifact = asyncio.run(synthesis.synthesize(run, sections, adapter=_live_adapter([json.dumps(bad), json.dumps(response)], calls)))
    assert artifact.status == "validated" and len(calls) == 2
    assert "extra_forbidden" in caplog.text and "<extra>" in caplog.text
    assert "ZQXLEAKTOKEN" not in caplog.text
    assert "ZQXLEAKTOKEN" not in calls[1][len(calls[0]):]


def test_reask_transient_failure_stays_retryable(setup, monkeypatch):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    setup.store.update(run)
    response, _ = response_and_outputs(run, sections)
    bad = json.dumps(dict(response, executive_summary="Spend was 999999 USD."))
    calls = []
    async def adapter(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return prompt_execution.PromptCapture(response_text=bad, tool_outputs=actual_tool_outputs(kwargs))
        error = RuntimeError("a secret-bearing upstream body")
        error.response = SimpleNamespace(status_code=429, headers={"Retry-After": "125"})
        raise error
    monkeypatch.setattr(synthesis, "execute_read_only_prompt", adapter)
    failed = execute(setup, run)
    assert len(calls) == 2
    assert failed["status"] == "queued" and failed["error"]["code"] == "haris_synthesis_failed"
    assert failed["error"]["retryable"]
    assert "secret" not in failed["error"]["message"]
    assert setup.inbox.list(owner_id=run["ownerId"]) == []


@pytest.mark.parametrize("corrupt", ["no_calls", "different_number", "wrong_tool", "different_scope"])
def test_tool_output_must_match_persisted_input_not_a_model_claim(setup, corrupt):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, outputs = response_and_outputs(run, sections)
    if corrupt == "no_calls":
        outputs = []
    elif corrupt == "different_number":
        outputs[2]["result"]["data"]["total_cost"] = 999999
    elif corrupt == "wrong_tool":
        outputs[0]["tool_name"] = "get_azure_cost_management_data"
    else:
        outputs[0]["result"]["provenance"]["scope"] = "/subscriptions/other"
    async def adapter(*args, **kwargs):
        return prompt_execution.PromptCapture(response_text=json.dumps(response), tool_outputs=outputs)
    with pytest.raises(DigestStageError):
        asyncio.run(synthesis.synthesize(run, sections, adapter=adapter))


def test_model_transient_failure_retries_only_synthesis_not_collectors(setup, monkeypatch):
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    setup.store.update(run)
    async def adapter(*args, **kwargs):
        error = RuntimeError("a secret-bearing upstream body")
        error.response = SimpleNamespace(status_code=429, headers={"Retry-After": "125"})
        raise error
    monkeypatch.setattr(synthesis, "execute_read_only_prompt", adapter)
    failed = execute(setup, run)
    assert failed["status"] == "queued" and failed["error"]["code"] == "haris_synthesis_failed"
    assert failed["error"]["retryable"]
    assert "secret" not in failed["error"]["message"]
    assert len(setup.sources.cost_calls) == 1 and setup.inbox.list(owner_id=run["ownerId"]) == []


def test_source_failure_during_live_synthesis_cannot_publish_old_as_fresh(setup, monkeypatch):
    from services.scheduler.run_store import new_run, current_period
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    setup.store.update(run)
    response, outputs = response_and_outputs(run, sections)
    async def adapter(*args, **kwargs):
        newer = new_run(tenant_id=run["tenant_id"], owner_id=run["ownerId"], requested_by="user",
                        name="daily-cost-collection", scope=run["scope"], period=current_period("daily-cost-collection"),
                        executor="deterministic", version="failure-during-model")
        newer.update(status="failed", error={"code": "cost_query_failed", "message": "CURRENT failure"})
        setup.store.enqueue(newer)
        return prompt_execution.PromptCapture(response_text=json.dumps(response), tool_outputs=actual_tool_outputs(kwargs))
    monkeypatch.setattr(synthesis, "execute_read_only_prompt", adapter)
    failed = execute(setup, run)
    assert failed["status"] == "queued" and failed["error"]["code"] == "synthesis_input_changed"
    assert setup.inbox.list(owner_id=run["ownerId"]) == []


def test_default_legacy_foundry_executor_uses_haris_adapter_not_bespoke_client(monkeypatch):
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", "https://example.invalid/projects/test")
    monkeypatch.setenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "model")
    calls = []
    async def adapter(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return prompt_execution.PromptCapture(response_text=json.dumps({
            "title": "Weekly FinOps digest",
            "executive_summary": "Review the authoritative weekly cost evidence and highest-cost services.",
            "observations": [], "evidence_refs": ["period", "days", "total_cost", "currency", "row_count"],
        }))
    monkeypatch.setattr(prompt_execution, "execute_read_only_prompt", adapter)
    result = FoundryDigestExecutor().analyze({"period": "2026-W40", "days": 7, "total_cost": 700, "currency": "USD", "row_count": 7})
    assert result.title == "Weekly FinOps digest" and len(calls) == 1
    assert calls[0][1]["session_id"].startswith("legacy-digest-")


def test_enabled_report_persists_capture_after_storage_and_preserves_numeric_sections(setup):
    run, sections = collected_sections(setup)
    completed = execute(setup, run)
    insight = setup.inbox.get(completed["result"]["insight_id"], run["ownerId"])
    artifact = synthesis.SynthesisArtifact.model_validate(insight["details"]["synthesis"])
    assert artifact.final_response == insight["details"]["rendered_sections"]
    assert insight["details"]["sections"]["cost"]["data"]["total_cost"] == 700
    assert completed["result"]["insight_id"] == insight["id"]
    assert artifact.provenance["owner_id"] == insight["ownerId"]


def test_shared_factory_read_only_profile_reuses_haris_and_cached_credential(monkeypatch):
    from services import agent_runner as harness
    from utils import cached_clients
    created = {}
    credential = object()
    monkeypatch.setenv("HARIS_EXECUTION_IDENTITY", "obo")  # no action/OBO adapter consulted
    monkeypatch.setattr(harness.config, "PROJECT_ENDPOINT", "https://example.invalid/projects/test")
    monkeypatch.setattr(harness, "_foundry_agent_version", "existing-live-version")
    monkeypatch.setattr(harness, "load_prompt", lambda model: "Existing live Haris instructions")
    monkeypatch.setattr(harness, "_build_credential", lambda: pytest.fail("Do not create a second credential"))
    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: credential)
    monkeypatch.setattr(harness, "get_skills_provider", lambda: pytest.fail("No cross-session/provider tool assembly in evidence-only profile"))
    def client(**kwargs):
        created["client"] = kwargs
        return SimpleNamespace(agent_version=kwargs["agent_version"])
    def agent(**kwargs):
        created["agent"] = kwargs
        return SimpleNamespace(**kwargs)
    monkeypatch.setattr(harness, "AzureAIClient", client)
    monkeypatch.setattr(harness, "ReadOnlyAzureAIClient", client)
    monkeypatch.setattr(harness, "Agent", agent)
    result = harness._create_agent([], evidence_only=True)
    assert created["client"]["agent_name"] == "haris-agent"
    assert created["client"]["agent_version"] is None  # evidence profile never borrows live scope cache
    assert created["client"]["credential"] is credential
    assert result.name == "haris-agent" and result.tools == [] and result.context_providers == []
    assert result.instructions.startswith("Existing live Haris instructions")
    assert "overrides live retrieval guidance" in result.instructions
    assert result.middleware == [harness.cap_tool_output]
    with pytest.raises(ValueError, match="must not register"):
        harness._create_agent([lambda: None], evidence_only=True)


def fake_live_harness(monkeypatch, updates, *, cached=True, lookup_error=None):
    from services import agent_runner as harness
    observations = {"created": 0, "lookup": 0, "runs": 0, "closed": False}
    async def get(name):
        observations["lookup"] += 1
        assert name == "haris-agent"
        if lookup_error:
            raise lookup_error
        return SimpleNamespace(versions=SimpleNamespace(latest=SimpleNamespace(version="existing-version")))
    client = SimpleNamespace(agent_version="cached-version" if cached else None,
                             project_client=SimpleNamespace(agents=SimpleNamespace(get=get)))
    class Agent:
        def __init__(self):
            self.client = client
        def run(self, prompt, **kwargs):
            observations["runs"] += 1
            assert current_owner_id() == "owner" and current_tenant_id() == "tenant"
            assert kwargs["options"]["tool_choice"] == "none"
            assert kwargs["stream"] is True
            observations["session_id"] = kwargs["session"].session_id
            async def stream():
                try:
                    for update in updates:
                        yield update
                finally:
                    observations["closed"] = True
            return stream()
    def create(tools, *, evidence_only):
        observations["created"] += 1
        assert tools == [] and evidence_only
        assert current_owner_id() == "owner" and current_tenant_id() == "tenant"
        return Agent()
    monkeypatch.setattr(harness, "_create_agent", create)
    monkeypatch.setattr(harness, "_capture_foundry_agent_version", lambda agent: observations.update(captured_version=agent.client.agent_version))
    return harness, observations


@pytest.mark.parametrize("cached", [True, False])
def test_prompt_adapter_reuses_existing_live_version_disables_tools_and_restores_context(monkeypatch, cached):
    updates = [SimpleNamespace(contents=[SimpleNamespace(type="text_reasoning", text="PRIVATE REASONING")], text="", response_id="response", model_id="actual-model"),
               SimpleNamespace(contents=[SimpleNamespace(type="text", text="final")], text="final", response_id="response")]
    harness, observed = fake_live_harness(monkeypatch, updates, cached=cached)
    before = (current_owner_id(), current_tenant_id())
    capture = asyncio.run(prompt_execution.execute_read_only_prompt(
        "prompt", session_id="unique-job-session", owner_id="owner", tenant_id="tenant", harness=harness,
        context_outputs=[{"call_id": "context-cost", "invocation": "context_read", "tool_name": "read_persisted_finops_evidence",
                          "arguments": {"section": "cost"}, "result": {"section": "cost", "provenance": {"source": "persisted", "scope": "/subscriptions/test"}}}],
    ))
    assert capture.response_text == "final" and "PRIVATE REASONING" not in capture.model_dump_json()
    assert capture.trace["agent"] == "Haris" and capture.trace["model"] == "actual-model"
    assert capture.trace["model_tool_calls"] == 0 and capture.trace["context_reads"] == 1
    assert capture.trace["obo_used"] is False
    assert observed["created"] == 1 and observed["runs"] == 1 and observed["lookup"] == (0 if cached else 1)
    assert observed["closed"] and observed["session_id"] == "unique-job-session"
    assert (current_owner_id(), current_tenant_id()) == before
    for event in capture.events:
        TypeAdapter(SseEvent).validate_python(event)


@pytest.mark.parametrize("kind", ["function_call", "function_result", "code_interpreter_call", "error", "hosted_web_search_call", "oauth_consent_request"])
def test_live_adapter_rejects_tools_errors_and_hosted_execution_not_just_bad_text(monkeypatch, kind):
    harness, observed = fake_live_harness(monkeypatch, [SimpleNamespace(contents=[SimpleNamespace(type=kind)], text="valid-looking final")])
    before = (current_owner_id(), current_tenant_id())
    with pytest.raises(prompt_execution.PromptExecutionError, match="unsupported_synthesis_content"):
        asyncio.run(prompt_execution.execute_read_only_prompt("prompt", session_id="test", owner_id="owner", tenant_id="tenant", harness=harness))
    assert observed["closed"]
    assert (current_owner_id(), current_tenant_id()) == before


def test_existing_agent_unavailable_never_creates_an_agent_or_runs_a_fallback(monkeypatch):
    error = RuntimeError("private Azure denial body")
    error.status_code = 404
    harness, observed = fake_live_harness(monkeypatch, [], cached=False, lookup_error=error)
    with pytest.raises(prompt_execution.PromptExecutionError, match="haris_agent_unavailable"):
        asyncio.run(prompt_execution.execute_read_only_prompt("prompt", session_id="test", owner_id="owner", tenant_id="tenant", harness=harness))
    assert observed["lookup"] == 1 and observed["runs"] == 0


def test_pinned_client_retains_tools_none_without_creating_or_reconfiguring_live_agent(monkeypatch):
    from agent_framework import Message
    from services.harness.read_only_client import ReadOnlyAzureAIClient
    client = ReadOnlyAzureAIClient(project_endpoint="https://example.invalid/projects/test", model_deployment_name="model",
                           credential=SimpleNamespace(), agent_name="haris-agent", agent_version="existing-live-version")
    async def prepared():
        return await client._prepare_options([Message(role="user", text="bounded persisted context")],
                                             {"model_id": "model", "tool_choice": "none", "store": True})
    options = asyncio.run(prepared())
    assert options["tool_choice"] == "none"
    assert options["extra_body"]["agent_reference"] == {"name": "haris-agent", "version": "existing-live-version", "type": "agent_reference"}
    assert "tools" not in options and client.agent_version == "existing-live-version"


def test_read_only_wire_policy_refuses_implicit_new_agent_creation():
    from agent_framework import Message
    from services.harness.read_only_client import ReadOnlyAzureAIClient
    client = ReadOnlyAzureAIClient(project_endpoint="https://example.invalid/projects/test", model_deployment_name="model",
                                   credential=SimpleNamespace(), agent_name="haris-agent")
    with pytest.raises(ValueError, match="existing live Haris"):
        asyncio.run(client._prepare_options([Message(role="user", text="context")], {"model_id": "model"}))


def test_existing_agent_lookup_throttle_is_retryable_without_secret_body(setup, monkeypatch):
    run, _ = collected_sections(setup)
    run["executor"] = "foundry"
    setup.store.update(run)
    async def adapter(*args, **kwargs):
        source = RuntimeError("private upstream body")
        source.response = SimpleNamespace(status_code=429, headers={"Retry-After": "125"})
        raise prompt_execution.PromptExecutionError("haris_agent_unavailable", source_error=source)
    monkeypatch.setattr(synthesis, "execute_read_only_prompt", adapter)
    failed = execute(setup, run)
    assert failed["status"] == "queued" and failed["error"]["code"] == "haris_agent_unavailable"
    assert failed["error"]["retryable"] and "private" not in failed["error"]["message"]
    assert setup.inbox.list(owner_id=run["ownerId"]) == []


def test_live_synthesis_timeout_does_not_publish_demo_or_deterministic_success(setup, monkeypatch):
    run, _ = collected_sections(setup)
    run["executor"] = "foundry"
    setup.store.update(run)
    monkeypatch.setenv("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", "1")
    async def slow(*args, **kwargs):
        await asyncio.sleep(3)
    monkeypatch.setattr(synthesis, "execute_read_only_prompt", slow)
    failed = execute(setup, run)
    assert failed["status"] == "failed" and failed["error"]["code"] == "synthesis_timeout"
    assert setup.inbox.list(owner_id=run["ownerId"]) == []
    assert len(setup.sources.cost_calls) == 1


def test_live_adapter_approval_and_output_limits_are_enforced(monkeypatch):
    harness, observed = fake_live_harness(monkeypatch, [SimpleNamespace(contents=[], text="", user_input_requests=[object()])])
    with pytest.raises(prompt_execution.PromptExecutionError, match="synthesis_approval_not_allowed"):
        asyncio.run(prompt_execution.execute_read_only_prompt("prompt", session_id="test", owner_id="owner", tenant_id="tenant", harness=harness))
    assert observed["closed"]
    harness, observed = fake_live_harness(monkeypatch, [SimpleNamespace(contents=[], text="x" * 32001)])
    with pytest.raises(prompt_execution.PromptExecutionError, match="synthesis_output_limit"):
        asyncio.run(prompt_execution.execute_read_only_prompt("prompt", session_id="test", owner_id="owner", tenant_id="tenant", harness=harness))
    assert observed["closed"]


def test_live_tool_assembly_and_skill_loading_remain_unchanged(monkeypatch):
    import queue
    from services import agent_runner as harness
    monkeypatch.setattr(harness, "get_mcp_tool_functions_cached", lambda: ([], []))
    tools = harness._build_tools_list(queue.Queue(), {"had_chart": False, "had_mcp_ui": False})
    assert len(tools) > 10
    assert not any((getattr(tool, "name", None) or getattr(tool, "__name__", "")) == "read_persisted_finops_evidence" for tool in tools)
    provider = harness.get_skills_provider()
    assert len(provider._skills) > 0
    assert "finops" in " ".join(provider._skills).lower() or "cost" in " ".join(provider._skills).lower()


def test_representative_live_synthesis_runs_real_haris_agent_and_session_with_mocked_sdk_transport(setup, monkeypatch):
    from agent_framework import ChatResponseUpdate, Content
    from services import agent_runner as harness
    from services.harness.read_only_client import ReadOnlyAzureAIClient
    from utils import cached_clients
    run, sections = collected_sections(setup)
    run["executor"] = "foundry"
    response, _ = response_and_outputs(run, sections)
    raw = json.dumps(response)
    observed = []
    monkeypatch.setattr(harness.config, "PROJECT_ENDPOINT", "https://example.invalid/projects/test")
    monkeypatch.setattr(harness, "_foundry_agent_version", "existing-live-version")
    monkeypatch.setattr(harness, "load_prompt", lambda model: "Live Haris instructions")
    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: object())
    def transport(self, *, messages, options, stream=False, **kwargs):
        observed.append((messages, options))
        assert stream and options["tool_choice"] == "none"
        assert not options.get("tools")
        assert self.agent_name == "haris-agent" and self.agent_version == "existing-live-version"
        async def updates():
            yield ChatResponseUpdate(contents=[Content.from_text(raw[:100])], role="assistant", response_id="mocked-live-response", message_id="assistant")
            yield ChatResponseUpdate(contents=[Content.from_text(raw[100:])], role="assistant", response_id="mocked-live-response", message_id="assistant", finish_reason="stop")
        return self._build_response_stream(updates())
    from unittest.mock import AsyncMock
    existing = SimpleNamespace(versions=SimpleNamespace(latest=SimpleNamespace(version="existing-live-version")))
    project = SimpleNamespace(agents=SimpleNamespace(get=AsyncMock(return_value=existing)), _config=SimpleNamespace(endpoint="https://example.invalid/projects/test"))
    monkeypatch.setattr(harness, "ReadOnlyAzureAIClient", lambda **kw: ReadOnlyAzureAIClient(project_client=project, **kw))
    monkeypatch.setattr(ReadOnlyAzureAIClient, "_inner_get_response", transport)
    artifact = asyncio.run(synthesis.synthesize(run, sections))
    assert artifact.executor == "haris-live" and artifact.status == "validated"
    assert artifact.trace["agent_version"] == "existing-live-version"
    assert artifact.trace["response_id"] == "mocked-live-response"
    assert artifact.trace["model_tool_calls"] == 0 and artifact.trace["context_reads"] == 5
    assert artifact.response_text == raw and len(observed) == 1
    assert all(output["invocation"] == "context_read" for output in artifact.tool_outputs)
    assert "700.00 USD" in artifact.final_response
