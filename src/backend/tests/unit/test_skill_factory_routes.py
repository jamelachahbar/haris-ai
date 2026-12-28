"""Unit tests for skill_factory smart-authoring REST routes (PR #77).

Mounts ONLY the skill_factory router (not the full app) so auth
middleware and other dependencies don't interfere. Overrides
get_current_user so we don't need real auth.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@pytest.fixture
def client(monkeypatch):
    """Build an isolated FastAPI app with only skill_factory routes mounted."""
    from api.skill_factory_routes import router
    from auth.dependencies import get_current_user

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setenv("SKILL_ADMINS", "other, TEST ")
    # Bypass auth — every request gets a stub user
    app.dependency_overrides[get_current_user] = lambda: {"username": "test"}
    return TestClient(app)


@pytest.fixture
def mock_factory(monkeypatch):
    """Replace get_skill_factory() with a MagicMock so we can stub responses."""
    fake = MagicMock()
    fake.list_active_skills.return_value = []
    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", lambda: fake)
    return fake


# ----------------------------------------------------------------------
# /proposed
# ----------------------------------------------------------------------

def test_list_proposed_returns_entries(client, mock_factory):
    mock_factory.list_proposed_skills.return_value = [
        {
            "skill_name": "detect-anomalies",
            "category": "anomaly-intel",
            "proposal_id": "one", "etag": "first", "content": "# Not yet approved",
            "authored_by": "llm",
            "size_bytes": 1234,
        },
        {
            "skill_name": "other-skill",
            "category": "azure-cost",
            "proposal_id": "two", "etag": "second", "content": "# Other",
            "authored_by": "llm",
            "size_bytes": 567,
        },
    ]
    r = client.get("/api/skill-factory/proposed")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert len(body["proposed"]) == 2
    assert body["proposed"] == mock_factory.list_proposed_skills.return_value
    assert {p["skill_name"] for p in body["proposed"]} == {"detect-anomalies", "other-skill"}


def test_list_proposed_empty(client, mock_factory):
    mock_factory.list_proposed_skills.return_value = []
    r = client.get("/api/skill-factory/proposed")
    assert r.status_code == 200
    assert r.json() == {"count": 0, "proposed": [], "active": [], "can_manage": True,
                        "admins_configured": True}


@pytest.mark.parametrize("admins,count", [("test", 3), ("someone-else", 2), ("", 2)])
def test_count_covers_only_drafts_the_user_can_act_on(client, mock_factory, monkeypatch, admins, count):
    monkeypatch.setenv("SKILL_ADMINS", admins)
    mock_factory.list_proposed_skills.return_value = [
        {"skill_name": "mine", "private_draft": True}, {"skill_name": "mine-too", "private_draft": True},
        {"skill_name": "shared"},
    ]
    response = client.get("/api/skill-factory/proposed/count")
    assert response.status_code == 200 and response.json() == {"count": count}
    mock_factory.list_proposed_skills.side_effect = RuntimeError("offline")
    assert client.get("/api/skill-factory/proposed/count").status_code == 503


@pytest.mark.parametrize("operation", ["proposed", "share", "withdraw", "promote", "reject", "retire"])
def test_missing_factory_identity_returns_forbidden(client, monkeypatch, operation):
    def deny():
        raise PermissionError("missing identity")

    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", deny)
    if operation == "proposed":
        response = client.get("/api/skill-factory/proposed")
    else:
        payload = dict(skill_name="sample", category="cost", etag="v1", proposal_id="one")
        if operation == "share":
            payload["confirm_share"] = True
        elif operation == "withdraw":
            payload["confirm_withdraw"] = True
        response = client.post(f"/api/skill-factory/{operation}", json=payload)
    assert response.status_code == 403
    assert response.json()["detail"] == "Verified tenant required"


@pytest.mark.parametrize("admins", ["", " , ", "someone-else"])
def test_denied_before_factory_access(client, monkeypatch, mock_factory, admins):
    monkeypatch.setenv("SKILL_ADMINS", admins)
    mock_factory.list_proposed_skills.return_value = []
    listing = client.get("/api/skill-factory/proposed").json()
    assert not listing["can_manage"] and listing["admins_configured"] == (admins == "someone-else")
    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", lambda: pytest.fail("factory accessed"))
    payload = dict(skill_name="sample", category="cost", etag="v1", proposal_id="one")
    for operation in ("promote", "reject", "retire"):
        assert client.post(f"/api/skill-factory/{operation}", json=payload).status_code == 403


def test_user_id_authorizes_session_object(client, mock_factory, monkeypatch):
    from types import SimpleNamespace
    from auth.dependencies import get_current_user

    monkeypatch.setenv("SKILL_ADMINS", " ID-42 ")
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(user_id="id-42")
    mock_factory.list_proposed_skills.return_value = []
    assert client.get("/api/skill-factory/proposed").json()["can_manage"]
    mock_factory.reject_proposed_skill.return_value = {"success": True}
    payload = dict(skill_name="sample", category="cost", etag="v1", proposal_id="one")
    assert client.post("/api/skill-factory/reject", json=payload).status_code == 200


# ----------------------------------------------------------------------
# /promote
# ----------------------------------------------------------------------

def test_promote_success(client, mock_factory):
    mock_factory.promote_skill.return_value = {
        "success": True,
        "skill_name": "detect-anomalies",
        "category": "anomaly-intel",
        "status": "active",
    }
    r = client.post(
        "/api/skill-factory/promote",
        json={"skill_name": "detect-anomalies", "category": "anomaly-intel", "proposal_id": "one", "etag": "v1"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "active"
    mock_factory.promote_skill.assert_called_once_with(skill_name="detect-anomalies", category="anomaly-intel", proposal_id="one", etag="v1")


def test_promote_missing_skill_returns_400(client, mock_factory):
    mock_factory.promote_skill.return_value = {
        "success": False,
        "error": "proposed skill not found",
    }
    r = client.post(
        "/api/skill-factory/promote",
        json={"skill_name": "ghost", "category": "x", "proposal_id": "one", "etag": "v1"},
    )
    assert r.status_code == 400
    assert "not found" in r.json()["detail"]


def test_retire_passes_live_revision(client, mock_factory):
    mock_factory.retire_skill.return_value = {"success": True, "skill_name": "old-check",
                                              "category": "cost-analysis", "status": "deleted"}
    r = client.post("/api/skill-factory/retire", json={"skill_name": "old-check", "category": "cost-analysis", "etag": "live"})
    assert r.status_code == 200 and r.json()["status"] == "deleted"
    mock_factory.retire_skill.assert_called_once_with(skill_name="old-check", category="cost-analysis", etag="live")


def test_retire_unknown_skill_returns_400(client, mock_factory):
    mock_factory.retire_skill.return_value = {"success": False, "error": "runtime skill not found"}
    r = client.post("/api/skill-factory/retire", json={"skill_name": "finops-kpis", "category": "finops", "etag": "live"})
    assert r.status_code == 400 and "not found" in r.json()["detail"]


def test_promote_requires_body(client, mock_factory):
    r = client.post("/api/skill-factory/promote")
    assert r.status_code == 422  # FastAPI validation error


# ----------------------------------------------------------------------
# /reject
# ----------------------------------------------------------------------

def test_reject_success(client, mock_factory):
    mock_factory.reject_proposed_skill.return_value = {
        "success": True,
        "skill_name": "bad-skill",
        "category": "x",
        "status": "rejected",
    }
    r = client.post(
        "/api/skill-factory/reject",
        json={"skill_name": "bad-skill", "category": "x", "proposal_id": "two", "etag": "v2"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"
    mock_factory.reject_proposed_skill.assert_called_once_with(skill_name="bad-skill", category="x", proposal_id="two", etag="v2")


def test_reject_missing_returns_400(client, mock_factory):
    mock_factory.reject_proposed_skill.return_value = {
        "success": False,
        "error": "proposed skill not found",
    }
    r = client.post(
        "/api/skill-factory/reject",
        json={"skill_name": "ghost", "category": "x", "proposal_id": "one", "etag": "v1"},
    )
    assert r.status_code == 400


# ----------------------------------------------------------------------
# Auth gate sanity-check
# ----------------------------------------------------------------------

def test_endpoints_have_auth_dependency():
    """All stateful routes require authentication; shared writes require an admin."""
    from api import skill_factory_routes
    from auth.dependencies import get_current_user

    for route in skill_factory_routes.router.routes:
        assert isinstance(route, APIRoute) and route.methods
        if route.path == "/api/skill-factory/health":
            assert not route.dependant.dependencies
            continue
        dependency, = route.dependant.dependencies
        if route.path in ("/api/skill-factory/promote", "/api/skill-factory/reject",
                          "/api/skill-factory/retire", "/api/skill-factory/promote-rewrite"):
            assert dependency.call is skill_factory_routes._require_admin
            dependency, = dependency.dependencies
        assert dependency.call is get_current_user


def test_legacy_workflow_routes_create_only_private_draft(client, monkeypatch):
    from services.skill_factory import SkillFactory

    factory = SkillFactory(llm_caller=lambda _: "body")
    factory.smart_generator.generate_proposed_skill = MagicMock(return_value={
        "success": True, "skill_name": "fetch-cost-analyze-workflow", "category": "cost-analysis",
        "proposal_id": "private-draft", "etag": "v1", "status": "proposed",
    })
    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", lambda: factory)
    for session in ("one", "two"):
        for name in ("fetch_cost", "analyze", "summarize"):
            factory.record_tool_call(name, {}, session_id=session)
    assert client.get("/api/skill-factory/status").json()["events_tracked"] == 6
    result = client.post("/api/skill-factory/propose").json()
    assert result["has_proposal"]
    assert client.get("/api/skill-factory/proposals").json()["count"] == 1
    saved = client.post("/api/skill-factory/save-smart").json()
    assert saved["proposal_id"] == "private-draft"
    assert client.get("/api/skill-factory/generated").json()["count"] == 1
    assert client.post("/api/skill-factory/clear").json()["success"]
    assert not client.post("/api/skill-factory/propose").json()["has_proposal"]


def test_legacy_rewrite_requires_sharing_and_reviewed_base(client, tmp_path, monkeypatch):
    from services import skill_catalog, skill_store
    from services.owner_context import owner_context
    from services.skill_factory import SkillFactory

    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    monkeypatch.setattr(skill_store, "_store", skill_store.SQLiteSkillStore(tmp_path / "rewrite.db"))
    factory = SkillFactory(llm_caller=lambda prompt: "# Revised guidance")
    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", lambda: factory)
    with owner_context("writer", "team-one"):
        created = factory.propose_skill(skill_name="check-cost", category="cost", description="Review cost",
                                       workflow_steps=["Query"], examples=[], tags=[], reason="Repeated")
        request = {key: created[key] for key in ("skill_name", "category", "etag", "proposal_id")}
        assert client.post("/api/skill-factory/share", json={**request, "confirm_share": True}).status_code == 200
        shared, = factory.list_proposed_skills()
        reviewed = {key: shared[key] for key in request}
        assert client.post("/api/skill-factory/promote", json=reviewed).status_code == 200
        assert factory.propose_skill_update(skill_name="check-cost", change="Improve steps", reason="Correction")["success"]
        private, = client.get("/api/skill-factory/rewrites").json()["rewrites"]
        legacy = {key: private[key] for key in ("skill_name", "category", "etag", "observed_active_etag")}
        assert client.post("/api/skill-factory/promote-rewrite", json=legacy).status_code == 409
        with owner_context("other", "team-one"):
            assert client.get("/api/skill-factory/rewrites").json()["count"] == 0
        monkeypatch.setenv("SKILL_ADMINS", "")
        assert client.post("/api/skill-factory/reject-rewrite", json=legacy).status_code == 409
        assert client.post("/api/skill-factory/reject-rewrite",
                           json={**legacy, "proposal_id": private["proposal_id"]}).status_code == 200
        assert factory.propose_skill_update(skill_name="check-cost", change="Improve steps", reason="Correction")["success"]
        private, = factory.list_proposed_rewrites()
        request = {key: private[key] for key in ("skill_name", "category", "etag", "proposal_id")}
        assert client.post("/api/skill-factory/share", json={**request, "confirm_share": True}).status_code == 200
        shared, = factory.list_proposed_skills()
        legacy = {key: shared[key] for key in ("skill_name", "category", "etag", "proposal_id")}
        legacy["observed_active_etag"] = shared["base_etag"]
        assert client.post("/api/skill-factory/promote-rewrite", json=legacy).status_code == 403
        monkeypatch.setenv("SKILL_ADMINS", "test")
        assert client.post("/api/skill-factory/promote-rewrite",
                           json={**legacy, "observed_active_etag": "stale"}).status_code == 409
        assert client.post("/api/skill-factory/promote-rewrite",
                           json={**legacy, "proposal_id": "wrong"}).status_code == 409
        assert client.post("/api/skill-factory/promote-rewrite", json=legacy).status_code == 200


@pytest.mark.parametrize(("path", "method", "result_key"), [
    ("save-smart", "auto_author_proposals", "authored"),
    ("rewrite-underperforming", "rewrite_underperforming_skills", "rewritten"),
])
@pytest.mark.parametrize(("error_outcome", "expected"), [
    ("unknown", "unknown"), ("unavailable", "partial"),
])
def test_authoring_reports_sanitized_partial_outcomes(
    client, mock_factory, path, method, result_key, error_outcome, expected
):
    mock_factory.last_proposal = None
    result = {"skill_name": "one", "category": "cost", "proposal_id": "id", "etag": "etag",
              "content": "private draft"}
    error = {"skill_name": "two", "outcome": error_outcome, "error": "private error"}
    getattr(mock_factory, method).return_value = {result_key: [result], "errors": [error]}
    response = client.post(f"/api/skill-factory/{path}")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["outcome"] == expected
    assert detail[result_key] == [{key: result[key] for key in ("skill_name", "category", "proposal_id", "etag")}]
    assert detail["errors"][0]["outcome"] == error_outcome
    assert "private" not in repr(detail)
    getattr(mock_factory, method).assert_called_once()


def test_auto_author_success_reports_every_created_draft(client, mock_factory):
    mock_factory.last_proposal = None
    drafts = [{"success": True, "skill_name": "one"}, {"success": True, "skill_name": "two"}]
    mock_factory.auto_author_proposals.return_value = {
        "authored": drafts, "errors": [], "considered": 2, "skipped": []
    }
    response = client.post("/api/skill-factory/save-smart")
    assert response.status_code == 200
    assert response.json()["skill_name"] == "one"
    assert response.json()["authored"] == drafts
    mock_factory.auto_author_proposals.assert_called_once()


@pytest.mark.parametrize(("path", "method", "result_key"), [
    ("save-smart", "auto_author_proposals", "authored"),
    ("rewrite-underperforming", "rewrite_underperforming_skills", "rewritten"),
])
def test_authoring_reports_unavailable_without_successes(client, mock_factory, path, method, result_key):
    mock_factory.last_proposal = None
    getattr(mock_factory, method).return_value = {
        result_key: [], "errors": [{"outcome": "unavailable", "error": "secret"}]
    }
    response = client.post(f"/api/skill-factory/{path}")
    assert response.status_code == 503
    assert response.json()["detail"]["outcome"] == "unavailable"
    assert "secret" not in response.text
    getattr(mock_factory, method).assert_called_once()


def test_save_smart_reports_unknown_write_outcome(client, mock_factory):
    mock_factory.last_proposal = object()
    mock_factory.save_skill_smart.return_value = {"success": False, "outcome": "unknown", "error": "secret"}
    response = client.post("/api/skill-factory/save-smart")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "outcome_unknown"
    assert "secret" not in response.text
    mock_factory.save_skill_smart.assert_called_once()


@pytest.mark.parametrize("action", ["share", "withdraw"])
@pytest.mark.parametrize("confirmation", [None, False, "true", 1])
def test_private_operations_require_explicit_boolean_confirmation(client, mock_factory, confirmation, action):
    payload = dict(skill_name="sample", category="cost", etag="v1", proposal_id="one")
    if confirmation is not None:
        payload[f"confirm_{action}"] = confirmation
    assert client.post(f"/api/skill-factory/{action}", json=payload).status_code == 422
    assert not mock_factory.method_calls


@pytest.mark.parametrize("action", ["promote", "reject", "retire", "share", "withdraw"])
def test_mutations_require_reviewed_revision(client, mock_factory, action):
    url = f"/api/skill-factory/{action}"
    payload: dict = dict(skill_name="sample", category="cost", etag="v1")
    if action != "retire":
        payload["proposal_id"] = "one"
    if action in ("share", "withdraw"):
        payload[f"confirm_{action}"] = True
    for missing in payload:
        incomplete = {key: value for key, value in payload.items() if key != missing}
        assert client.post(url, json=incomplete).status_code == 422
    assert not mock_factory.method_calls


def test_storage_error_is_not_an_empty_list(client, mock_factory):
    mock_factory.list_proposed_skills.side_effect = RuntimeError("private details")
    response = client.get("/api/skill-factory/proposed")
    assert response.status_code == 503 and "private details" not in response.text


def test_review_to_retirement_uses_one_approved_snapshot(client, tmp_path, monkeypatch):
    from api.skills_routes import router
    from services import skill_catalog, skill_store
    from services.owner_context import owner_context
    from services.skill_factory import SkillFactory

    client.app.include_router(router)
    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    monkeypatch.setattr(skill_store, "_store", skill_store.SQLiteSkillStore(tmp_path / "skills.db"))
    factory = SkillFactory(llm_caller=lambda prompt: "# Reviewed instructions")
    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", lambda: factory)
    with owner_context("writer", "team-one"):
        assert factory.propose_skill(skill_name="check-cost", category="cost", description="Review",
                                     workflow_steps=["Query"], examples=[], tags=[], reason="Repeated")["success"]
        private, = client.get("/api/skill-factory/proposed").json()["proposed"]
        reviewed = {key: private[key] for key in ("skill_name", "category", "proposal_id", "etag")}
        assert client.post("/api/skill-factory/share", json=dict(reviewed, confirm_share=True)).status_code == 200
    with owner_context("reviewer", "team-one"):
        preview, = client.get("/api/skill-factory/proposed").json()["proposed"]
        assert preview["content"].endswith("# Reviewed instructions\n")
        assert preview["reason"] == "Repeated" and preview["proposer"] == "writer"
        payload = {key: preview[key] for key in ("skill_name", "category", "proposal_id", "etag")}
        before = client.get("/api/skills/").json()
        assert all(entry["name"] != "check-cost" for entry in before["skills"])
        assert client.post("/api/skill-factory/promote", json=dict(payload, etag="old")).status_code == 409
        assert client.post("/api/skill-factory/promote", json=payload).status_code == 200
        assert client.post("/api/skill-factory/reject", json=payload).status_code == 409
        after = client.get("/api/skills/").json()
        live, = [entry for entry in after["skills"] if entry["name"] == "check-cost"]
        assert after["count"] == before["count"] + 1
        assert client.get("/api/skills/health").json()["skills_loaded"] == before["count"]
        store = skill_store.get_skill_store()
        revised = preview["content"].replace("Reviewed instructions", "Corrected instructions")
        store.propose_update(name="check-cost", content=revised, reason="Missing step")
        listing = client.get("/api/skill-factory/proposed").json()
        update, = listing["proposed"]
        runtime, = listing["active"]
        assert runtime["etag"] == live["etag"] and runtime["skill_name"] == "check-cost"
        assert runtime["builtin_override"] is False and update["private_draft"] is False
        assert update["base_content"] == preview["content"] and update["content"] == revised
        assert update["action"] == "update" and update["reason"] == "Missing step"
        assert "-# Reviewed instructions\n+# Corrected instructions" in update["diff"]
        assert client.post("/api/skill-factory/retire", json=payload).status_code == 409
        assert client.post("/api/skill-factory/retire", json=dict(payload, etag=live["etag"])).status_code == 200
        reviewed = {key: update[key] for key in payload}
        assert client.post("/api/skill-factory/promote", json=reviewed).status_code == 409
        assert client.post("/api/skill-factory/reject", json=reviewed).status_code == 200
        assert client.get("/api/skills/").json() == before
