"""Preflight hub: OIDC-authenticated ingest from workflows, views for Haris users."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from api import preflight_routes  # noqa: E402
from auth.dependencies import get_current_user  # noqa: E402
from services.preflight_hub import context as ctx  # noqa: E402
from services.preflight_hub import oidc  # noqa: E402
from services.preflight_hub.store import InMemoryPreflightStore, JsonPreflightStore, set_preflight_store  # noqa: E402

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
USER = {"user_id": "u1", "username": "jamel", "role": "admin"}


class FakeJwks:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": self.key.public_key()})()


def token(repo="jamelachahbar/haris-ai", aud="haris-preflight", key=KEY, exp_in=300, **extra):
    now = int(time.time())
    claims = {"iss": oidc.ISSUER, "aud": aud, "iat": now, "nbf": now, "exp": now + exp_in, "repository": repo,
              "repository_owner": repo.split("/")[0], "sha": "abc123", "ref": "refs/pull/26/merge",
              "run_id": "42", "workflow": "Haris Preflight", "event_name": "pull_request", "actor": "jamel", **extra}
    return jwt.encode(claims, key, algorithm="RS256")


REPORT = {
    "schema": "preflight/v1", "currency": "USD", "status": "ok", "summary": "−$650.43/mo in dev",
    "generated_at": "2026-11-13T21:00:00Z", "tier": "static",
    "environments": [{"name": "dev", "status": "ok", "reasons": [], "base": {"monthly": 1000.0},
                      "head": {"monthly": 349.57}, "delta": -650.43,
                      "changes": [{"address": "containerApp", "name": "containerAppAPI", "type": "microsoft.app/containerapps",
                                   "action": "changed", "delta": -216.81, "before": {"monthly": 216.81, "basis": "exact"},
                                   "after": {"monthly": 0, "basis": "exact"}},
                                  {"address": "x", "action": "unchanged"}]}],
}
FINDINGS = {"currency": "USD", "ref": "jamelachahbar/haris-ai@main",
            "totals": {"findings": 2, "potential_monthly_saving": 689.85, "auto_fixable_monthly_saving": 650.43},
            "environments": [{"name": "prod", "monthly": 1200}, {"name": "dev", "monthly": 1000}],
            "findings": [{"rule": "scale-to-zero-nonprod", "title": "Let containerAppAPI scale to zero", "saving": 216.81,
                          "fix": "auto", "environment": "dev", "secret_param": "should not be stored"}]}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_ALLOWED_REPOS", "jamelachahbar/*")
    monkeypatch.setenv("PREFLIGHT_MODE", "public")
    monkeypatch.setattr(oidc, "get_jwks_client", lambda: FakeJwks(KEY))
    set_preflight_store(InMemoryPreflightStore())
    ctx.set_context_provider(None)
    app = FastAPI()
    app.include_router(preflight_routes.router)
    app.dependency_overrides[get_current_user] = lambda: USER
    with TestClient(app) as c:
        yield c
    set_preflight_store(None)


def auth(t):
    return {"Authorization": f"Bearer {t}"}


def review_body(number=26, **pr):
    return {"kind": "review", "report": REPORT, "run_url": "https://github.com/run/1",
            "pull_request": {"number": number, "title": "Let container apps scale to zero",
                             "url": f"https://github.com/jamelachahbar/haris-ai/pull/{number}",
                             "head_ref": "preflight/fix-scale-to-zero-nonprod", **pr}}


class TestAuth:
    def test_valid_token_is_accepted(self, client):
        r = client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        assert r.status_code == 200 and r.json()["id"] == "review|jamelachahbar~haris-ai|26"

    @pytest.mark.parametrize("bad", [
        token(aud="someone-else"), token(key=OTHER_KEY), token(exp_in=-120), token(repo="evil/repo"), "not-a-jwt"])
    def test_invalid_tokens_are_rejected(self, client, bad):
        assert client.post("/api/preflight/ingest", json=review_body(), headers=auth(bad)).status_code == 401

    def test_missing_header_and_disabled_ingest(self, client, monkeypatch):
        assert client.post("/api/preflight/ingest", json=review_body()).status_code == 401
        monkeypatch.setenv("PREFLIGHT_ALLOWED_REPOS", "")
        assert client.post("/api/preflight/ingest", json=review_body(), headers=auth(token())).status_code == 401

    def test_repository_comes_from_the_token_not_the_body(self, client):
        body = {**review_body(), "repo": "jamelachahbar/other"}
        client.post("/api/preflight/ingest", json=body, headers=auth(token()))
        overview = client.get("/api/preflight/overview").json()
        assert [r["repo"] for r in overview["repositories"]] == ["jamelachahbar/haris-ai"]


class TestIngestAndViews:
    def test_review_scan_merge_and_overview(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        client.post("/api/preflight/ingest", json={"kind": "scan", "findings": FINDINGS}, headers=auth(token()))
        r = client.post("/api/preflight/ingest", headers=auth(token()),
                        json={"kind": "merged", "pull_request": {"number": 26, "merged_at": "2026-11-14T09:00:00Z"}})
        assert r.json()["accepted"]
        data = client.get("/api/preflight/overview").json()
        repo = data["repositories"][0]
        assert repo["potential"] == 689.85 and repo["auto"] == 650.43 and repo["fix_prs"] == {"open": 0, "merged": 1}
        assert data["reviews"][0]["fix_rule"] == "scale-to-zero-nonprod" and data["reviews"][0]["merged"]
        assert data["totals"]["accuracy"] == {"verified": 0, "awaiting": 1, "median_error_percent": None,
                                              "enabled": False}

    def test_accuracy_reports_verification_state(self, client, monkeypatch):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        client.post("/api/preflight/ingest", headers=auth(token()), json={"kind": "merged", "pull_request": {"number": 26}})
        monkeypatch.setenv("PREFLIGHT_VERIFY_ENABLED", "true")
        assert client.get("/api/preflight/overview").json()["totals"]["accuracy"]["enabled"] is True
        preflight_routes.get_preflight_store().upsert({
            "id": "verification|jamelachahbar~haris-ai|26", "docType": "verification",
            "repo": "jamelachahbar/haris-ai", "number": 26, "received_at": "1", "status": "verified",
            "error_percent": -8.0})
        accuracy = client.get("/api/preflight/overview").json()["totals"]["accuracy"]
        assert accuracy["awaiting"] == 0 and accuracy["verified"] == 1 and accuracy["median_error_percent"] == 8.0

    def test_stored_documents_are_compact(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        client.post("/api/preflight/ingest", json={"kind": "scan", "findings": FINDINGS}, headers=auth(token()))
        detail = client.get("/api/preflight/repos/jamelachahbar/haris-ai").json()
        assert "secret_param" not in detail["scan"]["findings"][0]
        assert [c["action"] for c in detail["reviews"][0]["changes"]] == ["changed"]  # unchanged dropped

    def test_rerun_never_unmerges(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        client.post("/api/preflight/ingest", json={"kind": "merged", "pull_request": {"number": 26}}, headers=auth(token()))
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        assert client.get("/api/preflight/overview").json()["reviews"][0]["merged"]

    def test_bad_requests(self, client):
        assert client.post("/api/preflight/ingest", json={"kind": "nope"}, headers=auth(token())).status_code == 400
        assert client.post("/api/preflight/ingest", json={"kind": "review", "report": {}},
                           headers=auth(token())).status_code == 400
        assert client.post("/api/preflight/ingest", content=b"x" * (4 * 1024 * 1024 + 1),
                           headers=auth(token())).status_code == 413

    def test_views_need_the_feature(self, client, monkeypatch):
        monkeypatch.setenv("PREFLIGHT_MODE", "off")
        assert client.get("/api/preflight/overview").status_code == 404

    def test_unknown_repo_is_404(self, client):
        assert client.get("/api/preflight/repos/a/b").status_code == 404


class TestDelegatedScans:
    def test_central_repo_reports_scans_for_others_only_when_trusted(self, client, monkeypatch):
        central = token(repo="jamelachahbar/finops-central")
        body = {"kind": "scan", "findings": FINDINGS, "repository": "jamelachahbar/haris-ai"}
        assert client.post("/api/preflight/ingest", json=body, headers=auth(central)).status_code == 403
        monkeypatch.setenv("PREFLIGHT_DELEGATED_REPORTERS", "jamelachahbar/finops-central")
        r = client.post("/api/preflight/ingest", json=body, headers=auth(central))
        assert r.json()["id"] == "scan|jamelachahbar~haris-ai"
        outside = {**body, "repository": "evil/repo"}
        assert client.post("/api/preflight/ingest", json=outside, headers=auth(central)).status_code == 403

    def test_reviews_are_never_delegated(self, client, monkeypatch):
        monkeypatch.setenv("PREFLIGHT_DELEGATED_REPORTERS", "jamelachahbar/finops-central")
        body = {**review_body(), "repository": "jamelachahbar/haris-ai"}
        r = client.post("/api/preflight/ingest", json=body, headers=auth(token(repo="jamelachahbar/finops-central")))
        assert r.json()["id"] == "review|jamelachahbar~finops-central|26"


class TestContext:
    def test_default_provider_explains_it_is_not_configured(self, client):
        r = client.post("/api/preflight/context", json={"resources": [{"type": "microsoft.app/containerapps"}]},
                        headers=auth(token()))
        assert r.status_code == 200 and r.json()["observed"] == {} and "not configured" in r.json()["notes"][0]

    def test_provider_failure_degrades_to_tier_one(self, client):
        class Broken:
            def build(self, identity, request):
                raise RuntimeError("boom")

        ctx.set_context_provider(Broken())
        r = client.post("/api/preflight/context", json={}, headers=auth(token()))
        assert r.status_code == 200 and "RuntimeError" in r.json()["notes"][0]

    def test_provider_sees_the_token_repository(self, client):
        seen = {}

        class Echo:
            def build(self, identity, request):
                seen["repo"], seen["n"] = identity.repository, len(request["resources"])
                return {"observed": {"logAnalytics": {"ingestion_gb_per_day": 1.8}}, "notes": []}

        ctx.set_context_provider(Echo())
        r = client.post("/api/preflight/context", json={"resources": [{"name": "a"}] * 3}, headers=auth(token()))
        assert r.json()["observed"]["logAnalytics"]["ingestion_gb_per_day"] == 1.8
        assert seen == {"repo": "jamelachahbar/haris-ai", "n": 3}


def test_json_store_round_trip(tmp_path):
    store = JsonPreflightStore(tmp_path / "p.json")
    store.upsert({"id": "scan|a~b", "docType": "scan", "repo": "a/b", "received_at": "1"})
    again = JsonPreflightStore(tmp_path / "p.json")
    assert again.get("a/b", "scan|a~b")["docType"] == "scan" and again.get("c/d", "scan|a~b") is None


# ── Review fixes: CSRF, ids, merge spoofing, malformed scans, links, mode, size, viewers ──

FORBIDDEN_ID_CHARS = set("/\\?#")


class TestCsrf:
    @pytest.fixture
    def csrf_client(self, monkeypatch):
        from auth.csrf_middleware import CSRFMiddleware

        monkeypatch.setenv("PREFLIGHT_ALLOWED_REPOS", "jamelachahbar/*")
        monkeypatch.setenv("PREFLIGHT_MODE", "public")
        monkeypatch.setattr(oidc, "get_jwks_client", lambda: FakeJwks(KEY))
        set_preflight_store(InMemoryPreflightStore())
        ctx.set_context_provider(None)
        app = FastAPI()
        app.add_middleware(CSRFMiddleware, required_header="X-Requested-With")  # as in main.py
        app.include_router(preflight_routes.router)
        app.dependency_overrides[get_current_user] = lambda: USER
        with TestClient(app) as c:
            yield c
        set_preflight_store(None)

    def test_workflow_endpoints_need_only_the_bearer_token(self, csrf_client):
        r = csrf_client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        assert r.status_code == 200 and r.json()["accepted"]
        r = csrf_client.post("/api/preflight/context", json={}, headers=auth(token()))
        assert r.status_code == 200

    def test_cookie_endpoint_stays_protected(self, csrf_client):
        r = csrf_client.post("/api/preflight/verify/run")
        assert r.status_code == 403 and "CSRF" in r.json()["detail"]


class TestIds:
    def test_generated_ids_are_cosmos_safe(self, client, monkeypatch):
        from services.preflight_hub.store import doc_id

        ids = [client.post("/api/preflight/ingest", json=review_body(), headers=auth(token())).json()["id"],
               client.post("/api/preflight/ingest", json={"kind": "scan", "findings": FINDINGS},
                           headers=auth(token())).json()["id"],
               doc_id("verification", "Owner/Repo.Name", 7), doc_id("preflight", "a/b", 1),
               doc_id("scan", "we?ird#/re\\po")]
        for value in ids:
            assert not FORBIDDEN_ID_CHARS & set(value), value
        assert ids[0] == "review|jamelachahbar~haris-ai|26"
        stored = preflight_routes.get_preflight_store().get("jamelachahbar/haris-ai", ids[0])
        assert stored["repo"] == "jamelachahbar/haris-ai" and stored["number"] == 26


class TestMergeSpoofing:
    def _review(self, client):
        return preflight_routes.get_preflight_store().get(
            "jamelachahbar/haris-ai", "review|jamelachahbar~haris-ai|26")

    def test_review_cannot_mark_itself_merged(self, client):
        body = review_body(merged=True, merged_at="2020-01-01T00:00:00Z")
        assert client.post("/api/preflight/ingest", json=body, headers=auth(token())).status_code == 200
        doc = self._review(client)
        assert doc["merged"] is False and doc["merged_at"] is None

    def test_review_keeps_the_stored_merge(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        client.post("/api/preflight/ingest", headers=auth(token()),
                    json={"kind": "merged", "pull_request": {"number": 26, "merged_at": "2026-11-14T09:00:00Z"}})
        client.post("/api/preflight/ingest", json=review_body(merged=False, merged_at=None), headers=auth(token()))
        doc = self._review(client)
        assert doc["merged"] and doc["merged_at"].startswith("2026-11-14T09:00:00")

    @pytest.mark.parametrize("claims", [
        {"event_name": "push", "ref": "refs/heads/main"},
        {"event_name": "workflow_dispatch", "ref": "refs/pull/26/merge"},
        {"event_name": "pull_request", "ref": "refs/pull/27/merge"},
        {"event_name": "pull_request_target", "ref": "refs/heads/main"},
    ])
    def test_merge_needs_a_pull_request_token_for_that_pr(self, client, claims):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        r = client.post("/api/preflight/ingest", json={"kind": "merged", "pull_request": {"number": 26}},
                        headers=auth(token(**claims)))
        assert r.status_code == 403
        assert self._review(client)["merged"] is False

    def test_merge_from_pull_request_target_merge_ref_is_accepted(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        r = client.post("/api/preflight/ingest", json={"kind": "merged", "pull_request": {"number": 26}},
                        headers=auth(token(event_name="pull_request_target")))
        assert r.status_code == 200 and self._review(client)["merged"]

    @pytest.mark.parametrize("claims", [{"event_name": "push", "ref": "refs/heads/main"},
                                        {"event_name": "schedule", "ref": "refs/heads/main"},
                                        {"event_name": "pull_request", "ref": "refs/pull/99/merge"}])
    def test_reviews_only_from_pull_request_events_for_that_pr(self, client, claims):
        assert client.post("/api/preflight/ingest", json=review_body(),
                           headers=auth(token(**claims))).status_code == 403

    def test_head_ref_comes_from_the_token(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token(head_ref="feature/other")))
        doc = self._review(client)
        assert doc["head_ref"] == "feature/other" and doc["fix_rule"] is None
        client.post("/api/preflight/ingest", json=review_body(head_ref="feature/x"),
                    headers=auth(token(head_ref="preflight/fix-scale-to-zero-nonprod")))
        assert self._review(client)["fix_rule"] == "scale-to-zero-nonprod"

    def test_head_ref_from_the_body_never_merges(self, client):
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        doc = self._review(client)
        assert doc["fix_rule"] == "scale-to-zero-nonprod" and doc["merged"] is False


class TestMalformedScans:
    BAD = {"currency": {"x": 1}, "ref": ["main"], "generated": 5,
           "totals": {"findings": {"n": 1}, "potential_monthly_saving": "NaN", "auto_fixable_monthly_saving": [1],
                      "extra": "x" * 10_000},
           "environments": ["prod", 3, None, {"name": {"a": 1}, "monthly": "abc"}, {"name": "dev", "monthly": {"a": 1}},
                            {"name": "ok", "monthly": "12.5", "junk": "y"}],
           "findings": ["bad", {"rule": {"x": 1}, "saving": "inf", "line": "seven", "detail": "d" * 50_000}]}

    def test_malformed_scan_does_not_break_the_overview(self, client):
        assert client.post("/api/preflight/ingest", json={"kind": "scan", "findings": self.BAD},
                           headers=auth(token())).status_code == 200
        client.post("/api/preflight/ingest", json=review_body(), headers=auth(token()))
        r = client.get("/api/preflight/overview")
        assert r.status_code == 200
        row = r.json()["repositories"][0]
        assert row["monthly"] == 12.5 and row["potential"] == 0.0 and row["findings"] == 1
        scan = client.get("/api/preflight/repos/jamelachahbar/haris-ai").json()["scan"]
        assert set(scan["totals"]) == {"potential_monthly_saving", "auto_fixable_monthly_saving", "findings"}
        assert all(set(e) == {"name", "stage", "monthly", "priced", "billable"} for e in scan["environments"])
        assert scan["findings"][0]["rule"] is None and len(scan["findings"][0]["detail"]) <= 1000

    def test_legacy_malformed_documents_are_tolerated(self, client):
        store = preflight_routes.get_preflight_store()
        store.upsert({"id": "scan|x~y", "docType": "scan", "repo": "x/y", "received_at": "2",
                      "totals": "bogus", "environments": [1, "a", {"monthly": {"b": 2}}], "findings": "nope"})
        store.upsert({"id": "review|x~y|1", "docType": "review", "repo": "x/y", "received_at": "1",
                      "environments": "nope", "status": "review"})
        store.upsert({"id": "verification|x~y|1", "docType": "verification", "repo": "x/y", "received_at": "1",
                      "status": "verified", "kind": "fix", "realized_monthly_saving": "lots", "error_percent": {"a": 1}})
        r = client.get("/api/preflight/overview")
        assert r.status_code == 200 and r.json()["totals"]["repositories"] == 1


class TestLinks:
    def test_pr_and_run_urls_are_validated(self, client):
        body = {**review_body(url="javascript:alert(1)"), "run_url": "javascript:alert(document.cookie)"}
        client.post("/api/preflight/ingest", json=body, headers=auth(token()))
        doc = preflight_routes.get_preflight_store().get("jamelachahbar/haris-ai",
                                                         "review|jamelachahbar~haris-ai|26")
        assert doc["url"] == "https://github.com/jamelachahbar/haris-ai/pull/26" and doc["run_url"] == ""

    @pytest.mark.parametrize("url,kept", [
        ("https://github.com/jamelachahbar/haris-ai/actions/runs/1", True),
        ("https://github.com.evil.example/x", False), ("http://github.com/a/b", False),
        ("https://github.com@evil.example/x", False), ("https://github.com/a/b?x=<script>", False),
        ("https://evil.example/https://github.com/a", False)])
    def test_run_url(self, url, kept):
        assert documents_module().run_url(url) == (url if kept else "")

    def test_pr_url_is_always_for_the_token_repository(self, client):
        client.post("/api/preflight/ingest", json=review_body(url="https://github.com/evil/repo/pull/26"),
                    headers=auth(token()))
        doc = preflight_routes.get_preflight_store().get("jamelachahbar/haris-ai",
                                                         "review|jamelachahbar~haris-ai|26")
        assert doc["url"] == "https://github.com/jamelachahbar/haris-ai/pull/26"


def documents_module():
    from services.preflight_hub import documents

    return documents


class TestModeAndSize:
    @pytest.mark.parametrize("mode", ["off", "", "bogus"])
    def test_workflow_endpoints_are_404_when_off(self, client, monkeypatch, mode):
        monkeypatch.setenv("PREFLIGHT_MODE", mode)
        assert client.post("/api/preflight/ingest", json=review_body(), headers=auth(token())).status_code == 404
        assert client.post("/api/preflight/context", json={}, headers=auth(token())).status_code == 404

    def test_preview_accepts_reports(self, client, monkeypatch):
        monkeypatch.setenv("PREFLIGHT_MODE", "preview")
        assert client.post("/api/preflight/ingest", json=review_body(), headers=auth(token())).status_code == 200

    def test_content_length_is_rejected_before_reading(self):
        import asyncio

        from fastapi import HTTPException
        from starlette.requests import Request

        async def receive():
            raise AssertionError("the body must not be read")

        request = Request({"type": "http", "method": "POST", "path": "/api/preflight/ingest",
                           "headers": [(b"content-length", str(5 * 1024 * 1024).encode())]}, receive)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(preflight_routes._json_body(request))
        assert exc.value.status_code == 413

    def test_stored_documents_stay_well_under_the_cosmos_limit(self, client):
        big = "x" * 1000  # request bodies stay under the 4 MB limit; stored docs must stay under 1 MB
        env = {"name": big, "status": big, "reasons": [big] * 50, "delta": 1,
               "changes": [{"address": big, "name": big, "type": big, "action": "added", "delta": 1,
                            "after": {"monthly": 1, "summary": big, "basis": big, "service": big}}] * 120}
        report = {**REPORT, "summary": big, "environments": [env] * 3}
        body = {"kind": "review", "report": report, "pull_request": {"number": 26, "title": big, "author": big}}
        assert client.post("/api/preflight/ingest", json=body, headers=auth(token())).status_code == 200
        big = "y" * 500
        findings = {"findings": [{k: big for k in ("rule", "title", "detail", "tradeoff", "reason", "change", "file",
                                                   "address", "resource", "type", "group", "environment")}] * 500}
        assert client.post("/api/preflight/ingest", json={"kind": "scan", "findings": findings},
                           headers=auth(token())).status_code == 200
        import json as _json

        from services.preflight_hub.documents import MAX_DOC_BYTES

        for doc in preflight_routes.get_preflight_store()._docs.values():
            assert len(_json.dumps(doc)) <= MAX_DOC_BYTES


class TestViewers:
    def _seed(self, client):
        for repo in ("jamelachahbar/haris-ai", "jamelachahbar/other"):
            client.post("/api/preflight/ingest", json={"kind": "scan", "findings": FINDINGS},
                        headers=auth(token(repo=repo)))

    def test_unset_shows_every_repository(self, client, monkeypatch):
        monkeypatch.delenv("PREFLIGHT_VIEWERS", raising=False)
        self._seed(client)
        assert len(client.get("/api/preflight/overview").json()["repositories"]) == 2

    def test_viewers_map_limits_repositories(self, client, monkeypatch):
        import json as _json

        self._seed(client)
        monkeypatch.setenv("PREFLIGHT_VIEWERS", _json.dumps({"jamelachahbar/haris-*": ["u1"],
                                                            "jamelachahbar/other": ["u2"]}))
        assert [r["repo"] for r in client.get("/api/preflight/overview").json()["repositories"]] == [
            "jamelachahbar/haris-ai"]
        assert client.get("/api/preflight/repos/jamelachahbar/haris-ai").status_code == 200
        assert client.get("/api/preflight/repos/jamelachahbar/other").status_code == 404

    def test_plain_text_viewers_map(self, client, monkeypatch):
        # The azd-friendly spelling: glob=ids;glob=ids (no JSON quoting through azd/Bicep).
        self._seed(client)
        monkeypatch.setenv("PREFLIGHT_VIEWERS", "jamelachahbar/haris-*=u1, u3;jamelachahbar/other=u2")
        assert [r["repo"] for r in client.get("/api/preflight/overview").json()["repositories"]] == [
            "jamelachahbar/haris-ai"]

    def test_user_in_no_entry_or_bad_json_sees_nothing(self, client, monkeypatch):
        self._seed(client)
        monkeypatch.setenv("PREFLIGHT_VIEWERS", '{"*": ["someone-else"]}')
        assert client.get("/api/preflight/overview").json()["repositories"] == []
        monkeypatch.setenv("PREFLIGHT_VIEWERS", "not json")
        assert client.get("/api/preflight/overview").json()["repositories"] == []
        assert client.get("/api/preflight/repos/jamelachahbar/other").status_code == 404


def test_json_store_rekeys_old_ids(tmp_path):
    import json as _json

    path = tmp_path / "p.json"
    path.write_text(_json.dumps([
        {"id": "review:a/b#3", "docType": "review", "repo": "a/b", "number": 3, "received_at": "1"},
        {"id": "scan:a/b", "docType": "scan", "repo": "a/b", "received_at": "1"}]))
    store = JsonPreflightStore(path)
    assert store.get("a/b", "review|a~b|3")["number"] == 3 and store.get("a/b", "scan|a~b")["docType"] == "scan"


class TestOverviewProjection:
    def test_receipt_uses_all_reviews_not_only_displayed_rows(self):
        documents = documents_module()
        reviews = [{"repo": "a/b", "received_at": "2026-11-13T21:00:00Z"} for _ in range(30)]
        reviews += [{"repo": "a/b", "received_at": "2026-11-14T01:00:00+02:00"},
                    {"repo": "a/b", "received_at": "2026-11-14T00:00:00+02:00"},
                    {"repo": "c/d", "received_at": "2026-11-15T00:00:00Z", "merged": True}]
        scans = [{"repo": "a/b", "received_at": "2026-11-12T00:00:00Z"}, {"repo": "scan/only"}]
        result = documents.overview(scans, reviews, [])
        repos = {r["repo"]: r for r in result["repositories"]}
        assert len(result["reviews"]) == 30
        assert repos["a/b"]["last_review_at"] == "2026-11-14T01:00:00+02:00"
        assert repos["a/b"]["scanned_at"] == "2026-11-12T00:00:00Z"
        assert repos["c/d"]["last_review_at"] == "2026-11-15T00:00:00Z"
        assert repos["c/d"]["scanned_at"] is None
        assert repos["c/d"]["pricing_coverage"] == {"priced": None, "billable": None}
        assert repos["scan/only"]["last_review_at"] is None

    @pytest.mark.parametrize("receipt", [None, "", "bad", "1", "2026-11-14", "2026-99-99T12:00:00Z",
                                         42, False, {}, [], "x" * 100])
    def test_bad_receipts_never_fall_back_to_generated_or_current_time(self, receipt):
        reviews = [{"repo": "a/b", "received_at": receipt, "generated_at": "2026-11-15T00:00:00Z"},
                   {"repo": "a/b"}, None, "bad", {"repo": []}]
        result = documents_module().overview([], reviews, [])
        assert result["repositories"][0]["last_review_at"] is None
        reviews.append({"repo": "a/b", "received_at": "2026-11-13T21:00:00Z"})
        assert documents_module().overview([], reviews, [])["repositories"][0]["last_review_at"] == (
            "2026-11-13T21:00:00Z")

    @pytest.mark.parametrize("environments,expected", [
        ([{"priced": 2, "billable": 3}, {"priced": 4, "billable": 5}], {"priced": 6, "billable": 8}),
        ([{"priced": 0, "billable": 0, "monthly": 123}], {"priced": 0, "billable": 0}),
        ([{"priced": 0, "billable": 5, "monthly": 0}], {"priced": 0, "billable": 5}),
        ([{"priced": 1, "billable": 1, "monthly": None}], {"priced": 1, "billable": 1}),
        ([{"priced": 1, "billable": 1}] * 50, {"priced": 50, "billable": 50}),
        (None, {"priced": None, "billable": None}),
        ([], {"priced": None, "billable": None}),
        ("bad", {"priced": None, "billable": None}),
        ({"priced": 1, "billable": 1}, {"priced": None, "billable": None}),
        ([{}], {"priced": None, "billable": None}),
        ([{"monthly": 0}], {"priced": None, "billable": None}),
        ([{"priced": 2, "billable": 1}], {"priced": None, "billable": None}),
        ([{"priced": 0, "billable": 0}, {}], {"priced": None, "billable": None}),
        ([{"priced": 0, "billable": 0}, "bad"], {"priced": None, "billable": None}),
        ([{"priced": 1, "billable": 1}] * 51, {"priced": None, "billable": None}),
    ])
    def test_scan_pricing_coverage(self, environments, expected):
        result = documents_module().overview([{"repo": "a/b", "environments": environments}], [], [])
        assert result["repositories"][0]["pricing_coverage"] == expected

    @pytest.mark.parametrize("key", ["priced", "billable"])
    @pytest.mark.parametrize("bad", [None, -1, 0.5, 1.0, True, "1", "NaN", float("inf"), {}, []])
    def test_invalid_scan_count_invalidates_both_aggregates(self, key, bad):
        env = {"priced": 1, "billable": 2, key: bad}
        scan = {"repo": "a/b", "environments": [{"priced": 1, "billable": 2}, env]}
        result = documents_module().overview([scan], [], [])
        assert result["repositories"][0]["pricing_coverage"] == {"priced": None, "billable": None}

    @pytest.mark.parametrize("action,sides", [
        ("added", ("after",)), ("create", ("after",)), ("removed", ("before",)), ("delete", ("before",)),
        ("changed", ("before", "after")), ("update", ("before", "after")),
    ])
    def test_lifecycle_zero_is_priced_and_irrelevant_sides_are_not_required(self, action, sides):
        change = {"action": action, **{side: {"monthly": 0, "basis": "exact"} for side in sides}}
        review = {"repo": "a/b", "changes": [change]}
        row = documents_module().overview([], [review], [])["reviews"][0]
        assert row["coverage"] == {"changed": 1, "unpriced": 0, "truncated": False}
        assert "changes" not in row
        for side in {"before", "after"} - set(sides):
            change[side] = {"monthly": None, "basis": "unknown"}
        row = documents_module().overview([], [review], [])["reviews"][0]
        assert row["coverage"]["unpriced"] == 0

    @pytest.mark.parametrize("action,side", [
        ("added", "after"), ("create", "after"), ("removed", "before"), ("delete", "before"),
        ("changed", "before"), ("changed", "after"), ("update", "before"), ("update", "after"),
    ])
    @pytest.mark.parametrize("bad_price", [
        None, [], {}, {"monthly": None}, {"monthly": float("nan")}, {"monthly": float("inf")},
        {"monthly": float("-inf")}, {"monthly": True}, {"monthly": 0, "basis": "unknown"},
    ])
    def test_expected_lifecycle_side_must_be_priced(self, action, side, bad_price):
        change = {"action": action, "before": {"monthly": 1, "basis": "exact"},
                  "after": {"monthly": 1, "basis": "exact"}, side: bad_price}
        row = documents_module().overview([], [{"repo": "a/b", "changes": [change]}], [])["reviews"][0]
        assert row["coverage"] == {"changed": 1, "unpriced": 1, "truncated": False}
        del change[side]
        row = documents_module().overview([], [{"repo": "a/b", "changes": [change]}], [])["reviews"][0]
        assert row["coverage"]["unpriced"] == 1

    def test_coverage_counts_changes_once_not_estate_or_unknown_sides(self):
        review = {"repo": "a/b", "environments": [{"name": "prod", "head": 100000}], "changes": [
            {"action": "changed", "before": {"monthly": None}, "after": {"monthly": None}},
            {"action": "added", "after": {"monthly": 0, "basis": "free"}},
            {"action": "unchanged", "after": {"monthly": None}},
            None, "bad", {"action": []},
        ]}
        row = documents_module().overview([], [review], [])["reviews"][0]
        assert row["coverage"] == {"changed": 3, "unpriced": 2, "truncated": False}

    @pytest.mark.parametrize("changes", [None, [], "bad", {}, [None, 42, "bad"]])
    def test_missing_or_malformed_changes_have_unavailable_coverage(self, changes):
        row = documents_module().overview([], [{"repo": "a/b", "changes": changes}], [])["reviews"][0]
        assert row["coverage"] == {"changed": 0, "unpriced": 0, "truncated": False}

    @pytest.mark.parametrize("count,flag", [(0, True), (1, True), (299, False), (300, False), (301, False)])
    def test_coverage_is_bounded_and_conservatively_truncated(self, count, flag):
        documents = documents_module()
        review = {"repo": "a/b", "truncated": flag, "changes": [
            {"action": "added", "after": {"monthly": None, "basis": "unknown"}}] * count}
        row = documents.overview([], [review], [])["reviews"][0]
        assert row["coverage"] == {"changed": min(count, documents.MAX_CHANGES),
                                   "unpriced": min(count, documents.MAX_CHANGES),
                                   "truncated": flag or count >= documents.MAX_CHANGES}

    @pytest.mark.parametrize("url,expected", [
        (" https://github.com/a/b/actions/runs/42 ", "https://github.com/a/b/actions/runs/42"),
        ("javascript:alert(1)", ""), ("https://github.com.evil.example/a", ""),
        ("https://github.com/a/b/actions/runs/42?token=secret", ""), (None, ""), ({}, ""),
    ])
    def test_overview_revalidates_legacy_run_links(self, url, expected):
        row = documents_module().overview([], [{"repo": "a/b", "run_url": url}], [])["reviews"][0]
        assert row["run_url"] == expected

    def test_ingest_to_overview_projects_without_modifying_stored_documents(self, client):
        from copy import deepcopy

        body = {**review_body(), "run_url": "https://github.com/jamelachahbar/haris-ai/actions/runs/42"}
        assert client.post("/api/preflight/ingest", json=body, headers=auth(token())).status_code == 200
        scan = {**FINDINGS, "environments": [{"name": "dev", "monthly": 0, "priced": 2, "billable": 3}]}
        assert client.post("/api/preflight/ingest", json={"kind": "scan", "findings": scan},
                           headers=auth(token())).status_code == 200
        detail_url = "/api/preflight/repos/jamelachahbar/haris-ai"
        before = deepcopy(client.get(detail_url).json())
        result = client.get("/api/preflight/overview")
        assert result.status_code == 200
        repo, review = result.json()["repositories"][0], result.json()["reviews"][0]
        assert repo["last_review_at"] == before["reviews"][0]["received_at"]
        assert repo["scanned_at"] == before["scan"]["received_at"]
        assert repo["pricing_coverage"] == {"priced": 2, "billable": 3}
        assert review["coverage"] == {"changed": 1, "unpriced": 0, "truncated": False}
        assert review["run_url"] == body["run_url"]
        assert "changes" not in review
        assert before["reviews"][0]["coverage"] == review["coverage"]
        assert len(before["reviews"][0]["changes"]) == 1
        stored = preflight_routes.get_preflight_store().get(
            "jamelachahbar/haris-ai", "review|jamelachahbar~haris-ai|26")
        assert "coverage" not in stored
        assert stored["changes"] == before["reviews"][0]["changes"]
        assert client.get(detail_url).json() == before
