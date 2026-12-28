"""`scan` and `fix`: find waste in what a repository already deploys, and patch it.

``scan`` prices every environment of the default branch, runs the optimisation
rules in ``optimize.yml`` and the org guardrails, and writes findings. Each
saving comes from re-pricing the resource with the change applied, so it has
the same evidence (meters, quantities, basis) as a PR review.

``fix`` turns findings into file edits. An edit is only produced when the value
can be traced to exactly one place: the environment's parameters file, a
parameter default, or a literal in the template. A non-production rule never
edits a value production shares; it overrides it in that environment's
parameters instead. Anything else is reported as a manual fix, with the reason.
"""

from __future__ import annotations

import copy
import difflib
import fnmatch
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .catalog import CatalogError, Scope, Unresolved
from .engine import _line_source, display_name, price_resources, resolve_side
from .model import FREE, UNKNOWN, Priced, Resource
from .policy import Environment, Policy
from .pricers import Usage, price
from .prices import PriceBook

D0 = Decimal(0)


@dataclass
class Rule:
    id: str
    title: str
    types: list[str]
    stage: str = "any"
    when: str = "true"
    set: dict[str, str] = field(default_factory=dict)
    keys: list[str] = field(default_factory=list)
    detail: str = ""
    tradeoff: str = ""
    advisory: bool = False
    saving: str = ""  # "all": removing the resource saves its whole cost
    group: str = ""   # title for a pull request that applies this rule to several resources


@dataclass
class Edit:
    file: str          # relative to the repository root
    line: int          # 1-based; for an insert, the new line goes after this one
    old: str
    new: str
    insert: bool = False


@dataclass
class Finding:
    rule: str
    title: str
    environment: str
    address: str
    resource: str
    type: str
    current: Decimal | None
    proposed: Decimal | None
    saving: Decimal | None
    basis: str
    detail: str = ""
    tradeoff: str = ""
    fix: str = "manual"      # auto | manual | advisory
    reason: str = ""         # why there is no automatic fix
    change: str = ""         # human-readable "sku.name: Premium -> Standard"
    edits: list[Edit] = field(default_factory=list)
    file: str = ""
    line: int | None = None
    evidence: list[dict] = field(default_factory=list)
    group: str = ""


@lru_cache(maxsize=1)
def builtin_rules() -> list[Rule]:
    data = yaml.safe_load((resources.files("haris_preflight") / "optimize.yml").read_text(encoding="utf-8")) or []
    rules = []
    for raw in data:
        types = raw["type"] if isinstance(raw["type"], list) else [raw["type"]]
        rules.append(Rule(id=raw["id"], title=raw["title"], types=[t.lower() for t in types],
                          stage=raw.get("stage", "any"), when=str(raw.get("when", "true")),
                          set=dict(raw.get("set") or {}), keys=list(raw.get("keys") or []),
                          detail=raw.get("detail", ""), tradeoff=raw.get("tradeoff", ""),
                          advisory=bool(raw.get("advisory")), saving=str(raw.get("saving", "")),
                          group=raw.get("group", "")))
    return rules


# ── Applying a change to a resource (for re-pricing) ────────────────────

def _get(resource: Resource, path: str) -> Any:
    head, _, rest = path.partition(".")
    node: Any = resource.sku if head == "sku" else resource.properties
    for part in rest.split("."):
        if not isinstance(node, dict):
            return None
        node = next((v for k, v in node.items() if k.lower() == part.lower()), None)
    return node


def _with(resource: Resource, changes: dict[str, Any]) -> Resource:
    clone = Resource(**{**resource.__dict__, "sku": copy.deepcopy(resource.sku),
                        "properties": copy.deepcopy(resource.properties)})
    for path, value in changes.items():
        head, _, rest = path.partition(".")
        node = clone.sku if head == "sku" else clone.properties
        parts = rest.split(".")
        for part in parts[:-1]:
            key = next((k for k in node if k.lower() == part.lower()), part)
            node = node.setdefault(key, {})
        key = next((k for k in node if k.lower() == parts[-1].lower()), parts[-1])
        node[key] = value
    return clone


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


