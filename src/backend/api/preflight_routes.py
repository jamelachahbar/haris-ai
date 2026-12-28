"""Haris Preflight hub API.

Workflows (authenticated with their GitHub OIDC token, no secrets):
- POST /api/preflight/ingest   — a PR review (report.json), a scan (findings.json) or a merge
- POST /api/preflight/context  — Tier 2: observed usage and live budget for the resources about to be priced

Both workflow endpoints answer 404 when ``PREFLIGHT_MODE`` is ``off``. They are bearer-token
only (no cookies), so they are exempt from the CSRF middleware.

People (signed-in Haris users, feature ``preflight``; ``PREFLIGHT_VIEWERS`` can limit repositories):
- GET  /api/preflight/overview                 — every repository, open cost decisions, accuracy
- GET  /api/preflight/repos/{owner}/{name}     — one repository's scan findings and reviews
- POST /api/preflight/verify/run               — admins (PREFLIGHT_ADMINS): run post-merge verification now
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from api.feature_access import user_feature_enabled
from auth.dependencies import get_current_user
from services.preflight_hub import documents
from services.preflight_hub.context import get_context_provider, sanitize_request
from services.preflight_hub.glob_map import parse_glob_map
from services.preflight_hub.oidc import OidcError, WorkflowIdentity, reporting_repository, verify
from services.preflight_hub.store import doc_id, get_preflight_store, now_iso

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/preflight", tags=["preflight"])

MAX_BODY_BYTES = 4 * 1024 * 1024
_SHA = re.compile(r"[0-9a-fA-F]{7,64}")


def hub_enabled() -> bool:
    """``PREFLIGHT_MODE`` gates the workflow API too: ``preview`` and ``public`` accept reports, ``off`` is 404."""
    return os.getenv("PREFLIGHT_MODE", "off").strip().lower() in {"preview", "public"}


async def workflow_identity(authorization: Annotated[str | None, Header()] = None) -> WorkflowIdentity:
    if not hub_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    try:
        return verify(authorization)
    except OidcError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


WorkflowDep = Annotated[WorkflowIdentity, Depends(workflow_identity)]


async def _json_body(request: Request) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Report too large")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
    raw = bytearray()
    async for chunk in request.stream():  # also bounds bodies sent without Content-Length
        raw.extend(chunk)
        if len(raw) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Report too large")
    try:
        body = json.loads(bytes(raw) or b"{}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return body


def _merged_at(value: Any) -> str:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return now_iso()
    return stamp.isoformat() if stamp.tzinfo else now_iso()


def _pr_number(pr: dict[str, Any]) -> int:
    try:
        number = int(pr.get("number") or 0)
    except (TypeError, ValueError):
        number = 0
    return number if 0 < number < 10**10 else 0


@router.post("/ingest")
async def ingest(request: Request, identity: WorkflowDep) -> dict[str, Any]:
    body = await _json_body(request)
    kind = body.get("kind")
    store = get_preflight_store()
    pr = body.get("pull_request") if isinstance(body.get("pull_request"), dict) else {}
    run_url = body.get("run_url")
    try:
        # Reviews and merges always belong to the token's repository; only scans can be delegated.
        repo = reporting_repository(identity, body.get("repository") if kind == "scan" else None)
    except OidcError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if kind in ("review", "merged"):
        # Only a pull_request workflow can report on a PR; when the token names the PR
        # (refs/pull/<n>/merge) the report must be for that PR.
        number = _pr_number(pr)
        if not identity.is_pull_request:
            raise HTTPException(status_code=403, detail=f"A {kind} report needs a pull_request workflow token")
        token_number = identity.pull_request_number
        if kind == "merged" and token_number is None:
            raise HTTPException(status_code=403, detail="A merge report needs a token for refs/pull/<number>/merge")
        if token_number is not None and number and number != token_number:
            raise HTTPException(status_code=403, detail="The token is for another pull request")
    if kind == "review":
        report = body.get("report")
        if not isinstance(report, dict) or not number:
            raise HTTPException(status_code=400, detail="A review needs report and pull_request.number")
        doc = documents.review_doc(identity, report, pr, run_url, repo)
        previous = store.get(doc["repo"], doc["id"])
        if previous and previous.get("merged"):  # merge state comes only from kind: merged, never a review
            doc.update(merged=True, merged_at=previous.get("merged_at"), merge_sha=previous.get("merge_sha", ""))
    elif kind == "scan":
        findings = body.get("findings")
        if not isinstance(findings, dict):
            raise HTTPException(status_code=400, detail="A scan needs findings")
        doc = documents.scan_doc(identity, findings, run_url, repo)
    elif kind == "merged":
        if not number:
            raise HTTPException(status_code=400, detail="A merge needs pull_request.number")
        doc = store.get(repo, doc_id("review", repo, number))
        if doc is None:
            return {"accepted": False, "reason": "no review recorded for this pull request"}
        sha = str(pr.get("merge_sha") or "")
        doc.update(merged=True, merged_at=_merged_at(pr.get("merged_at")),
                   merge_sha=sha if _SHA.fullmatch(sha) else "", received_at=now_iso())
    else:
        raise HTTPException(status_code=400, detail="kind must be review, scan or merged")
    store.upsert(doc)
    logger.info("Preflight %s from %s stored as %s", kind, identity.repository, doc["id"])
    return {"accepted": True, "id": doc["id"]}


@router.post("/context")
async def context(request: Request, identity: WorkflowDep) -> dict[str, Any]:
    body = sanitize_request(await _json_body(request))
    try:
        result = await asyncio.to_thread(get_context_provider().build, identity, body)
    except Exception as exc:  # noqa: BLE001 - Tier 2 is best effort; the review still runs on Tier 1
        logger.warning("Preflight context for %s failed: %s", identity.repository, exc)
        return {"observed": {}, "budget": None, "notes": [f"Tier 2 lookup failed: {type(exc).__name__}"]}
    return {"observed": result.get("observed") or {}, "budget": result.get("budget"),
            "notes": [str(n)[:300] for n in result.get("notes") or []]}


def _require_preflight(user) -> None:
    if not user_feature_enabled("preflight", user):
        raise HTTPException(status_code=404, detail="Not found")


def _user_id(user) -> str:
    return str((user.get("user_id") if isinstance(user, dict) else getattr(user, "user_id", "")) or "")


def viewer_patterns(user) -> list[str] | None:
    """Repository globs ``user`` may see under ``PREFLIGHT_VIEWERS``; ``None`` when the map is unset (all)."""
    raw = os.getenv("PREFLIGHT_VIEWERS", "").strip()
    if not raw:
        return None
    mapping = parse_glob_map(raw)
    if mapping is None:
        logger.error("PREFLIGHT_VIEWERS is malformed; no repository is shown")
        return []
    uid = _user_id(user)
    if not uid:
        return []
    return [str(glob).lower() for glob, ids in mapping.items()
            if isinstance(ids, list) and uid in {str(i) for i in ids}]


def _visible(patterns: list[str] | None, repo: Any) -> bool:
    if patterns is None:
        return True
    return isinstance(repo, str) and any(fnmatch.fnmatchcase(repo.lower(), p) for p in patterns)


@router.get("/overview")
async def overview(user=Depends(get_current_user)) -> dict[str, Any]:
    _require_preflight(user)
    store = get_preflight_store()
    patterns = viewer_patterns(user)

    def mine(rows: list[dict]) -> list[dict]:
        return [r for r in rows if isinstance(r, dict) and _visible(patterns, r.get("repo"))]

    from services.preflight_hub.verify import verify_enabled

    result = documents.overview(mine(store.query("scan")), mine(store.query("review", limit=500)),
                                mine(store.query("verification", limit=200)))
    result["totals"]["accuracy"]["enabled"] = verify_enabled()
    return result


@router.get("/repos/{owner}/{name}")
async def repository(owner: str, name: str, user=Depends(get_current_user)) -> dict[str, Any]:
    _require_preflight(user)
    repo = f"{owner}/{name}".lower()
    if not _visible(viewer_patterns(user), repo):
        raise HTTPException(status_code=404, detail="No Preflight data for this repository")
    store = get_preflight_store()
    scan = store.get(repo, doc_id("scan", repo))
    reviews = store.query("review", repo=repo, limit=100)
    if scan is None and not reviews:
        raise HTTPException(status_code=404, detail="No Preflight data for this repository")
    return {"repo": repo, "scan": scan,
            "reviews": [{**r, "coverage": documents.review_coverage(r)} for r in reviews],
            "verifications": store.query("verification", repo=repo, limit=100)}


@router.post("/verify/run")
async def run_verification(user=Depends(get_current_user)) -> dict[str, Any]:
    """Run the post-merge verification now (admins in PREFLIGHT_ADMINS; needs PREFLIGHT_VERIFY_ENABLED)."""
    from services.preflight_hub import verify as preflight_verify

    _require_preflight(user)
    if not preflight_verify.is_admin(user):
        raise HTTPException(status_code=403, detail="Only Preflight admins can run verification")
    if not preflight_verify.verify_enabled():
        raise HTTPException(status_code=409, detail="Preflight verification is off (PREFLIGHT_VERIFY_ENABLED)")
    return await asyncio.to_thread(preflight_verify.run_preflight_verification)
