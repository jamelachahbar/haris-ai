"""Turn what a workflow reports into compact hub documents, and build the views on top of them.

Reports are reduced on ingest to what the hub shows (totals, changes, findings), so the store
never keeps template contents or parameter values beyond resource names and SKUs summaries.

Everything a workflow sends is normalised here: numbers go through ``_num`` (finite floats or
``None``), nested values must be dicts (or lists of dicts) and anything else is dropped, only
known keys are kept, strings are capped, and a document is trimmed to stay well under the
Cosmos DB 2 MB item limit. ``overview`` is defensive too, so one malformed document (for
example one stored before this normalisation) can never break the view for everyone.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime
from typing import Any

from .oidc import WorkflowIdentity
from .store import doc_id, now_iso

MAX_CHANGES = 300
MAX_FINDINGS = 500
MAX_ENVIRONMENTS = 50
MAX_REASONS = 20
# Cosmos DB items may be up to 2 MB; documents are trimmed to stay well below that.
MAX_DOC_BYTES = 1_000_000

_GITHUB_PATH = re.compile(r"/[A-Za-z0-9._~/-]{1,450}")


# ── Normalisation helpers ────────────────────────────────────────────────

def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        value = None if v is None else float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(value, 2) if value is not None and math.isfinite(value) else None


def _int(v: Any) -> int | None:
    value = _num(v)
    return int(value) if value is not None and abs(value) < 1e12 else None


def _text(v: Any, limit: int = 300) -> str:
    """A capped string; non-scalar values become ``""``."""
    if v is None or isinstance(v, (dict, list, tuple, set)):
        return ""
    return str(v)[:limit]


def _opt_text(v: Any, limit: int = 300) -> str | None:
    return None if v is None or isinstance(v, (dict, list, tuple, set)) else str(v)[:limit]


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _dicts(v: Any, limit: int) -> list[dict]:
    return [d for d in v if isinstance(d, dict)][:limit] if isinstance(v, list) else []


def _texts(v: Any, limit: int, length: int = 300) -> list[str]:
    return [_text(x, length) for x in v if not isinstance(x, (dict, list))][:limit] if isinstance(v, list) else []


def _fit(doc: dict, key: str) -> dict:
    """Drop rows from ``doc[key]`` until the document is under ``MAX_DOC_BYTES``."""
    size = len(json.dumps(doc, default=str))
    while size > MAX_DOC_BYTES and doc[key]:
        keep = min(len(doc[key]) - 1, int(len(doc[key]) * MAX_DOC_BYTES / size * 0.9))
        del doc[key][max(0, keep):]
        doc["truncated"] = True
        size = len(json.dumps(doc, default=str))
    return doc


# ── Links ────────────────────────────────────────────────────────────────

def pull_request_url(repo: str, number: int, url: Any) -> str:
    """Always ``https://github.com/<repo>/pull/<number>`` for the token's repository.

    A reported URL is only ever that same link, so it is rebuilt from the repository and number
    rather than stored as sent (a ``javascript:`` or foreign link is never kept).
    """
    del url  # accepted for the call site's clarity; never stored
    return f"https://github.com/{repo}/pull/{number}"


def run_url(url: Any) -> str:
    """A ``https://github.com/...`` link (path only), else ``""``."""
    if not isinstance(url, str):
        return ""
    url = url.strip()
    prefix = "https://github.com"
    if not url.startswith(prefix + "/") or not _GITHUB_PATH.fullmatch(url[len(prefix):]):
        return ""
    return url


# ── Reviews ──────────────────────────────────────────────────────────────

def _priced(p: Any) -> dict | None:
    if not isinstance(p, dict) or not p:
        return None
    return {"monthly": _num(p.get("monthly")), "low": _num(p.get("low")), "high": _num(p.get("high")),
            "basis": _opt_text(p.get("basis"), 50), "summary": _text(p.get("summary"), 200),
            "service": _opt_text(p.get("service"), 200)}


def _total(value: Any) -> float | None:
    return _num(value.get("monthly")) if isinstance(value, dict) else _num(value)


