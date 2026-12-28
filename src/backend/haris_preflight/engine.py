"""Resolve → price → diff → policy → recommend. Pure, deterministic, no LLM."""

from __future__ import annotations

import difflib
import fnmatch
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .model import (
    ADDED,
    CHANGED,
    FREE,
    REMOVED,
    UNCHANGED,
    UNKNOWN,
    Change,
    Priced,
    Resource,
)
from .policy import Environment, Policy
from .pricers import Usage, price
from .prices import PriceBook
from .resolve import load_parameter_values, load_template, resolve_arm, resolve_terraform

SCHEMA_VERSION = "preflight/v1"
D0 = Decimal(0)
OK, REVIEW, OVER_BUDGET = "ok", "review", "over_budget"
_STATUS_RANK = {OK: 0, REVIEW: 1, OVER_BUDGET: 2}


@dataclass
class Totals:
    monthly: Decimal = D0
    low: Decimal = D0
    high: Decimal = D0

    @classmethod
    def of(cls, items: list[Priced]) -> Totals:
        t = cls()
        for p in items:
            low, high = p.span()
            if p.monthly is not None:
                t.monthly += p.monthly
            if low is not None:
                t.low += low
            if high is not None:
                t.high += high
        return t


@dataclass
class Recommendation:
    id: str
    title: str
    detail: str
    address: str
    monthly_saving: Decimal | None
    tradeoff: str = ""
    file: str = ""
    line: int | None = None
    original: str = ""
    suggestion: str = ""
    in_diff: bool = False  # the line was changed by this PR, so GitHub accepts a review comment on it


@dataclass
class EnvReport:
    name: str
    parameters: str | None
    base: list[Priced]
    head: list[Priced]
    changes: list[Change]
    base_totals: Totals
    head_totals: Totals
    budget: Decimal | None
    status: str
    reasons: list[str]
    notes: list[str] = field(default_factory=list)
    recommendations: list[Recommendation] = field(default_factory=list)
    annotations: list[dict] = field(default_factory=list)
    owners: list[str] = field(default_factory=list)  # who is asked to review when this environment needs review
    has_baseline: bool = True

    @property
    def delta(self) -> Decimal:
        """Sum of the changes that could be priced. A change to or from an unpriced resource is not a
        number (it is counted in ``unpriced_changes``), so it can never show up as a saving or a cost."""
        return known_delta(self.changes)

    @property
    def unpriced_changes(self) -> list[Change]:
        return [c for c in self.changes if c.action != UNCHANGED and c.delta is None]

    @property
    def percent(self) -> Decimal | None:
        if self.base_totals.monthly == 0:
            return None
        return self.delta / self.base_totals.monthly * 100

    def billable(self, items: list[Priced]) -> list[Priced]:
        return [p for p in items if p.basis != FREE]

    @property
    def coverage(self) -> tuple[int, int]:
        billable = self.billable(self.head)
        return sum(1 for p in billable if p.monthly is not None), len(billable)

    @property
    def unpriced(self) -> list[Priced]:
        return [p for p in self.head if p.basis == UNKNOWN or (p.monthly is None and p.basis != FREE)]

    @property
    def free(self) -> list[Priced]:
        return [p for p in self.head if p.basis == FREE]


@dataclass
class Report:
    currency: str
    environments: list[EnvReport]
    generated_at: str
    head_ref: str = ""
    base_ref: str = ""
    tier: str = "static"
    summary: str = ""
    policy: Policy | None = None
    budget_check: dict | None = None
    policy_from: str = ""
    pricing: dict = field(default_factory=lambda: {"source": "retail"})

    @property
    def status(self) -> str:
        return max((e.status for e in self.environments), key=_STATUS_RANK.get, default=OK)

    @property
    def primary(self) -> EnvReport:
        """The environment the headline is about: the one with the largest absolute change."""
        return max(self.environments, key=lambda e: (abs(e.delta), _STATUS_RANK[e.status]))


# ── Pricing a side ───────────────────────────────────────────────────────

def price_resources(resources: list[Resource], book: PriceBook, usage: Usage) -> list[Priced]:
    return [price(r, book, usage) for r in resources]


