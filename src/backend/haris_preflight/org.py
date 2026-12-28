"""Org view: aggregate scans of many repositories, and track the fix pull requests they opened.

A central FinOps repository lists the repositories to scan (``preflight-repos.yml``) and the
campaigns to run (rules whose fixes are opened as pull requests everywhere they apply). The
org-scan workflow scans each repository, then ``haris-preflight org-report`` combines the
``findings.json`` files and the state of every ``preflight/fix-*`` pull request into one report.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import yaml

from . import __version__
from .narrate import fmt_money

D0 = Decimal(0)


@dataclass
class RepoEntry:
    repo: str
    policy: str = "infra/cost-policy.yml"
    owners: list[str] = field(default_factory=list)
    team: str = ""
    campaigns: list[str] = field(default_factory=list)  # rules to open fix PRs for in this repository
    issue: bool = True


def load_config(text: str) -> list[RepoEntry]:
    data = yaml.safe_load(text) or {}
    defaults = data.get("defaults") or {}
    global_campaigns = [str(c.get("rule") if isinstance(c, dict) else c) for c in data.get("campaigns") or []]
    entries = []
    for raw in data.get("repositories") or []:
        raw = {"repo": raw} if isinstance(raw, str) else dict(raw)
        merged = {**defaults, **raw}
        if not merged.get("repo") or "/" not in str(merged["repo"]):
            raise ValueError(f"repository entries need owner/name: {raw}")
        campaigns = merged.get("campaigns")
        entries.append(RepoEntry(
            repo=str(merged["repo"]), policy=str(merged.get("policy") or "infra/cost-policy.yml"),
            owners=[str(o) for o in merged.get("owners") or []], team=str(merged.get("team") or ""),
            campaigns=global_campaigns if campaigns is None else [str(c) for c in campaigns],
            issue=bool(merged.get("issue", True))))
    return entries


def matrix(entries: list[RepoEntry]) -> dict:
    """GitHub Actions matrix: one job per repository."""
    return {"include": [{"repo": e.repo, "policy": e.policy, "campaigns": " ".join(e.campaigns),
                         "issue": "true" if e.issue else "false", "slug": e.repo.replace("/", "__")}
                        for e in entries]}


# ── Fix pull request status ─────────────────────────────────────────────

def _get(url: str, token: str, opener: Callable | None = None) -> Any:
    req = Request(url, headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "haris-preflight"})
    with (opener or urlopen)(req, timeout=30) as resp:
        return json.load(resp)


def fix_prs(repo: str, token: str, opener: Callable | None = None) -> list[dict]:
    """Every pull request from a preflight/fix-* branch: rule, state (open|merged|dismissed), link."""
    out = []
    for page in range(1, 6):
        items = _get(f"https://api.github.com/repos/{repo}/pulls?state=all&per_page=100&page={page}", token, opener)
        for pr in items:
            ref = (pr.get("head") or {}).get("ref", "")
            if not ref.startswith("preflight/fix-"):
                continue
            state = "open" if pr.get("state") == "open" else ("merged" if pr.get("merged_at") else "dismissed")
            out.append({"rule": ref.removeprefix("preflight/fix-"), "number": pr.get("number"), "state": state,
                        "title": pr.get("title", ""), "url": pr.get("html_url", ""),
                        "merged_at": pr.get("merged_at"), "created_at": pr.get("created_at")})
        if len(items) < 100:
            break
    return out


# ── Report ──────────────────────────────────────────────────────────────

@dataclass
class RepoResult:
    repo: str
    team: str
    findings: dict | None
    prs: list[dict]
    error: str = ""

    @property
    def potential(self) -> Decimal:
        return Decimal(str((self.findings or {}).get("totals", {}).get("potential_monthly_saving") or 0))

    @property
    def auto(self) -> Decimal:
        return Decimal(str((self.findings or {}).get("totals", {}).get("auto_fixable_monthly_saving") or 0))


def _saving_by_rule(findings: dict) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for f in findings.get("findings") or []:
        if f.get("saving"):
            out[f["rule"]] = out.get(f["rule"], D0) + Decimal(str(f["saving"]))
    return out


def build(entries: list[RepoEntry], findings_dir: Path, prs: dict[str, list[dict]] | None = None) -> list[RepoResult]:
    results = []
    for e in entries:
        slug = e.repo.replace("/", "__")
        path = next((p for p in (findings_dir / slug / "findings.json",
                                 findings_dir / f"preflight-scan-{slug}" / "findings.json") if p.exists()),
                    findings_dir / slug / "findings.json")
        data, error = None, ""
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            error = "no scan result (the scan job failed or the repository has no policy)"
        results.append(RepoResult(e.repo, e.team, data, (prs or {}).get(e.repo, []), error))
    return results


def to_dict(results: list[RepoResult], currency: str) -> dict:
    rules: dict[str, dict] = {}
    for r in results:
        for rule, saving in _saving_by_rule(r.findings or {}).items():
            row = rules.setdefault(rule, {"rule": rule, "repos": 0, "saving": D0, "open": 0, "merged": 0,
                                          "dismissed": 0})
            row["repos"] += 1
            row["saving"] += saving
        for pr in r.prs:
            row = rules.setdefault(pr["rule"], {"rule": pr["rule"], "repos": 0, "saving": D0, "open": 0,
                                                "merged": 0, "dismissed": 0})
            row[pr["state"]] += 1
    return {
        "version": 1, "tool": f"haris-preflight {__version__}", "currency": currency,
        "totals": {"repositories": len(results), "scanned": sum(1 for r in results if r.findings),
                   "potential_monthly_saving": float(sum((r.potential for r in results), D0)),
                   "auto_fixable_monthly_saving": float(sum((r.auto for r in results), D0)),
                   "fix_prs": {s: sum(1 for r in results for p in r.prs if p["state"] == s)
                               for s in ("open", "merged", "dismissed")}},
        "repositories": [{"repo": r.repo, "team": r.team, "error": r.error,
                          "potential": float(r.potential), "auto": float(r.auto),
                          "findings": (r.findings or {}).get("totals", {}).get("findings", 0),
                          "environments": (r.findings or {}).get("environments", []), "prs": r.prs}
                         for r in results],
        "rules": [{**v, "saving": float(v["saving"])} for v in sorted(rules.values(), key=lambda v: -v["saving"])],
    }


def render(results: list[RepoResult], currency: str, run_url: str = "") -> str:
    data = to_dict(results, currency)
    t = data["totals"]
    m = lambda v: fmt_money(Decimal(str(v)), currency)  # noqa: E731
    lines = ["<!-- preflight-org -->", "## Haris Preflight · org cost scan", "",
             f"**{t['scanned']} of {t['repositories']} repositories scanned · up to {m(t['potential_monthly_saving'])}/mo "
             f"in savings**, {m(t['auto_fixable_monthly_saving'])}/mo with an automatic fix. Fix PRs: "
             f"{t['fix_prs']['open']} open, {t['fix_prs']['merged']} merged, {t['fix_prs']['dismissed']} dismissed.",
             "", "| Repository | Team | Findings | Potential/mo | Auto-fixable/mo | Fix PRs |", "|---|---|--:|--:|--:|---|"]
    for r in sorted(data["repositories"], key=lambda x: -x["potential"]):
        prs = ", ".join(f"[#{p['number']}]({p['url']}) {'🟢' if p['state'] == 'open' else '🟣' if p['state'] == 'merged' else '⚪'}"
                        for p in r["prs"]) or "—"
        name = r["repo"] + (f" ⚠️ {r['error']}" if r["error"] else "")
        lines.append(f"| {name} | {r['team'] or '—'} | {r['findings']} | {m(r['potential'])} | {m(r['auto'])} | {prs} |")
    if data["rules"]:
        lines += ["", "### By rule (campaigns)", "", "| Rule | Repositories | Potential/mo | Open | Merged | Dismissed |",
                  "|---|--:|--:|--:|--:|--:|"]
        for row in data["rules"]:
            lines.append(f"| `{row['rule']}` | {row['repos']} | {m(row['saving'])} | {row['open']} | {row['merged']} | "
                         f"{row['dismissed']} |")
    lines += ["", "🟢 open · 🟣 merged · ⚪ closed without merging (not proposed again)", ""]
    if run_url:
        lines.append(f"[Run]({run_url}) · each repository's findings.json is attached to the run.")
    lines.append(f"\n<sub>Haris Preflight v{__version__}</sub>")
    return "\n".join(lines) + "\n"