def _budget(b: Any) -> dict | None:
    """The review's budget check (``engine.check_budget``), known keys only."""
    if not isinstance(b, dict):
        return None
    out: dict[str, Any] = {k: _opt_text(b.get(k), 300) for k in ("name", "scope", "status", "note", "as_of")}
    out["currency"] = _opt_text(b.get("currency"), 10)
    out |= {k: _num(b.get(k)) for k in ("amount", "forecast", "actual", "delta", "projected", "percent",
                                        "base_percent")}
    out["environments"] = _texts(b.get("environments"), MAX_ENVIRONMENTS, 100)
    fx = b.get("fx")
    if isinstance(fx, dict):
        out["fx"] = {"from": _opt_text(fx.get("from"), 10), "to": _opt_text(fx.get("to"), 10),
                     "rate": _num(fx.get("rate")), "note": _text(fx.get("note"), 300)}
    return out


def _pricing(p: Any) -> dict:
    p = _dict(p)
    return {"source": _text(p.get("source"), 50) or "retail", "sheet": _opt_text(p.get("sheet"), 200),
            "matched_meters": _int(p.get("matched_meters"))}


def review_doc(identity: WorkflowIdentity, report: dict, pull_request: dict, run_link: Any,
               repo: str | None = None) -> dict:
    """A review document. ``merged`` is never taken from the request: the hub sets it on ``kind: merged``.

    ``head_ref`` (and so ``fix_rule``) comes from the token's ``head_ref`` claim when GitHub set
    it, else from the request.
    """
    repo = (repo or identity.repository).lower()
    number = _int(pull_request.get("number")) or 0
    head_ref = _text(identity.head_ref or pull_request.get("head_ref"), 255)
    envs, changes = [], []
    for env in _dicts(report.get("environments"), MAX_ENVIRONMENTS):
        name = _opt_text(env.get("name"), 100)
        envs.append({"name": name, "status": _opt_text(env.get("status"), 30),
                     "base": _total(env.get("base")), "head": _total(env.get("head")),
                     "delta": _num(env.get("delta")), "reasons": _texts(env.get("reasons"), MAX_REASONS)})
        for c in _dicts(env.get("changes"), 10_000):
            if c.get("action") == "unchanged" or len(changes) >= MAX_CHANGES:
                continue
            changes.append({"environment": name, "address": _opt_text(c.get("address")),
                            "name": _opt_text(c.get("name")), "type": _opt_text(c.get("type"), 200),
                            "action": _opt_text(c.get("action"), 30),
                            "delta": _num(c.get("delta")), "before": _priced(c.get("before")),
                            "after": _priced(c.get("after"))})
    doc = {
        "id": doc_id("review", repo, number), "docType": "review", "repo": repo, "number": number,
        "title": _text(pull_request.get("title"), 300), "url": pull_request_url(repo, number, pull_request.get("url")),
        "head_ref": head_ref, "head_sha": _text(identity.sha or pull_request.get("head_sha"), 64),
        "base_ref": _text(identity.base_ref or pull_request.get("base_ref"), 255),
        "author": _text(pull_request.get("author") or identity.actor, 100),
        "fix_rule": (head_ref.removeprefix("preflight/fix-") or None) if head_ref.startswith("preflight/fix-") else None,
        "status": _opt_text(report.get("status"), 30), "currency": _opt_text(report.get("currency"), 10),
        "summary": _text(report.get("summary"), 1000),
        "environments": envs, "changes": changes, "budget": _budget(report.get("budget")),
        "pricing": _pricing(report.get("pricing")), "tier": _text(report.get("tier"), 30) or "static",
        "generated_at": _opt_text(report.get("generated_at"), 40), "received_at": now_iso(),
        "run_url": run_url(run_link), "merged": False, "merged_at": None,
    }
    return _fit(doc, "changes")


# ── Scans ────────────────────────────────────────────────────────────────