# ── Locating the source of a value ───────────────────────────────────────

_KEY_LINE = re.compile(r"^(\s*)([A-Za-z_][\w]*)\s*:\s*(.+?)\s*(//.*)?$")


def _bicep_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "\\'") + "'"


def _same(text: str, value: Any) -> bool:
    """Does a Bicep/JSON literal equal a resolved value?"""
    text = text.strip().rstrip(",")
    if (text.startswith("'") and text.endswith("'")) or (text.startswith('"') and text.endswith('"')):
        return text[1:-1] == str(value)
    if text in ("true", "false"):
        return isinstance(value, bool) and value == (text == "true")
    try:
        return not isinstance(value, bool) and Decimal(text) == Decimal(str(value))
    except Exception:
        return False


def _param_file_entry(lines: list[str], name: str) -> tuple[int, str] | None:
    """(0-based line, literal text) of a parameter's value in a parameters JSON or .bicepparam file."""
    rx_json = re.compile(r'^\s*"' + re.escape(name) + r'"\s*:', re.IGNORECASE)
    for i, line in enumerate(lines):
        m = re.match(r"^\s*param\s+" + re.escape(name) + r"\s*=\s*(.+?)\s*$", line, re.IGNORECASE)
        if m:
            return i, m.group(1)
        if rx_json.match(line):
            for j in range(i, min(i + 4, len(lines))):
                v = re.search(r'"value"\s*:\s*("(?:[^"\\]|\\.)*"|-?[\d.]+|true|false)', lines[j])
                if v:
                    return j, v.group(1)
            return i, ""
    return None


@dataclass
class Located:
    edits: list[Edit]
    reason: str = ""


def locate(root: Path, policy: Policy, env: Environment, resource: Resource, keys: list[str],
           old: Any, new: Any, nonprod_only: bool) -> Located:
    source = _line_source(policy.template)
    bicep_path = root / source
    if not bicep_path.exists() or bicep_path.suffix != ".bicep":
        return Located([], f"no Bicep source next to {policy.template}")
    lines = bicep_path.read_text(encoding="utf-8").splitlines()
    from .engine import BicepIndex

    index = BicepIndex(bicep_path)
    block = index.block(resource.module)
    if not block:
        return Located([], f"`{resource.module}` is not declared in {source}")
    want = [k.lower() for k in keys]
    literals, params = [], []
    for i in range(block[0], block[1]):
        m = _KEY_LINE.match(lines[i])
        if not m or m.group(2).lower() not in want:
            continue
        expr = m.group(3)
        if _same(expr, old):
            literals.append((want.index(m.group(2).lower()), i, expr))
        elif re.fullmatch(r"[A-Za-z_]\w*", expr):
            params.append((want.index(m.group(2).lower()), i, expr))
    sharing = [e.name for e in policy.environments if e.name != env.name and e.parameters and env.parameters
               and Path(e.parameters) == Path(env.parameters)]
    if nonprod_only and sharing and (literals or params):
        return Located([], f"{env.parameters} is also used by {', '.join(sharing)}; give {env.name} its own "
                           "parameters file to fix it there")
    if literals:
        literals.sort()
        if len({x[0] for x in literals}) == len(literals) or len(literals) == 1:
            _, i, expr = literals[0]
        else:
            return Located([], f"several lines set {old!r} in `{resource.module}`")
        if nonprod_only:
            # Never change a value every environment deploys: override it in this environment only.
            return _parameterize(root, source, lines, i, expr, resource, env, old, new)
        new_line = lines[i].replace(expr, _bicep_literal(new), 1)
        return Located([Edit(source, i + 1, lines[i], new_line)])
    if not params:
        local = re.match(r"^module\s+\w+\s+'([^']+\.bicep)'", lines[block[0]])
        if local:
            return Located([], f"the value is set inside {local.group(1)}; pass it in as a module parameter "
                               "to fix it per environment")
        return Located([], f"could not find where {', '.join(keys)} is set for `{resource.module}` in {source}")
    params.sort()
    name = params[0][2]
    pfile = root / env.parameters if env.parameters else None
    if pfile and pfile.exists():
        plines = pfile.read_text(encoding="utf-8").splitlines()
        entry = _param_file_entry(plines, name)
        if entry is not None:
            j, literal = entry
            if not literal or not _same(literal, old):
                return Located([], f"parameter `{name}` in {env.parameters} is not a plain value")
            if pfile.suffix == ".bicepparam":
                new_text = plines[j].replace(literal, _bicep_literal(new), 1)
            else:
                new_text = plines[j].replace(literal, json.dumps(_plain(new)), 1)
            return Located([Edit(env.parameters, j + 1, plines[j], new_text)])
    default = next(((i, m) for i, line in enumerate(lines)
                    if (m := re.match(r"^param\s+" + re.escape(name) + r"\s+\S+\s*=\s*(.+?)\s*(//.*)?$", line))), None)
    if default is None or not _same(default[1].group(1), old):
        return Located([], f"parameter `{name}` has no plain default to change")
    i, m = default
    if not nonprod_only:
        return Located([Edit(source, i + 1, lines[i], lines[i].replace(m.group(1), _bicep_literal(new), 1))])
    # Non-production only: override the shared default in this environment's parameters.
    override = _override_edit(root, env, name, new)
    if isinstance(override, str):
        return Located([], f"`{name}` defaults to {m.group(1)} for every environment and {override}")
    return Located([override])