def resolve_side(template_path: Path | None, params_path: Path | None, env: Environment,
                 policy: Policy) -> tuple[list[Resource], list[str]]:
    if template_path is None or not template_path.exists():
        return [], []
    if template_path.suffix.lower() == ".tf" or (template_path.is_dir() and any(template_path.glob("*.tf"))):
        from .hcl import resolve_hcl  # optional python-hcl2 dependency, imported only for HCL input
        tfvars = params_path if params_path and params_path.is_file() else None
        return resolve_hcl(template_path if template_path.is_dir() else template_path.parent, tfvars, policy.region)
    template = load_template(template_path)
    if "resource_changes" in template:
        _, after, notes = resolve_terraform(template, file=str(template_path))
        return after, notes
    params = load_parameter_values(params_path, env.azd_env) if params_path and params_path.exists() else {}
    return resolve_arm(template, params, policy.region, file=str(template_path))


# ── Diff ─────────────────────────────────────────────────────────────────

def _fingerprint(p: Priced) -> tuple:
    return (p.summary, p.monthly, p.low, p.high, p.basis, p.resource.sku and str(sorted(p.resource.sku.items())))


def diff(base: list[Priced], head: list[Priced]) -> list[Change]:
    before = {p.resource.address: p for p in base}
    after = {p.resource.address: p for p in head}
    changes = []
    for address in list(after) + [a for a in before if a not in after]:
        b, a = before.get(address), after.get(address)
        if b is None:
            action = ADDED
        elif a is None:
            action = REMOVED
        elif _fingerprint(a) != _fingerprint(b):
            action = CHANGED
        else:
            action = UNCHANGED
        changes.append(Change(address, action, b, a))
    return changes


# ── Policy ───────────────────────────────────────────────────────────────

def known_delta(changes: list[Change]) -> Decimal:
    return sum((c.delta for c in changes if c.action != UNCHANGED and c.delta is not None), D0)


def _unpriced(p: Priced | None) -> bool:
    return p is not None and p.monthly is None and p.basis != FREE


def evaluate_policy(env: Environment, base: Totals, head: Totals, changes: list[Change],
                    has_baseline: bool) -> tuple[str, list[str]]:
    status, reasons = OK, []
    delta = known_delta(changes) if has_baseline else head.monthly - base.monthly
    if env.budget_monthly is not None and head.monthly > env.budget_monthly:
        status = OVER_BUDGET
        reasons.append(f"over the {env.name} budget")
    if has_baseline:
        if env.review_threshold_monthly is not None and delta > env.review_threshold_monthly:
            status = max(status, REVIEW, key=_STATUS_RANK.get)
            reasons.append("above the review threshold")
        if env.review_threshold_percent is not None and base.monthly > 0 and \
                delta / base.monthly * 100 > env.review_threshold_percent:
            status = max(status, REVIEW, key=_STATUS_RANK.get)
            reasons.append("above the percentage threshold")
    new_unknown = [c for c in changes if has_baseline and c.action in (ADDED, CHANGED) and _unpriced(c.after)]
    if new_unknown:
        status = max(status, REVIEW, key=_STATUS_RANK.get)
        reasons.append(f"{len(new_unknown)} changed resource(s) could not be priced")
    return status, reasons


def apply_guardrails(env: EnvReport, policy: Policy, bicep: BicepIndex, rel_path: str) -> None:
    """Org guardrails on resources this PR adds or changes: rules and required tags."""
    for c in env.changes:
        if c.action not in (ADDED, CHANGED) or c.after is None or c.after.basis == FREE:
            continue
        r = c.after.resource
        line = bicep.changed_line(r.module) if bicep.lines else None
        sku = str(r.sku.get("name", "")) if isinstance(r.sku, dict) else ""
        for rule in policy.rules:
            if fnmatch.fnmatch(r.type, rule.type) and fnmatch.fnmatch(sku.lower(), rule.sku.lower()):
                reason = f"guardrail {rule.id}: {display_name(r)} ({rule.reason or 'needs review'})"
                _flag(env, reason, rule.owners)
                if line:
                    env.annotations.append({"path": rel_path, "start_line": line, "end_line": line,
                                            "annotation_level": "warning", "title": f"Guardrail {rule.id} ({env.name})",
                                            "message": rule.reason or "Needs review by the org policy"})
        if policy.required_tags and isinstance(r.tags, dict):
            present = {str(k).lower() for k in r.tags}
            missing = [t for t in policy.required_tags if t.lower() not in present]
            if missing:
                _flag(env, f"{display_name(r)} is missing required tags: {', '.join(missing)}", [])
                if line:
                    env.annotations.append({"path": rel_path, "start_line": line, "end_line": line,
                                            "annotation_level": "warning",
                                            "title": f"Missing required tags ({env.name})",
                                            "message": f"{display_name(r)}: add {', '.join(missing)}"})


