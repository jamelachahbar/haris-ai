"""cost-policy.yml: environments, budgets, review thresholds and usage assumptions."""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen


@dataclass
class Environment:
    name: str
    parameters: str | None = None
    budget_monthly: Decimal | None = None
    review_threshold_monthly: Decimal | None = None
    review_threshold_percent: Decimal | None = None
    azd_env: dict[str, str] = field(default_factory=dict)
    owners: list[str] = field(default_factory=list)  # requested as reviewers when this environment needs review
    stage: str = ""  # prod | nonprod; inferred from the name when not set

    @property
    def is_prod(self) -> bool:
        if self.stage:
            return self.stage.lower() in ("prod", "production")
        return bool(re.search(r"(^|[-_.\s])(prod|production|prd|live)([-_.\s\d]|$)", self.name.lower()))

    @property
    def is_nonprod(self) -> bool:
        """Clearly not production: marked so, or named like dev/test/staging. Ambiguous names are neither,
        so non-production rules never apply to an environment that might be production."""
        if self.stage:
            return self.stage.lower() in ("nonprod", "non-prod", "dev", "test", "staging")
        if self.is_prod:
            return False
        return bool(re.search(r"(^|[-_.\s])(dev|develop|development|test|testing|qa|uat|stg|stage|staging|sandbox|"
                              r"sbx|nonprod|non-prod|demo|preview|lab|int|integration|ci|pr)([-_.\s\d]|$)",
                              self.name.lower()))


@dataclass
class Rule:
    """A guardrail: matching added or changed resources always need review."""

    id: str
    type: str = "*"
    sku: str = "*"
    reason: str = ""
    owners: list[str] = field(default_factory=list)


@dataclass
class Budget:
    """An Azure budget the PR's change is checked against (e.g. a subscription budget).

    Tier 1 uses the forecast written here, with its as_of date; Tier 2 refreshes it from Azure.
    """

    name: str
    amount: Decimal
    currency: str = "USD"
    scope: str = "subscription"
    forecast_monthly: Decimal | None = None
    actual_monthly: Decimal | None = None
    as_of: str = ""
    review_at_percent: Decimal = Decimal(80)    # first alert threshold: needs review
    over_at_percent: Decimal = Decimal(100)     # forecast alert: over budget
    environments: list[str] = field(default_factory=list)  # environments that deploy into this scope