def _param_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float, Decimal)):
        return "int"
    return "string"


def _override_edit(root: Path, env: Environment, name: str, new: Any) -> Edit | str:
    """An insert that sets one parameter in the environment's parameters file."""
    pfile = root / env.parameters if env.parameters else None
    if not pfile or not pfile.exists():
        return f"{env.name} has no parameters file to override it in"
    plines = pfile.read_text(encoding="utf-8").splitlines()
    if pfile.suffix == ".bicepparam":
        return Edit(env.parameters, len(plines), plines[-1] if plines else "",
                    f"param {name} = {_bicep_literal(new)}", insert=True)
    anchor = next((j for j, line in enumerate(plines) if re.search(r'"parameters"\s*:\s*\{\s*$', line)), None)
    if anchor is None:
        return f"could not add `{name}` to {env.parameters}"
    nxt = plines[anchor + 1] if anchor + 1 < len(plines) else ""
    has_next = bool(nxt.strip()) and not nxt.strip().startswith("}")
    indent = re.match(r"^(\s*)", nxt).group(1) if has_next else re.match(r"^(\s*)", plines[anchor]).group(1) + "  "
    return Edit(env.parameters, anchor + 1, plines[anchor],
                f'{indent}"{name}": {{ "value": {json.dumps(_plain(new))} }}{"," if has_next else ""}', insert=True)


