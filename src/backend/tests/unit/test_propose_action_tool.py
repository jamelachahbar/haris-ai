from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.actions import service as action_service
from services.actions.executor import DemoActionExecutor
from services.actions.service import ActionService
from services.actions.store import InMemoryActionStore
from user_functions.propose_action_tool import propose_action

RESOURCE_ID = (
    "/subscriptions/12345678-1234-1234-1234-123456789012/resourceGroups/rg-dev/"
    "providers/Microsoft.App/containerApps/ui-app"
)


@pytest.fixture
def store(monkeypatch, enabled_finops_features):
    from services.owner_context import owner_context

    store = InMemoryActionStore()
    service = ActionService(store=store, executor_factory=DemoActionExecutor)
    monkeypatch.setattr(action_service, "get_action_service", lambda: service)
    with owner_context("tool-owner", "tool-tenant"):
        yield store


def _propose(**kwargs):
    return propose_action(
        action_type="set_tag",
        target_resource_id=RESOURCE_ID,
        monthly_impact_usd=0,
        estimated_savings_monthly_usd=0,
        savings_source="cost allocation hygiene",
        proposed_state="Add cost-center tag",
        **kwargs,
    )


def test_tool_persists_structured_tags_for_set_tag(store):
    message = _propose(proposed_tags={"cost-center": "finops"})

    assert message.startswith("Created action proposal")
    from services.owner_context import current_owner_id

    proposals = store.list_proposals(current_owner_id())
    assert len(proposals) == 1
    assert proposals[0]["proposed"]["tags"] == {"cost-center": "finops"}


def test_preview_allows_exact_password_principal(store, monkeypatch):
    import json
    from services.owner_context import owner_context

    monkeypatch.setenv("ACTION_CENTER_MODE", "preview")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "tool-owner", "tenant_id": None}]))
    with owner_context("tool-owner", None):
        message = _propose(proposed_tags={"cost-center": "finops"})
    assert message.startswith("Created action proposal")


def test_tool_rejects_set_tag_without_tags_before_saving(store):
    message = _propose()

    assert message.startswith("Error: proposal payload is not executable")
    assert "proposed.tags" in message
    from services.owner_context import current_owner_id

    assert store.list_proposals(current_owner_id()) == []