@dataclass
class Policy:
    template: str = "infra/main.bicep"
    currency: str = "EUR"
    region: str = "eastus2"
    environments: list[Environment] = field(default_factory=list)
    usage: dict[str, dict] = field(default_factory=dict)
    review_label: str = "cost-review"
    approval_label: str = "cost-approved"
    mode: str = "warn"  # warn | block
    changes_style: str = "diff"  # diff | table: how the comment and job summary show the changes
    budget: Budget | None = None
    required_tags: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    owners: list[str] = field(default_factory=list)
    chain: list[str] = field(default_factory=list)   # policy sources, org baseline first
    notes: list[str] = field(default_factory=list)   # values kept from the baseline, with the reason
    source: str = ""
    optimize_disabled: list[str] = field(default_factory=list)  # optimisation rule ids switched off for scan/fix
    price_sheet: str = ""  # negotiated EA/MCA price sheet: path, https URL or github:owner/repo/path@ref


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _read(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yml", ".yaml"):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise ValueError("Reading cost-policy.yml needs PyYAML (pip install pyyaml)") from exc
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


# ── Layering ─────────────────────────────────────────────────────────────

MAX_DEPTH = 4
MODES = {"warn": 0, "block": 1}
_GITHUB = re.compile(r"^github:([\w.-]+)/([\w.-]+)/(.+?)(?:@([\w./-]+))?$")


def _fetch_text(url: str, headers: dict[str, str] | None = None) -> str:
    with urlopen(Request(url, headers=headers or {}), timeout=20) as response:  # noqa: S310 - https only, checked
        return response.read().decode("utf-8")


def _parse(text: str, name: str) -> dict:
    if name.lower().endswith((".yml", ".yaml")):
        import yaml  # type: ignore[import-untyped]
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{name} must contain a mapping")
    return data


def read_text(ref: str, relative_to: Path | None, fetch: Callable[[str, dict], str] | None = None) -> str:
    """Raw text from a path, an https URL or github:owner/repo/path@ref (same rules as extends)."""
    fetch = fetch or _fetch_text
    match = _GITHUB.match(ref)
    if match:
        owner, repo, path, gitref = match.groups()
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}" + (f"?ref={gitref}" if gitref else "")
        token = os.getenv("PREFLIGHT_POLICY_TOKEN") or os.getenv("GITHUB_TOKEN")
        headers = {"Accept": "application/vnd.github.raw", "User-Agent": "haris-preflight",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            return fetch(url, headers)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Could not read {ref}: {exc}. Private repos need policy-token.") from exc
    if ref.startswith("https://"):
        return fetch(ref, {"User-Agent": "haris-preflight"})
    if ref.startswith("http://"):
        raise ValueError("only https URLs are allowed")
    path = Path(ref)
    if not path.is_absolute() and relative_to is not None:
        path = relative_to / path
    return path.read_text(encoding="utf-8")


def read_source(ref: str, relative_to: Path | None, fetch: Callable[[str, dict], str] | None = None) -> tuple[dict, str]:
    """Read a policy from a path, an https URL or github:owner/repo/path@ref."""
    fetch = fetch or _fetch_text
    match = _GITHUB.match(ref)
    if match:
        owner, repo, path, gitref = match.groups()
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}" + (f"?ref={gitref}" if gitref else "")
        token = os.getenv("PREFLIGHT_POLICY_TOKEN") or os.getenv("GITHUB_TOKEN")
        headers = {"Accept": "application/vnd.github.raw", "User-Agent": "haris-preflight",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            return _parse(fetch(url, headers), path), ref
        except Exception as exc:  # noqa: BLE001 - surfaced as a clear policy error
            raise ValueError(f"Could not read org policy {ref}: {exc}. Private repos need policy-token.") from exc
    if ref.startswith("https://"):
        return _parse(fetch(ref, {"User-Agent": "haris-preflight"}), ref.split("?")[0]), ref
    if ref.startswith("http://"):
        raise ValueError("extends: only https URLs are allowed")
    path = Path(ref)
    if not path.is_absolute() and relative_to is not None:
        path = relative_to / path
    return _read(path), str(ref)


def _get(d: dict, dotted: str):
    for part in dotted.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


def _set(d: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        d = d.setdefault(part, {})
    d[parts[-1]] = value


_STRICTER_NUMBERS = ("review_threshold_monthly", "review_threshold_percent", "budget_monthly")


def merge(base: dict, child: dict) -> tuple[dict, list[str]]:
    """Merge a repo policy over an org baseline. The baseline can only be tightened."""
    notes: list[str] = []
    out = copy.deepcopy(base)
    out.pop("extends", None)
    locked = set(base.get("locked") or [])
    for key, value in child.items():
        if key in ("extends", "locked"):
            continue
        if key in ("usage",):
            out.setdefault(key, {})
            for k, v in (value or {}).items():
                out[key][k] = {**(out[key].get(k) or {}), **(v or {})}
        elif key in ("review", "report", "budget", "defaults") and isinstance(value, dict):
            out[key] = {**(out.get(key) or {}), **value}
        elif key == "guardrails" and isinstance(value, dict):
            g = out.setdefault("guardrails", {})
            g["required_tags"] = sorted({*(g.get("required_tags") or []), *(value.get("required_tags") or [])})
            ids = {r.get("id") for r in g.get("rules") or []}
            g["rules"] = list(g.get("rules") or []) + [r for r in value.get("rules") or [] if r.get("id") not in ids]
        elif key == "owners":
            out["owners"] = sorted({*(out.get("owners") or []), *(value or [])})
        elif key == "environments" and isinstance(value, dict):
            envs = out.setdefault("environments", {})
            for name, entry in value.items():
                envs[name] = {**(envs.get(name) or {}), **(entry or {})}
        else:
            out[key] = value
    # Locked values: the baseline wins outright.
    for dotted in sorted(locked):
        b, c = _get(base, dotted), _get(child, dotted)
        if c is not None and c != b:
            _set(out, dotted, copy.deepcopy(b))
            notes.append(f"{dotted} is locked by the org baseline: kept {b!r}, ignored {c!r}")
    # Stricter wins: thresholds, budgets and review mode can only be tightened.
    base_defaults = base.get("defaults") or {}
    for name, entry in (out.get("environments") or {}).items():
        base_env = (base.get("environments") or {}).get(name) or {}
        for key in _STRICTER_NUMBERS:
            ceiling = base_env.get(key, base_defaults.get(key))
            value = entry.get(key)
            if ceiling is not None and value is not None and Decimal(str(value)) > Decimal(str(ceiling)):
                entry[key] = ceiling
                notes.append(f"{name}.{key} {value} is looser than the org baseline {ceiling}: kept {ceiling}")
    for key in _STRICTER_NUMBERS:
        ceiling, value = base_defaults.get(key), (child.get("defaults") or {}).get(key)
        if ceiling is not None and value is not None and Decimal(str(value)) > Decimal(str(ceiling)):
            out["defaults"][key] = ceiling
            notes.append(f"defaults.{key} {value} is looser than the org baseline {ceiling}: kept {ceiling}")
    b_mode, c_mode = (base.get("review") or {}).get("mode"), (child.get("review") or {}).get("mode")
    if b_mode and c_mode and MODES.get(str(c_mode).lower(), 0) < MODES.get(str(b_mode).lower(), 0):
        out["review"]["mode"] = b_mode
        notes.append(f"review.mode {c_mode} is looser than the org baseline {b_mode}: kept {b_mode}")
    b_budget, c_budget = base.get("budget") or {}, child.get("budget") or {}
    for key in ("amount", "review_at_percent", "over_at_percent"):
        if b_budget.get(key) is not None and c_budget.get(key) is not None and \
                Decimal(str(c_budget[key])) > Decimal(str(b_budget[key])):
            out["budget"][key] = b_budget[key]
            notes.append(f"budget.{key} {c_budget[key]} is looser than the org baseline {b_budget[key]}: kept "
                         f"{b_budget[key]}")
    return out, notes


def resolve_layers(path: Path, fetch: Callable[[str, dict], str] | None = None) -> tuple[dict, list[str], list[str]]:
    """Return the merged policy dict, the chain of sources (org first) and the merge notes."""
    child = _read(path)
    chain, notes = [str(path)], []
    ref, relative, depth = child.get("extends"), path.parent, 0
    layers = [child]
    while ref:
        depth += 1
        if depth > MAX_DEPTH:
            raise ValueError("extends: chain too deep (max 4)")
        data, source = read_source(str(ref), relative, fetch)
        layers.append(data)
        chain.insert(0, source)
        ref = data.get("extends")
        relative = None if str(source).startswith(("github:", "https://")) else (relative / str(source)).parent
    merged = layers[-1]
    for layer in reversed(layers[:-1]):
        merged, layer_notes = merge(merged, layer)
        notes += layer_notes
    return merged, chain, notes


def load_policy(path: Path | None, fetch: Callable[[str, dict], str] | None = None) -> Policy:
    if path is None or not path.exists():
        return Policy(environments=[Environment("default")])
    data, chain, notes = resolve_layers(path, fetch)
    defaults = data.get("defaults") or {}
    review = data.get("review") or {}
    envs = []
    for name, entry in (data.get("environments") or {}).items():
        entry = {**defaults, **(entry or {})}
        owners = entry.get("owners", entry.get("owner")) or []
        envs.append(Environment(
            name=str(name),
            parameters=entry.get("parameters"),
            budget_monthly=_dec(entry.get("budget_monthly")),
            review_threshold_monthly=_dec(entry.get("review_threshold_monthly")),
            review_threshold_percent=_dec(entry.get("review_threshold_percent")),
            azd_env={str(k): str(v) for k, v in (entry.get("azd_env") or {}).items()},
            owners=[owners] if isinstance(owners, str) else [str(o) for o in owners],
            stage=str(entry.get("stage") or ""),
        ))
    guard = data.get("guardrails") or {}
    rules = [Rule(id=str(r.get("id") or f"rule-{i}"), type=str(r.get("type") or "*").lower(),
                  sku=str(r.get("sku") or "*"), reason=str(r.get("reason") or ""),
                  owners=[str(o) for o in r.get("owners") or []])
             for i, r in enumerate(guard.get("rules") or []) if isinstance(r, dict)]
    budget = None
    b = data.get("budget")
    if isinstance(b, dict) and b.get("amount") is not None:
        budget = Budget(
            name=str(b.get("name") or "budget"), amount=Decimal(str(b["amount"])),
            currency=str(b.get("currency") or data.get("currency") or "USD").upper(),
            scope=str(b.get("scope") or "subscription"),
            forecast_monthly=_dec(b.get("forecast_monthly")), actual_monthly=_dec(b.get("actual_monthly")),
            as_of=str(b.get("as_of") or ""),
            review_at_percent=_dec(b.get("review_at_percent")) or Decimal(80),
            over_at_percent=_dec(b.get("over_at_percent")) or Decimal(100),
            environments=[str(e) for e in (b.get("environments") or [])],
        )
    return Policy(
        budget=budget,
        template=str(data.get("template") or "infra/main.bicep"),
        currency=str(data.get("currency") or "EUR").upper(),
        region=str(data.get("region") or "eastus2").replace(" ", "").lower(),
        environments=envs or [Environment("default")],
        usage={str(k): v for k, v in (data.get("usage") or {}).items() if isinstance(v, dict)},
        review_label=str(review.get("label") or "cost-review"),
        approval_label=str(review.get("approval_label") or "cost-approved"),
        mode=str(review.get("mode") or "warn").lower(),
        changes_style=str((data.get("report") or {}).get("changes") or "diff").lower(),
        required_tags=[str(t) for t in guard.get("required_tags") or []],
        rules=rules,
        owners=[str(o) for o in data.get("owners") or []],
        chain=chain,
        notes=notes,
        source=str(path),
        optimize_disabled=[str(r) for r in (data.get("optimize") or {}).get("disable") or []],
        price_sheet=str((data.get("prices") or {}).get("sheet") or ""),
    )