def _parameterize(root: Path, source: str, lines: list[str], i: int, expr: str, resource: Resource,
                  env: Environment, old: Any, new: Any) -> Located:
    """A value hard-coded for every environment: make it a parameter whose default is today's value
    (production keeps it) and override it in this environment's parameters only."""
    key = _KEY_LINE.match(lines[i]).group(2)
    declared = next((m.group(2) for n in range(i, -1, -1)
                     if (m := re.match(r"^(module|resource)\s+(\w+)\s", lines[n]))), None)
    symbol = declared or re.sub(r"\W", "", resource.module.split("[")[0]) or "resource"
    # Name it after the enclosing object too (sku.name -> storageSkuName), skipping wrappers.
    indent = len(lines[i]) - len(lines[i].lstrip())
    parent = ""
    for n in range(i - 1, -1, -1):
        m = re.match(r"^(\s*)(\w+)\s*:\s*\{\s*$", lines[n])
        if m and len(m.group(1)) < indent:
            parent = "" if m.group(2).lower() in ("params", "properties") else m.group(2)
            break
        if re.match(r"^(resource|module)\b", lines[n]):
            break
    parts = [symbol, parent, key]
    name = "".join(p[0].upper() + p[1:] for p in parts if p)
    name = name[0].lower() + name[1:]
    if any(re.match(r"^param\s+" + re.escape(name) + r"\b", line) for line in lines):
        return Located([], f"`{key}` is hard-coded for every environment in {source}:{i + 1}, and a parameter "
                           f"named `{name}` already exists")
    override = _override_edit(root, env, name, new)
    if isinstance(override, str):
        return Located([], f"`{key}` is hard-coded for every environment in {source}:{i + 1}; {override}")
    # Declare the parameter just before the first variable, resource or module (above its decorators).
    first = next((n for n, line in enumerate(lines)
                  if re.match(r"^(var|resource|module|output|func|type)\b", line)), len(lines))
    while first > 0 and (lines[first - 1].startswith(("@", "//")) or not lines[first - 1].strip()):
        first -= 1
    declaration = (f"\n@description('{key} for {symbol}. Production keeps the default; Haris Preflight "
                   f"overrides it per environment.')\nparam {name} {_param_type(old)} = {_bicep_literal(old)}")
    anchor = max(first - 1, 0)
    return Located([
        Edit(source, i + 1, lines[i], lines[i].replace(expr, name, 1)),
        Edit(source, anchor + 1, lines[anchor] if lines else "", declaration, insert=True),
        override,
    ])


# ── Scan ─────────────────────────────────────────────────────────────────

@dataclass
class EnvSummary:
    name: str
    stage: str
    monthly: Decimal
    priced: int
    billable: int


@dataclass
class ScanReport:
    currency: str
    generated: str
    environments: list[EnvSummary]
    findings: list[Finding]
    ref: str = ""
    policy: str = ""

    # Totals are the sum of the rounded rows, so a table and its total always agree.
    @property
    def potential(self) -> Decimal:
        return sum((round(f.saving, 2) for f in self.findings if f.saving and f.saving > 0), D0)

    @property
    def fixable(self) -> Decimal:
        return sum((round(f.saving, 2) for f in self.findings if f.fix == "auto" and f.saving and f.saving > 0), D0)


def _evidence(p: Priced) -> list[dict]:
    return [{"label": c.label, "meter": c.meter, "quantity": str(c.quantity), "unit": c.unit,
             "unit_price": str(c.unit_price), "monthly": str(c.monthly)} for c in p.components]


def scan(policy: Policy, root: Path, book: PriceBook, observed: dict | None = None, ref: str = "",
         rules: list[Rule] | None = None) -> ScanReport:
    usage = Usage(policy.usage, observed)
    rules = [r for r in (rules or builtin_rules()) if r.id not in policy.optimize_disabled]
    findings: list[Finding] = []
    summaries: list[EnvSummary] = []
    source = _line_source(policy.template)
    from .engine import BicepIndex

    index = BicepIndex(root / source)
    for env in policy.environments:
        resolved, _ = resolve_side(root / policy.template, root / env.parameters if env.parameters else None,
                                   env, policy)
        priced = price_resources(resolved, book, usage)
        types = {p.resource.type for p in priced}
        billable = [p for p in priced if p.basis != FREE]
        summaries.append(EnvSummary(env.name, "prod" if env.is_prod else "nonprod",
                                    sum((p.monthly for p in billable if p.monthly is not None), D0),
                                    sum(1 for p in billable if p.basis != UNKNOWN), len(billable)))
        for p in priced:
            r = p.resource
            for rule in rules:
                if not any(fnmatch.fnmatch(r.type, t) for t in rule.types):
                    continue
                if rule.stage == "nonprod" and not env.is_nonprod:
                    continue
                finding = _apply_rule(rule, p, env, policy, root, book, usage, types, index, source)
                if finding:
                    findings.append(finding)
            findings += _policy_findings(policy, p, env, index, source)
            if env.is_prod and "commitment-discount" not in policy.optimize_disabled:
                found = _commitment_finding(p, env, policy.currency, index, source, bool(book.sheet_hits))
                if found:
                    findings.append(found)
    findings.sort(key=lambda f: (-(f.saving or D0), f.environment, f.rule, f.address))
    return ScanReport(policy.currency, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), summaries,
                      findings, ref=ref, policy=policy.source)