def _flag(env: EnvReport, reason: str, owners: list[str]) -> None:
    if _STATUS_RANK[env.status] < _STATUS_RANK[REVIEW]:
        env.status = REVIEW
    env.reasons.append(reason)
    env.owners = sorted({*env.owners, *owners})


def check_budget(policy: Policy, envs: list[EnvReport], book: PriceBook | None = None) -> dict | None:
    """Forecast spend + this PR's monthly change, against the Azure budget's own alert thresholds."""
    b = policy.budget
    if b is None:
        return None
    covered = [e for e in envs if not b.environments or e.name in b.environments]
    result: dict[str, Any] = {"name": b.name, "scope": b.scope, "amount": b.amount, "currency": b.currency,
                              "as_of": b.as_of, "environments": [e.name for e in covered],
                              "forecast": b.forecast_monthly, "actual": b.actual_monthly}
    delta = sum((e.delta for e in covered if e.has_baseline), D0)
    unpriced = sum(len(e.unpriced_changes) for e in covered if e.has_baseline)
    if unpriced:
        result["note"] = (f"{unpriced} changed resource(s) could not be priced and are not in this projection")
    if b.currency != policy.currency:
        rate = book.fx(policy.currency, b.currency) if book is not None else None
        if rate is None:
            result["status"] = "unknown"
            result["note"] = f"Budget is in {b.currency} but prices are in {policy.currency}; not compared"
            return result
        delta = delta * rate
        result["fx"] = {"from": policy.currency, "to": b.currency, "rate": float(round(rate, 6)),
                        "note": f"Change converted at 1 {policy.currency} = {rate:.4f} {b.currency}, the rate "
                                "implied by Azure retail prices"}
    base = b.forecast_monthly if b.forecast_monthly is not None else b.actual_monthly
    result["delta"] = delta
    if base is None:
        result["status"] = "unknown"
        result["note"] = "Set forecast_monthly (or let Tier 2 read it from Azure) to compare"
        return result
    projected = base + delta
    percent = projected / b.amount * 100 if b.amount else None
    result.update(projected=projected, percent=percent, base_percent=base / b.amount * 100 if b.amount else None)
    if percent is not None and percent >= b.over_at_percent:
        status, reason = OVER_BUDGET, f"would take the {b.name} forecast to {percent:.0f}% (over {b.over_at_percent:.0f}%)"
    elif percent is not None and delta > 0 and percent >= b.review_at_percent:
        status, reason = REVIEW, f"would take the {b.name} forecast to {percent:.0f}% (alert at {b.review_at_percent:.0f}%)"
    else:
        status, reason = OK, ""
    result["status"] = status
    if reason:
        for e in covered:
            if _STATUS_RANK[status] > _STATUS_RANK[e.status]:
                e.status = status
            e.reasons.append(reason)
    return result


# ── Recommendations ──────────────────────────────────────────────────────