_FINDING_TEXT = {"rule": 200, "title": 300, "environment": 100, "address": 300, "resource": 300, "type": 200,
                 "fix": 30, "reason": 500, "detail": 1000, "tradeoff": 500, "change": 300, "file": 500,
                 "group": 200}


def scan_doc(identity: WorkflowIdentity, findings: dict, run_link: Any, repo: str | None = None) -> dict:
    repo = (repo or identity.repository).lower()
    rows = []
    for f in _dicts(findings.get("findings"), MAX_FINDINGS):
        rows.append({k: _opt_text(f.get(k), n) for k, n in _FINDING_TEXT.items()}
                    | {"line": _int(f.get("line")), "current": _num(f.get("current")),
                       "proposed": _num(f.get("proposed")), "saving": _num(f.get("saving"))})
    t = _dict(findings.get("totals"))
    totals = {"potential_monthly_saving": _num(t.get("potential_monthly_saving")),
              "auto_fixable_monthly_saving": _num(t.get("auto_fixable_monthly_saving")),
              "findings": _int(t.get("findings"))}
    envs = [{"name": _opt_text(e.get("name"), 100), "stage": _opt_text(e.get("stage"), 50),
             "monthly": _num(e.get("monthly")), "priced": _int(e.get("priced")), "billable": _int(e.get("billable"))}
            for e in _dicts(findings.get("environments"), MAX_ENVIRONMENTS)]
    doc = {"id": doc_id("scan", repo), "docType": "scan", "repo": repo,
           "ref": _text(findings.get("ref") or identity.ref, 255),
           "sha": _text(identity.sha, 64) if repo == identity.repository.lower() else "",
           "reported_by": identity.repository.lower(), "currency": _opt_text(findings.get("currency"), 10),
           "totals": totals, "environments": envs, "findings": rows,
           "generated_at": _opt_text(findings.get("generated"), 40), "received_at": now_iso(),
           "run_url": run_url(run_link)}
    return _fit(doc, "findings")


# ── Overview ─────────────────────────────────────────────────────────────

def _receipt_time(value: Any) -> datetime | None:
    """Parse an actual stored receipt for comparison, never a generated/fallback time."""
    if not isinstance(value, str) or len(value) > 40 or value[10:11] not in ("T", " "):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    except ValueError:
        return None


def _pricing_coverage(environments: Any) -> dict:
    unknown = {"priced": None, "billable": None}
    if not isinstance(environments, list) or not 0 < len(environments) <= MAX_ENVIRONMENTS:
        return unknown
    envs = _dicts(environments, MAX_ENVIRONMENTS)
    if len(envs) != len(environments):
        return unknown
    priced = billable = 0
    for env in envs:
        p, b = env.get("priced"), env.get("billable")
        if type(p) is not int or type(b) is not int or not 0 <= p <= b:
            return unknown
        priced += p
        billable += b
    return {"priced": priced, "billable": billable}


def review_coverage(review: dict) -> dict:
    """Bounded changed-resource pricing coverage shared by overview and detail views."""
    raw = review.get("changes")
    changes = _dicts(raw[:MAX_CHANGES], MAX_CHANGES) if isinstance(raw, list) else []
    changed = unpriced = 0
    for change in changes:
        action = _text(change.get("action"), 30)
        if action == "unchanged":
            continue
        changed += 1
        sides = {"added": ("after",), "create": ("after",),
                 "removed": ("before",), "delete": ("before",),
                 "changed": ("before", "after"), "update": ("before", "after")}.get(action)
        if not sides or any(
            not isinstance(change.get(side), dict)
            or _num(change[side].get("monthly")) is None
            or _text(change[side].get("basis"), 50).strip().lower() == "unknown"
            for side in sides
        ):
            unpriced += 1
    return {"changed": changed, "unpriced": unpriced,
            "truncated": bool(review.get("truncated")) or (isinstance(raw, list) and len(raw) >= MAX_CHANGES)}