def _apply_rule(rule: Rule, p: Priced, env: Environment, policy: Policy, root: Path, book: PriceBook,
                usage: Usage, types: set[str], index, source: str) -> Finding | None:
    r = p.resource
    scope = Scope(r, {"_types": types})
    try:
        if not scope.eval(rule.when):
            return None
        changes = {path: scope.eval(expr) for path, expr in rule.set.items()}
    except Unresolved:
        return None
    except CatalogError as exc:
        raise CatalogError(f"optimize rule {rule.id}: {exc}") from exc
    changes = {k: _plain(v) for k, v in changes.items()}
    name = display_name(r)
    proposed_priced = price(_with(r, changes), book, usage) if changes else None
    current = p.monthly
    if rule.saving == "all":
        proposed = D0 if current is not None else None
    else:
        proposed = proposed_priced.monthly if proposed_priced else None
    saving = current - proposed if current is not None and proposed is not None else None
    if saving is not None and saving <= 0 and not rule.advisory:
        return None
    described = ", ".join(f"{k}: {_get(r, k)} → {v}" for k, v in changes.items())
    block_line = index.changed_line(r.module) if index.lines else None
    finding = Finding(rule=rule.id, title=rule.title.replace("{name}", name), environment=env.name,
                      address=r.address, resource=name, type=r.type, current=current, proposed=proposed,
                      saving=saving, basis=p.basis, detail=rule.detail, tradeoff=rule.tradeoff, change=described,
                      file=source if block_line else "", line=block_line, group=rule.group,
                      evidence=_evidence(p) + ([{"label": "→ after the change", "meter": "", "quantity": "",
                                                 "unit": "", "unit_price": "",
                                                 "monthly": str(proposed)}] if proposed is not None else []))
    if saving is None and current is not None and proposed is None:
        finding.reason = "the new configuration could not be priced"
    if rule.advisory or not changes:
        finding.fix = "advisory"
        return finding
    if len(changes) != 1:
        finding.reason = "needs more than one change"
        return finding
    path, new = next(iter(changes.items()))
    located = locate(root, policy, env, r, rule.keys, _get(r, path), new, rule.stage == "nonprod")
    if located.edits:
        finding.fix, finding.edits = "auto", located.edits
        finding.file, finding.line = located.edits[0].file, located.edits[0].line
    else:
        finding.reason = located.reason
    return finding


_COMMITMENT_LABELS = {"savings_plan_1y": "1-year savings plan", "savings_plan_3y": "3-year savings plan",
                      "reservation_1y": "1-year reservation", "reservation_3y": "3-year reservation"}


