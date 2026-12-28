"""
Regression suite for the download/export tooling.

Covers user_functions/download_generator.py + utils/file_generator.py +
the GET /api/download/{filename} endpoint in api/routes.py.
"""
import csv
import io
import json
import os
from types import SimpleNamespace
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from user_functions.download_generator import (
    generate_resource_download,
    generate_azure_resource_csv,
    generate_azure_resource_json,
)
from utils.file_generator import generate_downloadable_file, get_download_url, make_download_token
from api.routes import router as api_router
from auth.dependencies import get_current_user, get_optional_user
from auth.models import UserSession
from user_functions import download_generator
from user_functions.resource_graph import query_resource_graph


BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOWNLOAD_DIR = os.path.join(BACKEND_DIR, "private", "downloads")


@pytest.fixture(autouse=True)
def signing_secret(monkeypatch):
    monkeypatch.setenv("DOWNLOAD_TOKEN_SECRET", "test-only-signing-secret")


@pytest.fixture
def sample_resources():
    return [
        {"id": f"/sub/x/rg/r{i}", "name": f"res{i}", "type": "Microsoft.Compute/virtualMachines",
         "location": "eastus", "cost": 12.5 * i}
        for i in range(1, 6)
    ]


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(api_router)

    def fake_user():
        return UserSession(
            user_id="u1", username="tester",
            expires_at=datetime.utcnow() + timedelta(hours=1),
        )

    app.dependency_overrides[get_current_user] = fake_user
    app.dependency_overrides[get_optional_user] = fake_user
    return TestClient(app)


@pytest.fixture
def anon_client():
    """Client with no authenticated session — exercises the token path."""
    app = FastAPI()
    app.include_router(api_router)
    app.dependency_overrides[get_optional_user] = lambda: None
    return TestClient(app)


# ------------- generate_resource_download -------------

def test_generate_csv_returns_success(sample_resources):
    result = json.loads(generate_resource_download(sample_resources, "csv"))
    assert result["success"] is True
    assert result["record_count"] == 5
    assert result["filename"].endswith(".csv")
    assert "/api/download/" in result["download_url"]


def test_generate_json_returns_success(sample_resources):
    result = json.loads(generate_resource_download(sample_resources, "json"))
    assert result["success"] is True
    assert result["record_count"] == 5
    assert result["filename"].endswith(".json")


def test_generate_empty_data_fails():
    result = json.loads(generate_resource_download([], "csv"))
    assert result["success"] is False
    assert "error" in result


# ------------- file content correctness -------------