class BicepIndex:
    """Find module blocks and property lines in the Bicep source for suggested changes."""

    _MODULE = re.compile(r"^(module|resource)\s+(\w+)\s+'[^']*'\s*=")

    def __init__(self, path: Path | None, base_path: Path | None = None):
        self.path = path
        self.lines = path.read_text(encoding="utf-8").splitlines() if path and path.exists() and path.suffix == ".bicep" else []
        self.blocks: dict[str, tuple[int, int]] = {}
        # 1-based head line numbers added or modified relative to the target branch: the lines GitHub
        # shows on the right side of the PR diff, where review comments and annotations can attach.
        self.changed: set[int] = set()
        if self.lines and base_path and base_path.exists():
            base = base_path.read_text(encoding="utf-8").splitlines()
            for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, base, self.lines, autojunk=False).get_opcodes():
                if tag in ("replace", "insert"):
                    self.changed.update(range(j1 + 1, j2 + 1))
        starts = [(i, m.group(2)) for i, line in enumerate(self.lines) if (m := self._MODULE.match(line))]
        for n, (start, symbol) in enumerate(starts):
            end = starts[n + 1][0] if n + 1 < len(starts) else len(self.lines)
            self.blocks[symbol.lower()] = (start, end)
            for j in range(start, min(end, start + 6)):
                m = re.match(r"^\s*name:\s*'([^']+)'", self.lines[j])
                if m:
                    self.blocks[m.group(1).lower()] = (start, end)
                    break

    def block(self, module: str) -> tuple[int, int] | None:
        return self.blocks.get(module.lower()) or self.blocks.get(module.replace("Deployment", "").lower())

    def changed_line(self, module: str) -> int | None:
        """First line of the module's block that this PR changed, else the module's declaration line."""
        block = self.block(module)
        if not block:
            return None
        hits = sorted(n for n in self.changed if block[0] < n <= block[1])
        return hits[0] if hits else block[0] + 1

    def find(self, module: str, pattern: str) -> tuple[int, str] | None:
        block = self.block(module)
        if not block:
            return None
        rx = re.compile(pattern)
        for i in range(*block):
            if rx.search(self.lines[i]):
                return i + 1, self.lines[i]
        return None


def recommend(env: EnvReport, book: PriceBook, usage: Usage, bicep: BicepIndex) -> list[Recommendation]:
    recs: list[Recommendation] = []
    focus = [c for c in env.changes if c.action in (ADDED, CHANGED) and c.after]
    for change in focus:
        p = change.after
        r = p.resource
        if r.type == "microsoft.app/containerapps" and p.monthly:
            scale = (r.properties.get("template") or {}).get("scale") or {}
            min_r = scale.get("minReplicas")
            if isinstance(min_r, int) and min_r >= 1:
                per_replica = p.monthly / min_r
                saving = per_replica * min_r
                loc = bicep.find(r.module, r"scaleMinReplicas\s*:\s*\d+")
                recs.append(Recommendation(
                    id=f"aca-scale-to-zero:{r.address}",
                    title=f"Let {display_name(r)} scale to zero",
                    detail=f"min {min_r} replica(s) keep {p.summary.split(' · min')[0]} running all month.",
                    address=r.address, monthly_saving=saving,
                    tradeoff="Expect cold starts of a few seconds. Keep 1 replica for latency-sensitive, "
                             "user-facing traffic or in-memory sessions.",
                    file=str(bicep.path) if loc else "", line=loc[0] if loc else None,
                    original=loc[1] if loc else "",
                    suggestion=re.sub(r"(scaleMinReplicas\s*:\s*)\d+", r"\g<1>0", loc[1]) if loc else ""))
        if r.type == "microsoft.containerregistry/registries" and str(r.sku.get("name", "")).lower() == "premium":
            standard = price(Resource(**{**r.__dict__, "sku": {"name": "Standard"}}), book, usage)
            if standard.monthly is not None and p.monthly is not None and p.monthly > standard.monthly:
                loc = bicep.find(r.module, r"acrSku\s*:\s*'Premium'")
                recs.append(Recommendation(
                    id=f"acr-standard:{r.address}", title=f"Use Standard for {display_name(r)}",
                    detail="Premium is only needed for geo-replication, private endpoints or content trust.",
                    address=r.address, monthly_saving=p.monthly - standard.monthly,
                    tradeoff="Check that no private endpoint or replica depends on Premium.",
                    file=str(bicep.path) if loc else "", line=loc[0] if loc else None,
                    original=loc[1] if loc else "", suggestion=loc[1].replace("'Premium'", "'Standard'") if loc else ""))
        if r.type == "microsoft.operationalinsights/workspaces":
            for comp in p.components:
                if comp.label.startswith("Retention beyond") and comp.monthly:
                    recs.append(Recommendation(
                        id=f"la-retention:{r.address}", title=f"Keep {display_name(r)} at 31 days interactive retention",
                        detail="Retention beyond 31 days is billed per GB-month; long-term archive is cheaper.",
                        address=r.address, monthly_saving=comp.monthly,
                        tradeoff="Older logs are only available through search jobs or restore."))
        if r.type == "microsoft.cognitiveservices/accounts/deployments" and "provisioned" in str(r.sku.get("name", "")).lower():
            recs.append(Recommendation(
                id=f"ptu-reservation:{r.address}", title=f"Reserve PTUs for {display_name(r)}",
                detail="This estimate uses the hourly PTU rate. A monthly or yearly PTU reservation is cheaper for "
                       "steady workloads.", address=r.address, monthly_saving=None,
                tradeoff="A reservation is a commitment; size it from observed utilisation."))
    recs.sort(key=lambda x: x.monthly_saving or D0, reverse=True)
    return recs