def _commitment_finding(p: Priced, env: Environment, currency: str, index, source: str,
                        negotiated: bool = False) -> Finding | None:
    """Steady production compute: what a savings plan or reservation would cost instead."""
    from .narrate import fmt_money

    if not p.commitments or p.monthly is None or p.monthly <= 0:
        return None
    headline = p.commitments.get("savings_plan_1y") or min(p.commitments.values())
    saving = p.monthly - headline
    if saving <= 0:
        return None
    r = p.resource
    options = " · ".join(f"{_COMMITMENT_LABELS.get(k, k)} {fmt_money(v, currency)}/mo"
                         for k, v in sorted(p.commitments.items(), key=lambda kv: kv[1], reverse=True))
    line = index.changed_line(r.module) if index.lines else None
    return Finding(rule="commitment-discount", title=f"Cover {display_name(r)} with a savings plan or reservation",
                   environment=env.name, address=r.address, resource=display_name(r), type=r.type,
                   current=p.monthly, proposed=headline, saving=saving, basis=p.basis, fix="advisory",
                   detail=f"Pay-as-you-go {fmt_money(p.monthly, currency)}/mo. Options: {options}. The saving shown "
                          "uses the 1-year savings plan, the most flexible commitment."
                          + (" Commitment rates are retail; your agreement may discount them too." if negotiated else ""),
                   tradeoff="A commitment is billed whether or not the capacity runs; size it from steady usage "
                            "across the subscription, not one template.",
                   file=source if line else "", line=line, group="Commit to steady production compute")


def _policy_findings(policy: Policy, p: Priced, env: Environment, index, source: str) -> list[Finding]:
    """Org guardrails on everything already deployed, not only on what a PR changes."""
    r = p.resource
    out = []
    if p.basis == FREE:
        return out
    line = index.changed_line(r.module) if index.lines else None
    base = dict(environment=env.name, address=r.address, resource=display_name(r), type=r.type,
                current=p.monthly, proposed=None, saving=None, basis=p.basis, fix="advisory",
                file=source if line else "", line=line)
    if policy.required_tags and isinstance(r.tags, dict):
        present = {str(k).lower() for k in r.tags}
        missing = [t for t in policy.required_tags if t.lower() not in present]
        if missing:
            out.append(Finding(rule="required-tags", title=f"Add required tags to {display_name(r)}",
                               detail=f"Missing: {', '.join(missing)}", **base))
    sku = str(r.sku.get("name", "")) if isinstance(r.sku, dict) else ""
    for g in policy.rules:
        if fnmatch.fnmatch(r.type, g.type) and fnmatch.fnmatch(sku.lower(), g.sku.lower()):
            out.append(Finding(rule=f"guardrail:{g.id}", title=f"{display_name(r)} matches guardrail {g.id}",
                               detail=g.reason or "Needs review by the org policy", **base))
    return out


# ── Output ───────────────────────────────────────────────────────────────

def _num(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 2))


def to_dict(report: ScanReport) -> dict:
    return {
        "version": 1, "tool": f"haris-preflight {__version__}", "generated": report.generated, "ref": report.ref,
        "policy": report.policy, "currency": report.currency,
        "totals": {"potential_monthly_saving": _num(report.potential),
                   "auto_fixable_monthly_saving": _num(report.fixable), "findings": len(report.findings)},
        "environments": [{"name": e.name, "stage": e.stage, "monthly": _num(e.monthly),
                          "priced": e.priced, "billable": e.billable} for e in report.environments],
        "findings": [{**{k: v for k, v in asdict(f).items() if k not in ("current", "proposed", "saving")},
                      "current": _num(f.current), "proposed": _num(f.proposed), "saving": _num(f.saving)}
                     for f in report.findings],
    }


def from_dict(data: dict) -> list[Finding]:
    out = []
    for f in data.get("findings") or []:
        edits = [Edit(**e) for e in f.get("edits") or []]
        values = {k: (Decimal(str(f[k])) if f.get(k) is not None else None) for k in ("current", "proposed", "saving")}
        out.append(Finding(**{**{k: v for k, v in f.items() if k not in ("edits", "current", "proposed", "saving")},
                              **values, "edits": edits}))
    return out


