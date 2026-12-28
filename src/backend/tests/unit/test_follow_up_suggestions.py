import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from services.follow_up_suggestions import (  # noqa: E402
    build_follow_up_suggestions,
    format_follow_up_suggestions_sse,
)


def test_build_follow_up_suggestions_cost_chart_flow():
    suggestions = build_follow_up_suggestions(
        user_input="Show me the main Azure cost drivers for last month",
        assistant_text="Storage and compute were the largest drivers. I also included a chart.",
        had_chart=True,
    )

    assert 1 <= len(suggestions) <= 3
    assert any(item["category"] == "deepen_analysis" for item in suggestions)
    assert any(item["category"] == "explain_evidence" for item in suggestions)
    assert any("cost driver" in item["message"].lower() for item in suggestions)



def test_build_follow_up_suggestions_partial_result_stays_conservative():
    suggestions = build_follow_up_suggestions(
        user_input="Investigate this anomaly",
        assistant_text="I couldn't complete the anomaly investigation because the scope is too broad and I need more evidence.",
        had_mcp_ui=False,
    )

    assert len(suggestions) <= 3
    assert suggestions[0]["category"] == "take_next_action"
    assert any(item["category"] == "explain_evidence" for item in suggestions)
    assert all("presentation" not in item["message"].lower() for item in suggestions)



def test_format_follow_up_suggestions_sse_emits_structured_payload():
    suggestions = [
        {
            "title": "Generate a script",
            "message": "Generate a PowerShell script for the recommended next actions.",
            "category": "generate_artifact",
        }
    ]

    event = format_follow_up_suggestions_sse(suggestions)
    assert event.startswith("data: ")

    parsed = json.loads(event[len("data: ") :].strip())
    assert parsed["role"] == "follow_up_suggestions"

    content = json.loads(parsed["content"])
    assert content["type"] == "follow_up_suggestions"
    assert content["suggestions"][0]["category"] == "generate_artifact"


@pytest.mark.parametrize("deployment", ["o3-mini", "gpt-5.6-luna", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "GPT-6.2-SOL", "gpt-7-preview", "model-router", "auto", "custom-deployment"] + ["gpt-4o"])
def test_llm_suggestions_model_sampling_and_v1_endpoint(monkeypatch, deployment):
    from core import config
    from services.follow_up_suggestions import _llm_build_suggestions

    monkeypatch.setattr(config, "AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com/")
    monkeypatch.setattr(config, "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", deployment)
    item = {"title": "Check costs", "message": "Compare compute costs.",
            "category": "deepen_analysis"}
    client = MagicMock()
    client.chat.completions.create.return_value = MagicMock(
        choices=[MagicMock(message=MagicMock(content=json.dumps({"suggestions": [item]})))]
    )
    with patch("openai.OpenAI", return_value=client) as client_factory, \
         patch("utils.cached_clients.get_azure_credential", return_value=MagicMock()), \
         patch("azure.identity.get_bearer_token_provider", return_value=lambda: "synthetic") as tokens:
        assert _llm_build_suggestions("Show costs", "Compute costs rose", False, False) == [item]
    assert client_factory.call_args.kwargs["base_url"] == "https://example.openai.azure.com/openai/v1/"
    assert "api_version" not in client_factory.call_args.kwargs
    assert tokens.call_args.args[1] == "https://ai.azure.com/.default"
    client.chat.completions.create.assert_called_once()
    payload = client.chat.completions.create.call_args.kwargs
    assert payload["model"] == deployment
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["max_completion_tokens"] == 200
    if deployment == "gpt-4o":
        assert payload["temperature"] == 0
    else:
        assert "temperature" not in payload
    assert "top_p" not in payload