def _line_source(template: str) -> str:
    """Line numbers come from Bicep; a compiled main.json maps through the main.bicep next to it."""
    path = Path(template)
    return path.with_suffix(".bicep").as_posix() if path.suffix.lower() == ".json" else path.as_posix()


def annotate(env: EnvReport, bicep: BicepIndex, rel_path: str, currency: str) -> list[dict]:
    """Check-run annotations: the monthly change of each changed resource, on the line that changed it."""
    from .narrate import fmt_money  # local import: narrate imports engine types

    out = []
    if not bicep.lines:
        return out
    for c in env.changes:
        if c.action == UNCHANGED or c.current.basis == FREE:
            continue
        line = bicep.changed_line(c.current.resource.module)
        if line is None:
            continue
        name = display_name(c.current.resource)
        before = c.before.summary if c.before else "new"
        after = c.after.summary if c.after else "removed"
        if c.delta is None:
            amount, level = "not priced", "notice"
        else:
            amount = f"{fmt_money(c.delta, currency, signed=True)}/mo"
            level = "warning" if c.delta > 0 else "notice"
        out.append({"path": rel_path, "start_line": line, "end_line": line, "annotation_level": level,
                    "title": f"{amount} · {name} ({env.name})",
                    "message": f"{before} → {after}" if c.action == CHANGED else f"{c.action}: {after if c.after else before}"})
    return out


def display_name(resource: Resource) -> str:
    if resource.type == "microsoft.cognitiveservices/accounts/deployments":
        model = (resource.properties.get("model") or {}) if isinstance(resource.properties, dict) else {}
        if isinstance(model, dict) and isinstance(model.get("name"), str):
            base = re.sub(r"Deployment", "", resource.module)
            return f"{base[0].lower() + base[1:]}/{model['name']}"
    module = re.sub(r"Deployment", "", resource.module) or resource.module
    module = module[0].lower() + module[1:] if module else module
    leaf = resource.address.split("/")[-1]
    generic = {"containerapp", "registry", "loganalyticsworkspace", "cognitiveservice", "managedenvironment",
               "keyvault", "component", "foundryaccount", "workspace", "vault", "account", "appinsights"}
    if resource.address.count("/") == 0 or leaf.lower().split("[")[0] in generic or leaf.lower() == module.lower():
        suffix = "[" + leaf.split("[", 1)[1] if "[" in leaf else ""
        return module + suffix
    return f"{module}/{leaf}"


# ── Orchestration ────────────────────────────────────────────────────────