def render(report: ScanReport) -> str:
    from .narrate import fmt_money

    cur = report.currency
    money = lambda d: fmt_money(d, cur) if d is not None else "not priced"  # noqa: E731
    saving_rows = [f for f in report.findings if f.saving and f.saving > 0]
    lines = [f"## Haris Preflight scan{' · ' + report.ref if report.ref else ''}", ""]
    total = sum((e.monthly for e in report.environments), D0)
    lines.append(f"**{len(report.findings)} findings · up to {fmt_money(report.potential, cur)}/mo in savings**, "
                 f"{fmt_money(report.fixable, cur)}/mo of it with an automatic fix. "
                 f"Current estimate across environments: {fmt_money(total, cur)}/mo.")
    lines += ["", "| Environment | Stage | Estimate | Priced |", "|---|---|--:|--:|"]
    for e in report.environments:
        lines.append(f"| {e.name} | {e.stage} | {fmt_money(e.monthly, cur)}/mo | {e.priced}/{e.billable} |")
    if saving_rows or report.findings:
        lines += ["", "| Saving/mo | Finding | Env | Fix |", "|--:|---|---|---|"]
        for f in report.findings:
            fix = {"auto": "✅ automatic", "advisory": "ℹ️ advisory"}.get(f.fix, "✋ manual")
            saving = fmt_money(f.saving, cur) if f.saving else ("—" if f.fix == "advisory" else "depends on usage")
            lines.append(f"| {saving} | {f.title} | {f.environment} | {fix} |")
    for f in report.findings:
        if f.fix == "advisory" and not f.saving and f.rule.startswith(("required-tags", "guardrail:")):
            continue
        lines += ["", "<details>", f"<summary><b>{f.title}</b> · {f.environment}"
                  + (f" · saves {fmt_money(f.saving, cur)}/mo" if f.saving else "") + "</summary>", ""]
        if f.detail:
            lines.append(f.detail)
        if f.change:
            lines.append(f"\n**Change:** `{f.change}` · now {money(f.current)}/mo → {money(f.proposed)}/mo")
        if f.tradeoff:
            lines.append(f"\n**Trade-off:** {f.tradeoff}")
        if f.edits:
            lines.append("\n```diff")
            for e in f.edits:
                lines.append(f"# {e.file}:{e.line}")
                if not e.insert:
                    lines.append(f"- {e.old.strip()}")
                lines.append(f"+ {e.new.strip()}")
            lines.append("```")
        elif f.reason:
            lines.append(f"\n**Manual fix:** {f.reason}.")
        lines += ["", "</details>"]
    lines += ["", f"<sub>Haris Preflight v{__version__} · savings are re-priced with the change applied, "
                  "from Azure retail prices</sub>"]
    return "\n".join(lines) + "\n"


def sarif(report: ScanReport) -> dict:
    """SARIF 2.1.0 for GitHub code scanning: one result per finding that has a file and line."""
    from .narrate import fmt_money

    rules = {f.rule: f for f in report.findings}
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "Haris Preflight", "version": __version__,
                                "informationUri": "https://github.com/jamelachahbar/haris-preflight",
                                "rules": [{"id": rid, "shortDescription": {"text": f.detail or f.title}}
                                          for rid, f in rules.items()]}},
            "results": [{
                "ruleId": f.rule, "level": "warning" if f.saving and f.saving > 0 else "note",
                "message": {"text": f"{f.title} ({f.environment})"
                                    + (f": saves {fmt_money(f.saving, report.currency)}/mo" if f.saving else "")
                                    + (f". {f.tradeoff}" if f.tradeoff else "")},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": f.file},
                                                    "region": {"startLine": f.line}}}],
                "partialFingerprints": {"preflight/v1": f"{f.rule}:{f.environment}:{f.address}"},
            } for f in report.findings if f.file and f.line],
        }],
    }


# ── Fix ──────────────────────────────────────────────────────────────────

@dataclass
class FixResult:
    applied: list[Finding]
    skipped: list[tuple[Finding, str]]
    files: dict[str, tuple[str, str]]  # file -> (before, after)

    @property
    def saving(self) -> Decimal:
        return sum((f.saving for f in self.applied if f.saving), D0)