def test_csv_content_matches_input(sample_resources):
    result = json.loads(generate_resource_download(sample_resources, "csv"))
    path = os.path.join(DOWNLOAD_DIR, result["filename"])
    with open(path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 5
    assert set(rows[0].keys()) == set(sample_resources[0].keys())


def test_json_content_matches_input(sample_resources):
    result = json.loads(generate_resource_download(sample_resources, "json"))
    path = os.path.join(DOWNLOAD_DIR, result["filename"])
    with open(path, encoding="utf-8") as f:
        loaded = json.load(f)
    # cost will round-trip as float; compare normalized
    assert len(loaded) == 5
    assert loaded[0]["name"] == sample_resources[0]["name"]


# ------------- filename uniqueness & session tracking -------------

def test_filename_unique_back_to_back(sample_resources):
    a = json.loads(generate_resource_download(sample_resources, "csv"))["filename"]
    b = json.loads(generate_resource_download(sample_resources, "csv"))["filename"]
    assert a != b


def test_session_id_tracked(sample_resources):
    sid = "sess-xyz-123"
    result = json.loads(generate_resource_download(sample_resources, "csv", session_id=sid))
    assert result["session_id"] == sid


# ------------- download endpoint -------------

def test_download_endpoint_returns_csv(client, sample_resources):
    info = json.loads(generate_resource_download(sample_resources, "csv"))
    resp = client.get(f"/api/download/{info['filename']}")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "name" in body
    assert "res1" in body


def test_download_endpoint_returns_json(client, sample_resources):
    info = json.loads(generate_resource_download(sample_resources, "json"))
    resp = client.get(f"/api/download/{info['filename']}")
    assert resp.status_code == 200
    data = json.loads(resp.content.decode("utf-8"))
    assert len(data) == 5


# ------------- path traversal -------------

def test_download_rejects_path_traversal(client):
    # Plain ../ — Starlette/HTTP collapses but the param itself may contain it
    resp = client.get("/api/download/..%2F..%2Fetc%2Fpasswd")
    # Must NOT return 200 with foreign file contents
    assert resp.status_code in (403, 404, 400)


def test_download_missing_file_returns_404(client):
    resp = client.get("/api/download/does_not_exist_xyz.csv")
    assert resp.status_code == 404


# ------------- signed-token auth (direct browser links) -------------

def test_download_with_valid_token_succeeds(anon_client, sample_resources):
    info = json.loads(generate_resource_download(sample_resources, "csv"))
    token = make_download_token(info["filename"])
    resp = anon_client.get(f"/api/download/{info['filename']}?token={token}")
    assert resp.status_code == 200
    assert "res1" in resp.content.decode("utf-8")


def test_download_without_token_or_session_is_401(anon_client, sample_resources):
    info = json.loads(generate_resource_download(sample_resources, "csv"))
    resp = anon_client.get(f"/api/download/{info['filename']}")
    assert resp.status_code == 401


def test_download_with_tampered_token_is_401(anon_client, sample_resources):
    info = json.loads(generate_resource_download(sample_resources, "csv"))
    resp = anon_client.get(f"/api/download/{info['filename']}?token=9999999999.forgedsig")
    assert resp.status_code == 401


def test_download_token_bound_to_filename(anon_client, sample_resources):
    info = json.loads(generate_resource_download(sample_resources, "csv"))
    other = json.loads(generate_resource_download(sample_resources, "json"))
    token = make_download_token(info["filename"])
    # Token for the CSV must not authorize the JSON file.
    resp = anon_client.get(f"/api/download/{other['filename']}?token={token}")
    assert resp.status_code == 401


# ------------- bounded Advisor JSON export -------------

def test_generate_advisor_recommendations_json_279_rows(monkeypatch):
    first = [
        {
            "name": f"advisor-{i}",
            "properties": {
                "recommendationTypeId": f"type-{i}",
                "impact": "High",
                "shortDescription": {"problem": "Reduce waste"},
                "extendedProperties": {"savingsAmount": "10", "savingsCurrency": "USD"},
                "resourceMetadata": {"resourceId": f"/subscriptions/sub/resource/i{i}"},
            },
        }
        for i in range(279)
    ]
    calls = []

    class FakeClient:
        def resources(self, request):
            calls.append(request)
            return SimpleNamespace(data=first, skip_token=None)

    monkeypatch.setattr(download_generator, "get_subscriptions", lambda: ["sub-1"])
    monkeypatch.setattr(download_generator, "get_resource_graph_client", lambda: FakeClient())
    result = json.loads(download_generator.generate_advisor_recommendations_json())

    assert result["success"] is True
    assert result["record_count"] == 279
    assert set(result) == {"success", "filename", "download_url", "record_count"}
    assert calls and "advisorresources" in calls[0].query
    path = os.path.join(DOWNLOAD_DIR, result["filename"])
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    assert len(rows) == 279
    assert set(rows[0]) == {"recommendationId", "category", "impact", "problem", "annualSavings", "savingsCurrency", "impactedResourceId"}
    assert rows[0]["annualSavings"] == 120.0


def test_generate_advisor_recommendations_no_subscriptions(monkeypatch):
    monkeypatch.setattr(download_generator, "get_subscriptions", lambda: [])
    result = json.loads(download_generator.generate_advisor_recommendations_json())
    assert result["success"] is False
    assert "subscription" in result["error"].lower()


def test_generate_advisor_recommendations_sanitizes_errors(monkeypatch):
    monkeypatch.setattr(download_generator, "get_subscriptions", lambda: ["sub-1"])

    class BrokenClient:
        def resources(self, request):
            raise RuntimeError("credential=secret; connectionString=raw-secret")

    monkeypatch.setattr(download_generator, "get_resource_graph_client", lambda: BrokenClient())
    result = json.loads(download_generator.generate_advisor_recommendations_json())
    assert result["success"] is False
    assert "secret" not in json.dumps(result).lower()
    assert "credential" not in json.dumps(result).lower()


def test_query_resource_graph_preview_is_bounded(monkeypatch):
    rows = [{"id": str(i)} for i in range(100)]
    monkeypatch.setattr("user_functions.resource_graph.get_subscriptions", lambda: ["sub-1"])
    monkeypatch.setattr("user_functions.resource_graph.get_resource_graph_client", lambda: SimpleNamespace(resources=lambda request: SimpleNamespace(data=rows)))
    result = json.loads(query_resource_graph("resources"))
    assert len(result["preview"]) == 25


def test_query_resource_graph_generate_file_omits_preview(monkeypatch):
    rows = [{"id": str(i)} for i in range(30)]
    monkeypatch.setattr("user_functions.resource_graph.get_subscriptions", lambda: ["sub-1"])
    monkeypatch.setattr("user_functions.resource_graph.get_resource_graph_client", lambda: SimpleNamespace(resources=lambda request: SimpleNamespace(data=rows)))
    result = json.loads(query_resource_graph("resources", generate_file=True, file_format="json"))
    assert "preview" not in result
    assert result["download_url"]