def build_report(policy: Policy, head_root: Path, base_root: Path | None, book: PriceBook,
                 observed: dict[str, dict] | None = None, head_ref: str = "", base_ref: str = "") -> Report:
    usage = Usage(policy.usage, observed)
    envs: list[EnvReport] = []
    for env in policy.environments:
        params = env.parameters
        head_res, notes = resolve_side(head_root / policy.template, head_root / params if params else None, env, policy)
        base_res: list[Resource] = []
        has_baseline = base_root is not None and (base_root / policy.template).exists()
        if has_baseline:
            base_params = base_root / params if params else None
            try:
                base_res, _ = resolve_side(base_root / policy.template,
                                           base_params if base_params and base_params.exists() else None, env, policy)
            except (ValueError, OSError) as exc:
                # A broken target branch must not hide this PR's cost: price the PR without a baseline.
                has_baseline = False
                notes.append(f"Target branch template could not be compiled, so there is no baseline: {str(exc)[:300]}")
        head = price_resources(head_res, book, usage)
        base = price_resources(base_res, book, usage)
        changes = diff(base, head)
        bt, ht = Totals.of(base), Totals.of(head)
        status, reasons = evaluate_policy(env, bt, ht, changes, has_baseline)
        report = EnvReport(env.name, params, base, head, changes, bt, ht, env.budget_monthly, status, reasons,
                           notes, has_baseline=has_baseline)
        source = _line_source(policy.template)
        bicep = BicepIndex(head_root / source, base_root / source if base_root else None)
        report.recommendations = recommend(report, book, usage, bicep)
        report.annotations = annotate(report, bicep, source, policy.currency)
        for rec in report.recommendations:
            rec.in_diff = rec.line is not None and rec.line in bicep.changed
        apply_guardrails(report, policy, bicep, source)
        envs.append(report)
    book.save()
    budget_check = check_budget(policy, envs, book)
    for e in envs:  # owners are asked only when their environment needs a decision
        env_policy = next((p for p in policy.environments if p.name == e.name), None)
        if e.status != OK:
            e.owners = sorted({*e.owners, *(env_policy.owners if env_policy else []), *policy.owners})
    rep = Report(policy.currency, envs, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 head_ref=head_ref, base_ref=base_ref, tier="observed" if observed else "static", policy=policy)
    rep.budget_check = budget_check
    rep.pricing = {"source": "negotiated" if book.sheet_hits else "retail", "sheet": book.sheet_name,
                   "matched_meters": len(book.sheet_hits)}
    from .narrate import summarize  # local import: narrate depends on the report types
    rep.summary = summarize(rep)
    return rep


# ── Serialisation (the JSON contract Haris reads back) ───────────────────

def _num(d: Decimal | None) -> float | None:
    return None if d is None else float(d.quantize(Decimal("0.01")))


def _priced_dict(p: Priced | None) -> dict | None:
    if p is None:
        return None
    return {"monthly": _num(p.monthly), "low": _num(p.span()[0]), "high": _num(p.span()[1]), "basis": p.basis,
            "service": p.service, "summary": p.summary, "note": p.note,
            "components": [{"label": c.label, "quantity": float(c.quantity), "unit": c.unit,
                            "unit_price": None if c.unit_price is None else float(c.unit_price),
                            "monthly": _num(c.monthly), "meter": c.meter, "basis": c.basis} for c in p.components]}


def to_dict(report: Report, include_unchanged: bool = True) -> dict[str, Any]:
    envs = []
    for e in report.environments:
        priced, billable = e.coverage
        envs.append({
            "name": e.name, "parameters": e.parameters, "status": e.status, "reasons": e.reasons,
            "has_baseline": e.has_baseline,
            "base": {"monthly": _num(e.base_totals.monthly), "low": _num(e.base_totals.low), "high": _num(e.base_totals.high)},
            "head": {"monthly": _num(e.head_totals.monthly), "low": _num(e.head_totals.low), "high": _num(e.head_totals.high)},
            "delta": _num(e.delta), "percent": _num(e.percent), "budget": _num(e.budget),
            "coverage": {"priced": priced, "billable": billable, "free": len(e.free)},
            "changes": [{"address": c.address, "name": display_name(c.current.resource), "type": c.current.resource.type,
                         "action": c.action, "delta": _num(c.delta), "before": _priced_dict(c.before),
                         "after": _priced_dict(c.after)}
                        for c in e.changes if include_unchanged or c.action != UNCHANGED],
            "recommendations": [{"id": r.id, "title": r.title, "detail": r.detail, "address": r.address,
                                 "monthly_saving": _num(r.monthly_saving), "tradeoff": r.tradeoff,
                                 "file": r.file, "line": r.line, "suggestion": r.suggestion}
                                for r in e.recommendations],
            "notes": e.notes, "owners": e.owners,
        })
    return {"schema": SCHEMA_VERSION, "currency": report.currency, "generated_at": report.generated_at,
            "head_ref": report.head_ref, "base_ref": report.base_ref, "tier": report.tier,
            "status": report.status, "summary": report.summary, "environments": envs,
            "budget": None if report.budget_check is None else {
                k: (_num(v) if isinstance(v, Decimal) else v) for k, v in report.budget_check.items()},
            "pricing": report.pricing,
            "source": "Azure Retail Prices API (public list prices)" if report.pricing.get("source") != "negotiated"
            else f"Negotiated price sheet {report.pricing.get('sheet', '')} over the Azure Retail Prices API"}