def fix(findings: list[Finding], root: Path, rules: list[str] | None = None, environments: list[str] | None = None,
        write: bool = False) -> FixResult:
    chosen = [f for f in findings if f.fix == "auto" and f.edits
              and (not rules or f.rule in rules) and (not environments or f.environment in environments)]
    texts: dict[str, list[str]] = {}
    originals: dict[str, str] = {}
    inserts: dict[str, list[tuple[int, str]]] = {}
    applied, skipped, seen = [], [], set()
    for f in chosen:
        ok = True
        for e in f.edits:
            if e.file not in texts:
                path = root / e.file
                if not path.exists():
                    ok = False
                    break
                originals[e.file] = path.read_text(encoding="utf-8")
                texts[e.file] = originals[e.file].splitlines()
            current = texts[e.file][e.line - 1] if 0 < e.line <= len(texts[e.file]) else None
            key = (e.file, e.line, e.new, e.insert)
            if key in seen:
                continue
            if current != e.old and not (not e.insert and current == e.new):
                ok = False
                break
        if not ok:
            skipped.append((f, "the file changed since the scan"))
            continue
        for e in f.edits:
            key = (e.file, e.line, e.new, e.insert)
            if key in seen:
                continue
            seen.add(key)
            if e.insert:
                inserts.setdefault(e.file, []).append((e.line, e.new))
            else:
                texts[e.file][e.line - 1] = e.new
        applied.append(f)
    for file, items in inserts.items():
        for line, new in sorted(items, reverse=True):
            texts[file].insert(line, new)
    files = {}
    for file, lines in texts.items():
        after = "\n".join(lines) + ("\n" if originals[file].endswith("\n") else "")
        if after != originals[file]:
            files[file] = (originals[file], after)
            if write:
                (root / file).write_text(after, encoding="utf-8")
    return FixResult(applied, skipped, files)


def patch(result: FixResult) -> str:
    out = []
    for file, (before, after) in result.files.items():
        out += difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                    fromfile=f"a/{file}", tofile=f"b/{file}")
    return "".join(out)


def pr_body(result: FixResult, currency: str) -> tuple[str, str]:
    """Title and body for the fix pull request."""
    from .narrate import fmt_money

    rules = sorted({f.rule for f in result.applied})
    first = result.applied[0] if result.applied else None
    if len(result.applied) == 1 and first:
        title = first.title
    elif len(rules) == 1 and first:
        title = f"{first.group or first.title} ({len(result.applied)} resources)"
    else:
        title = f"Cost fixes from Haris Preflight ({len(result.applied)} changes)"
    title += f": save {fmt_money(result.saving, currency)}/mo" if result.saving else ""
    lines = [f"Haris Preflight found {len(result.applied)} change{'s' if len(result.applied) != 1 else ''} "
             f"saving **{fmt_money(result.saving, currency)}/mo** at Azure retail prices.", "",
             "| Saving/mo | Change | Environment |", "|--:|---|---|"]
    for f in result.applied:
        lines.append(f"| {fmt_money(f.saving, currency) if f.saving else '—'} | {f.title} | {f.environment} |")
    for f in result.applied:
        lines += ["", f"### {f.title} ({f.environment})", f.detail, ""]
        if f.change:
            lines.append(f"`{f.change}`")
        if f.tradeoff:
            lines += ["", f"**Before you merge:** {f.tradeoff}"]
    if result.skipped:
        lines += ["", "Skipped: " + "; ".join(f"{f.title} ({why})" for f, why in result.skipped)]
    lines += ["", "Preflight runs on this pull request too, so the saving shows up in its cost diff with the "
                  "meters it was priced from.", "", f"<sub>Generated by Haris Preflight v{__version__}</sub>"]
    return title, "\n".join(lines) + "\n"
