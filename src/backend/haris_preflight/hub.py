"""Talk to a Haris hub from a workflow: Tier 2 context before pricing, results after.

Authentication is the workflow's own GitHub Actions OIDC token (``permissions: id-token: write``),
requested for the hub's audience. Nothing is stored as a secret. The hub is optional: when it is
unreachable, the review continues on Tier 1 and says so.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from .engine import resolve_side
from .policy import Policy

DEFAULT_AUDIENCE = "haris-preflight"


class HubError(RuntimeError):
    pass


def oidc_token(audience: str = DEFAULT_AUDIENCE, opener: Callable | None = None) -> str:
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        raise HubError("No GitHub OIDC token: give the job `permissions: id-token: write`")
    req = Request(f"{url}&audience={quote(audience)}", headers={"Authorization": f"Bearer {bearer}"})
    with (opener or urlopen)(req, timeout=20) as resp:
        value = json.load(resp).get("value")
    if not value:
        raise HubError("GitHub returned no OIDC token")
    return value


def _post(base: str, path: str, body: dict, token: str, opener: Callable | None = None) -> dict:
    parsed = urlparse(base)
    if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise HubError("haris-url must be https")
    req = Request(base.rstrip("/") + path, data=json.dumps(body).encode(), method="POST",
                  headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                           "User-Agent": "haris-preflight"})
    with (opener or urlopen)(req, timeout=60) as resp:
        return json.load(resp)


def resources_for_context(policy: Policy, root: Path) -> list[dict]:
    """Resources the review will price, per environment, without pricing them."""
    out = []
    for env in policy.environments:
        try:
            resources, _ = resolve_side(root / policy.template, root / env.parameters if env.parameters else None,
                                        env, policy)
        except (OSError, ValueError):
            continue
        for r in resources:
            out.append({"address": r.address, "type": r.type, "name": r.name, "module": r.module,
                        "location": r.location, "environment": env.name})
    return out


def context(base: str, policy: Policy, root: Path, token: str, opener: Callable | None = None) -> dict:
    body = {"resources": resources_for_context(policy, root),
            "environments": [e.name for e in policy.environments],
            "budget": ({"name": policy.budget.name, "scope": policy.budget.scope, "currency": policy.budget.currency}
                       if policy.budget else None)}
    return _post(base, "/api/preflight/context", body, token, opener)


def ingest(base: str, body: dict, token: str, opener: Callable | None = None) -> dict:
    return _post(base, "/api/preflight/ingest", body, token, opener)


def pull_request_from_event(path: str | None = None) -> dict:
    """The fields the hub stores, from the GitHub event payload."""
    path = path or os.environ.get("GITHUB_EVENT_PATH", "")
    try:
        event = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pr = event.get("pull_request") or {}
    if not pr:
        return {}
    return {"number": pr.get("number"), "title": pr.get("title", ""), "url": pr.get("html_url", ""),
            "head_ref": (pr.get("head") or {}).get("ref", ""), "head_sha": (pr.get("head") or {}).get("sha", ""),
            "base_ref": (pr.get("base") or {}).get("ref", ""), "author": (pr.get("user") or {}).get("login", ""),
            "merged": bool(pr.get("merged")), "merged_at": pr.get("merged_at"),
            "merge_sha": pr.get("merge_commit_sha", "")}


def apply_budget(policy: Policy, budget: dict | None) -> list[str]:
    """Replace the policy's budget snapshot with the live one from the hub."""
    from decimal import Decimal

    if not budget or policy.budget is None:
        return []
    b = policy.budget
    for field_name, key in (("amount", "amount"), ("forecast_monthly", "forecast_monthly"),
                            ("actual_monthly", "actual_monthly")):
        if budget.get(key) is not None:
            setattr(b, field_name, Decimal(str(budget[key])))
    if budget.get("currency"):
        b.currency = str(budget["currency"]).upper()
    b.as_of = str(budget.get("as_of") or b.as_of)
    return [f"Budget {b.name} read live from Azure through Haris (as of {b.as_of})"]


def write_context(result: dict, out_dir: Path) -> tuple[Path | None, Path | None]:
    out_dir.mkdir(parents=True, exist_ok=True)
    observed = budget = None
    if result.get("observed"):
        observed = out_dir / "observed.json"
        observed.write_text(json.dumps(result["observed"]), encoding="utf-8")
    if result.get("budget"):
        budget = out_dir / "budget.json"
        budget.write_text(json.dumps(result["budget"]), encoding="utf-8")
    return observed, budget


def _main_args(argv: list[str]) -> Any:
    import argparse

    parser = argparse.ArgumentParser(prog="haris-preflight hub", description="Report to and read from a Haris hub")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("context", "ingest"):
        p = sub.add_parser(name)
        p.add_argument("--url", default=os.environ.get("HARIS_URL", ""))
        p.add_argument("--audience", default=os.environ.get("HARIS_AUDIENCE", DEFAULT_AUDIENCE))
    c = sub.choices["context"]
    c.add_argument("--policy", type=Path, required=True)
    c.add_argument("--root", type=Path, default=Path("."))
    c.add_argument("--out-dir", type=Path, default=Path(".preflight/context"))
    i = sub.choices["ingest"]
    i.add_argument("--kind", choices=("review", "scan", "merged"), required=True)
    i.add_argument("--file", type=Path, help="report.json (review) or findings.json (scan)")
    i.add_argument("--run-url", default="")
    i.add_argument("--repository", default="", help="Scanned repository when reporting for another (org scans)")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    from .policy import load_policy

    args = _main_args(argv)
    if not args.url:
        print("No haris-url configured; skipping the hub.")
        return 0
    try:
        token = oidc_token(args.audience)
        if args.cmd == "context":
            policy = load_policy(args.policy if args.policy.is_absolute() else args.root / args.policy)
            result = context(args.url, policy, args.root, token)
            observed, budget = write_context(result, args.out_dir)
            for note in result.get("notes") or []:
                print(f"Tier 2: {note}")
            print(f"Tier 2 context: {len(result.get('observed') or {})} observed, "
                  f"budget {'live' if budget else 'from policy'}")
        else:
            body: dict[str, Any] = {"kind": args.kind, "run_url": args.run_url,
                                    "pull_request": pull_request_from_event()}
            if args.repository and args.repository.lower() != os.environ.get("GITHUB_REPOSITORY", "").lower():
                body["repository"] = args.repository
            if args.kind in ("review", "scan"):
                body["report" if args.kind == "review" else "findings"] = json.loads(
                    args.file.read_text(encoding="utf-8"))
            result = ingest(args.url, body, token)
            print(f"Reported to Haris: {result.get('id') or result}")
    except Exception as exc:  # noqa: BLE001 - the hub is optional; never fail the review because of it
        print(f"::warning title=Haris Preflight::Haris hub not reached ({type(exc).__name__}: {str(exc)[:200]}); "
              "continuing without it.")
    return 0