def _repo_row(repo: str, currency: Any) -> dict:
    return {"repo": repo, "currency": _opt_text(currency, 10), "scanned_at": None, "potential": 0.0, "auto": 0.0,
            "findings": 0, "monthly": 0.0, "open_reviews": 0, "fix_prs": {"open": 0, "merged": 0},
            "last_review_at": None, "pricing_coverage": {"priced": None, "billable": None}}


def overview(scans: list[dict], reviews: list[dict], verifications: list[dict]) -> dict:
    """The panel's overview. Tolerates malformed documents: bad values count as zero or are skipped."""
    scans = [s for s in scans if isinstance(s, dict) and isinstance(s.get("repo"), str)]
    reviews = [r for r in reviews if isinstance(r, dict) and isinstance(r.get("repo"), str)]
    verifications = [v for v in verifications if isinstance(v, dict)]
    repos: dict[str, dict] = {}
    for s in scans:
        t = _dict(s.get("totals"))
        findings = s.get("findings") if isinstance(s.get("findings"), list) else []
        row = _repo_row(s["repo"], s.get("currency"))
        row.update(scanned_at=_opt_text(s.get("received_at"), 40),
                   pricing_coverage=_pricing_coverage(s.get("environments")),
                   potential=_num(t.get("potential_monthly_saving")) or 0.0,
                   auto=_num(t.get("auto_fixable_monthly_saving")) or 0.0,
                   findings=_int(t.get("findings")) if _int(t.get("findings")) is not None else len(findings),
                   monthly=round(sum(_num(e.get("monthly")) or 0.0 for e in _dicts(s.get("environments"), 1000)), 2))
        repos[s["repo"]] = row
    for r in reviews:
        row = repos.setdefault(r["repo"], _repo_row(r["repo"], r.get("currency")))
        receipt = _receipt_time(r.get("received_at"))
        latest = _receipt_time(row["last_review_at"])
        if receipt is not None and (latest is None or receipt > latest):
            row["last_review_at"] = r["received_at"]
        if not r.get("merged") and r.get("status") in ("review", "over_budget"):
            row["open_reviews"] += 1
        if r.get("fix_rule"):
            row["fix_prs"]["merged" if r.get("merged") else "open"] += 1
    verified = [v for v in verifications if v.get("status") == "verified"]
    final = {(v.get("repo"), v.get("number")) for v in verifications if v.get("status") in ("verified", "unresolved")}
    awaiting = sum(1 for r in reviews if r.get("merged") and (r["repo"], r.get("number")) not in final)
    realized = sum(_num(v.get("realized_monthly_saving")) or 0.0 for v in verified if v.get("kind") == "fix")
    errors = sorted(abs(e) for e in (_num(v.get("error_percent")) for v in verified) if e is not None)
    review_rows = []
    for r in reviews[:30]:
        row = {k: r.get(k) for k in ("repo", "number", "title", "url", "status", "merged", "merged_at", "fix_rule",
                                     "received_at", "currency")}
        row["coverage"] = review_coverage(r)
        row["run_url"] = run_url(r.get("run_url"))
        row["environments"] = [{"name": _opt_text(e.get("name"), 100), "status": _opt_text(e.get("status"), 30),
                                "base": _num(e.get("base")), "head": _num(e.get("head")),
                                "delta": _num(e.get("delta")), "reasons": _texts(e.get("reasons"), MAX_REASONS)}
                               for e in _dicts(r.get("environments"), MAX_ENVIRONMENTS)]
        review_rows.append(row)
    return {
        "totals": {"repositories": len(repos), "potential": round(sum(r["potential"] for r in repos.values()), 2),
                   "auto": round(sum(r["auto"] for r in repos.values()), 2),
                   "monthly": round(sum(r["monthly"] for r in repos.values()), 2),
                   "open_reviews": sum(r["open_reviews"] for r in repos.values()),
                   "realized_saving": round(realized, 2),
                   "accuracy": {"verified": len(verified), "awaiting": awaiting,
                                "median_error_percent": round(errors[len(errors) // 2], 1) if errors else None}},
        "repositories": sorted(repos.values(), key=lambda r: -r["potential"]),
        "reviews": review_rows,
        "verifications": verifications[:30],
    }
