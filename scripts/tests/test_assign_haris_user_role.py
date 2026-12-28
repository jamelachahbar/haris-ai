"""Offline tests for automatic Entra app-role assignment."""

from pathlib import Path

import pytest

with pytest.MonkeyPatch.context() as monkeypatch:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    import assign_haris_user_role as hook


USER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
SERVICE_PRINCIPAL_ID = "a1b2c3d4-0000-4000-8000-000000000002"
ROLE_ID = "3082b6e8-16b6-5be8-9db4-336b13b1b99e"


def test_explicit_user_id_works_for_noninteractive_deployment(monkeypatch):
    monkeypatch.setattr(
        hook, "command", lambda *args: pytest.fail("Unexpected CLI call")
    )
    assert hook.resolve_user_id({"HARIS_USER_OBJECT_ID": USER_ID.upper()}) == USER_ID


def test_json_command_does_not_pass_az_flags_to_azd(monkeypatch):
    calls = []

    def fake_command(cli, *arguments):
        calls.append((cli, arguments))
        return '{"AZURE_ENV_NAME":"test"}'

    monkeypatch.setattr(hook, "command", fake_command)
    assert hook.json_command("azd", "env", "get-values")["AZURE_ENV_NAME"] == "test"
    assert calls == [("azd", ("env", "get-values", "--output", "json"))]


def test_noninteractive_deployment_requires_explicit_user_id(monkeypatch):
    monkeypatch.setattr(
        hook, "json_command", lambda *args: {"user": {"type": "servicePrincipal"}}
    )
    with pytest.raises(RuntimeError, match="HARIS_USER_OBJECT_ID"):
        hook.resolve_user_id({})


def test_existing_assignment_is_idempotent(monkeypatch):
    calls = []

    def graph_json(token, method, url, body=None):
        calls.append((method, body))
        return {"value": [{"principalId": USER_ID, "appRoleId": ROLE_ID}]} if method == "GET" else {}

    monkeypatch.setattr(hook, "graph_json", graph_json)
    assert not hook.ensure_role_assignment("token", SERVICE_PRINCIPAL_ID, USER_ID, ROLE_ID)
    assert calls == [("GET", None)]


def test_missing_assignment_is_created_and_verified(monkeypatch):
    assignments = []
    calls = []

    def graph_json(token, method, url, body=None):
        calls.append(method)
        if method == "POST":
            assignments.append(body)
            return body
        return {
            "value": [
                {
                    "principalId": assignment["principalId"],
                    "appRoleId": assignment["appRoleId"],
                }
                for assignment in assignments
            ]
        }

    monkeypatch.setattr(hook, "graph_json", graph_json)
    assert hook.ensure_role_assignment("token", SERVICE_PRINCIPAL_ID, USER_ID, ROLE_ID)
    assert calls == ["GET", "POST", "GET"]
    assert assignments == [{
        "principalId": USER_ID,
        "resourceId": SERVICE_PRINCIPAL_ID,
        "appRoleId": ROLE_ID,
    }]


def test_assignment_lookup_follows_graph_pagination(monkeypatch):
    page = 0

    def graph_json(token, method, url, body=None):
        nonlocal page
        page += 1
        if page == 1:
            return {"value": [], "@odata.nextLink": "https://graph.microsoft.com/next"}
        return {"value": [{"principalId": USER_ID, "appRoleId": ROLE_ID}]}

    monkeypatch.setattr(hook, "graph_json", graph_json)
    assert hook.has_role_assignment("token", SERVICE_PRINCIPAL_ID, USER_ID, ROLE_ID)
    assert page == 2


def test_missing_entra_api_output_skips_assignment(monkeypatch, capsys):
    monkeypatch.setattr(hook, "read_environment", lambda: {"entraApiClientId": ""})
    assert hook.main() == 0
    assert "Entra sign-in is disabled" in capsys.readouterr().out