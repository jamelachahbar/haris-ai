"""Markdown renderers: the PR comment, the Actions job summary and review suggestions."""

from __future__ import annotations

import base64
import json
import zlib
from collections import Counter
from decimal import Decimal

from . import __version__
from .engine import OK, OVER_BUDGET, REVIEW, EnvReport, Report, display_name, to_dict
from .model import (
    ADDED,
    ASSUMED,
    CHANGED,
    EXACT,
    FREE,
    OBSERVED,
    REMOVED,
    UNCHANGED,
    UNKNOWN,
    Change,
)
from .narrate import fmt_money, service_deltas

MARKER = "<!-- iac-cost-check -->"
DATA_PREFIX = "<!-- preflight-data:"
BASIS_LABEL = {EXACT: "exact", OBSERVED: "observed", ASSUMED: "assumed", UNKNOWN: "unknown", FREE: "free"}
SIGN = {ADDED: "+", CHANGED: "~", REMOVED: "−", UNCHANGED: " "}
MAX_ROWS = 25


def _cell(text: object) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _m(value, report: Report, signed=False) -> str:
    return fmt_money(value, report.currency, signed=signed)


def _range(env_totals, report: Report) -> str:
    if env_totals.low == env_totals.high:
        return _m(env_totals.monthly, report)
    return f"{_m(env_totals.low, report)} – {_m(env_totals.high, report)}"


def _change_text(c: Change) -> str:
    if c.action == ADDED:
        return f"new · {c.after.summary}" if c.after and c.after.summary else "new"
    if c.action == REMOVED:
        return "removed"
    b, a = (c.before.summary if c.before else ""), (c.after.summary if c.after else "")
    if b and a and b != a:
        return f"{b} → {a}"
    return a or "configuration changed"


def _amount(p, report: Report) -> str:
    if p is None:
        return "—"
    if p.monthly is None:
        if p.low is not None and p.high is not None:
            return f"{_m(p.low, report)}–{_m(p.high, report)}"
        return "not priced"
    return _m(p.monthly, report)


def _delta(c: Change, report: Report) -> str:
    d = c.delta
    if d is None:
        return "?"
    if d == 0:
        return _m(0, report)
    return f"**{_m(d, report, signed=True)}**"


def _owners(env: EnvReport) -> str:
    return f" Cost owner: {', '.join(env.owners)}." if env.owners else ""


def _verdict(env: EnvReport, report: Report) -> list[str]:
    policy = report.policy
    label = policy.review_label if policy else "cost-review"
    approve = policy.approval_label if policy else "cost-approved"
    reasons = "; ".join(env.reasons)
    budget_line = _budget_text(report)
    if env.status == OVER_BUDGET:
        detail = budget_line or (f"{env.name} would be {_m(env.head_totals.monthly, report)} against a budget of "
                                 f"{_m(env.budget, report)}")
        return ["> [!CAUTION]",
                f"> **Over budget: {reasons}.** {detail}. Labelled `{label}`; add `{approve}` once a cost owner agrees."
                + _owners(env)]
    if env.status == REVIEW:
        extra = f" {budget_line}." if budget_line else ""
        return ["> [!WARNING]",
                f"> **Needs review: {reasons}.**{extra} Labelled `{label}`; add `{approve}` once a cost owner agrees."
                + _owners(env)]
    if not env.has_baseline:
        return ["> [!NOTE]", "> No baseline on the target branch yet, so this is the full estimate, not a change."]
    if budget_line:
        return ["> [!TIP]", f"> **Within policy.** Below the review threshold. {budget_line}"
                + (f" (forecast as of {report.budget_check['as_of']})" if report.budget_check.get("as_of") else "") + "."]
    budget = f" and inside the {_m(env.budget, report)} budget" if env.budget is not None else ""
    return ["> [!TIP]", f"> **Within policy.** Below the review threshold{budget}."]


def _unpriced_text(env: EnvReport) -> str:
    n = len(env.unpriced_changes) if env.has_baseline else 0
    return f" + {n} change{'s' if n != 1 else ''} not priced" if n else ""


def _headline(env: EnvReport, report: Report) -> list[str]:
    if not env.has_baseline:
        return [f"## Estimated {_m(env.head_totals.monthly, report)} per month",
                f"{env.name} · priced resources only"]
    d = env.delta
    pct = env.percent
    pct_text = f" ({pct:+.0f}%)".replace("-", "−") if pct is not None and d != 0 else ""
    if d > 0:
        head = f"## Monthly estimate increases by {_m(d, report)}{pct_text}"
    elif d < 0:
        head = f"## Monthly estimate decreases by {_m(-d, report)}{pct_text}"
    else:
        head = "## No change to the monthly estimate"
    head += _unpriced_text(env)
    return [head, f"`{_m(env.base_totals.monthly, report)}/mo` → **`{_m(env.head_totals.monthly, report)}/mo`** "
                  f"· {env.name}" + (f" · `{env.parameters}`" if env.parameters else "")
            + (" · totals cover priced resources only" if _unpriced_text(env) else "")]


def _budget_text(report: Report) -> str | None:
    b = report.budget_check
    if not b:
        return None
    if b.get("status") == "unknown":
        return f"{b['name']}: {b.get('note', 'not compared')}"
    cur = b.get("currency") or report.currency
    text = (f"{b['name']}: {fmt_money(b['forecast'] if b.get('forecast') is not None else b['actual'], cur)} forecast "
            f"{fmt_money(b['delta'], cur, signed=True)} → {b['percent']:.0f}% of {fmt_money(b['amount'], cur)}")
    if b.get("fx"):
        text += f" ({b['fx']['note']})"
    if b.get("note"):
        text += f"; {b['note']}"
    return text


def _tiles(env: EnvReport, report: Report) -> list[str]:
    priced, billable = env.coverage
    base = _m(env.base_totals.monthly, report) if env.has_baseline else "—"
    b = report.budget_check
    if b and b.get("percent") is not None:
        budget = f"{b['percent']:.0f}% of {b['name']}"
    elif env.budget:
        budget = f"{_m(env.budget, report)} ({env.head_totals.monthly / env.budget * 100:.0f}% used)"
    else:
        budget = "—"
    return ["| Baseline (target branch) | This PR | Likely range | Coverage | Budget |",
            "| ---: | ---: | ---: | ---: | ---: |",
            f"| {base} | **{_m(env.head_totals.monthly, report)}** | {_range(env.head_totals, report)} | "
            f"{priced} of {billable} priced | {budget} |"]


def _changes_table(env: EnvReport, report: Report) -> list[str]:
    changed = [c for c in env.changes if c.action != UNCHANGED and c.current.basis != FREE]
    if not changed:
        return []
    changed.sort(key=lambda c: abs(c.delta or Decimal(0)), reverse=True)
    lines = ["#### What this PR changes", "",
             "| | Resource | Change | Before | After | Δ /mo | Basis |", "| :-: | --- | --- | ---: | ---: | ---: | --- |"]
    for c in changed[:MAX_ROWS]:
        p = c.current
        lines.append(f"| `{SIGN[c.action]}` | `{_cell(display_name(p.resource))}`<br><sub>{_cell(p.service)}</sub> | "
                     f"{_cell(_change_text(c))} | {_amount(c.before, report)} | {_amount(c.after, report)} | "
                     f"{_delta(c, report)} | {BASIS_LABEL[p.basis]} |")
    if len(changed) > MAX_ROWS:
        lines.append(f"| | … {len(changed) - MAX_ROWS} more in the job summary | | | | | |")
    return lines + [""]


def _diff_block(env: EnvReport, report: Report) -> list[str]:
    """The changes as a ```diff block: GitHub colours removed lines red and added lines green."""
    changed = [c for c in env.changes if c.action != UNCHANGED and c.current.basis != FREE]
    if not changed:
        return []
    changed.sort(key=lambda c: abs(c.delta or Decimal(0)), reverse=True)

    def amount(p) -> str:
        if p is None:
            return ""
        if p.monthly is None:
            return "not priced"
        return _m(p.monthly, report)

    name_w = min(32, max(len(display_name(c.current.resource)) for c in changed[:MAX_ROWS]))
    conf_w = min(48, max(len(s.summary or "") for c in changed[:MAX_ROWS] for s in (c.before, c.after) if s))
    def line(sign: str, p, delta: str = "") -> str:
        name = display_name(p.resource)[:name_w].ljust(name_w)
        conf = (p.summary or "")[:conf_w].ljust(conf_w)
        text = f"{sign} {name}  {conf}  {amount(p).rjust(12)}"
        return f"{text}  {delta}".rstrip()

    pct = env.percent
    pct_text = f" ({pct:+.0f}%)".replace("-", "−") if pct is not None and env.delta != 0 else ""
    head = (f"@@ {env.name} · {_m(env.base_totals.monthly, report)}/mo → {_m(env.head_totals.monthly, report)}/mo"
            f" · {_m(env.delta, report, signed=True)}{pct_text}{_unpriced_text(env)} @@") if env.has_baseline else \
        f"@@ {env.name} · {_m(env.head_totals.monthly, report)}/mo, no baseline yet @@"
    out = ["#### What this PR changes", "", "```diff", head]
    for c in changed[:MAX_ROWS]:
        delta = "" if c.delta is None else _m(c.delta, report, signed=True)
        if c.before is not None:
            out.append(line("-", c.before))
        if c.after is not None:
            out.append(line("+", c.after, delta))
        elif c.delta is not None:
            out[-1] = f"{out[-1]}  {delta}"
    if len(changed) > MAX_ROWS:
        out.append(f"  … {len(changed) - MAX_ROWS} more in the job summary")
    out += ["```", "<sub>Red lines are the target branch, green lines are this PR. Basis per line is in the full breakdown.</sub>", ""]
    return out


def _chart(env: EnvReport, report: Report) -> list[str]:
    deltas = [(svc, d) for svc, d in service_deltas(env)][:6]
    if len(deltas) < 2:
        return []
    widest = max(abs(d) for _, d in deltas) or Decimal(1)
    lines = ["#### Where the change comes from", "", "| Service | Δ /mo | |", "| --- | ---: | --- |"]
    for svc, d in deltas:
        bar = "█" * max(1, int(round(abs(d) / widest * 24)))
        lines.append(f"| {_cell(svc)} | {_m(d, report, signed=True)} | `{bar}` {'increase' if d > 0 else 'saving'} |")
    return lines + [""]


def _recommendations(env: EnvReport, report: Report) -> list[str]:
    if not env.recommendations:
        return []
    lines = ["#### Recommendations", ""]
    for r in env.recommendations[:5]:
        saving = f" · saves up to **{_m(r.monthly_saving, report)}/mo**" if r.monthly_saving else ""
        where = f" · `{r.file.split('/')[-1]}:{r.line}`" if r.file and r.line else ""
        lines.append(f"- **{_cell(r.title)}**{saving}{where}  ")
        lines.append(f"  {_cell(r.detail)} _{_cell(r.tradeoff)}_")
    lines += ["", "<sub>Recommendations are alternatives; their savings are not additive.</sub>", ""]
    return lines


def _environments(report: Report) -> list[str]:
    if len(report.environments) < 2:
        return []
    status = {OK: "within policy", REVIEW: "needs review", OVER_BUDGET: "over budget"}
    lines = [f"<details><summary><b>Environments ({len(report.environments)})</b></summary>", "",
             "| Environment | Parameters | Baseline | This PR | Δ /mo | Budget | Status |",
             "| --- | --- | ---: | ---: | ---: | ---: | --- |"]
    for e in report.environments:
        lines.append(f"| {e.name} | `{_cell(e.parameters or '—')}` | {_m(e.base_totals.monthly, report)} | "
                     f"{_m(e.head_totals.monthly, report)} | {_m(e.delta, report, signed=True)} | "
                     f"{_m(e.budget, report) if e.budget else '—'} | {status[e.status]} |")
    return lines + ["", "</details>", ""]


def _unpriced(env: EnvReport, report: Report) -> list[str]:
    items = env.unpriced
    if not items:
        return []
    services = ", ".join(sorted({p.service for p in items}))
    lines = [f"<details><summary><b>Not priced ({len(items)})</b> · {_cell(services)}</summary>", "",
             "| Resource | Why | How to price it |", "| --- | --- | --- |"]
    for p in items:
        why, _, how = p.note.partition("; ")
        lines.append(f"| `{_cell(display_name(p.resource))}` | {_cell(why)} | {_cell(how or '—')} |")
    return lines + ["", "Unpriced items are never counted as zero; they are excluded from the totals above.", "",
                    "</details>", ""]


def _breakdown(env: EnvReport, report: Report, open_: bool) -> list[str]:
    billable = [p for p in env.head if p.basis != FREE]
    billable.sort(key=lambda p: p.monthly or Decimal(0), reverse=True)
    lines = [f"<details{' open' if open_ else ''}><summary><b>Full breakdown ({len(billable)} billable resources)</b>"
             "</summary>", "", "| Resource | Configuration | Monthly | Range | Basis | Note |",
             "| --- | --- | ---: | ---: | --- | --- |"]
    for p in billable:
        low, high = p.span()
        rng = f"{_m(low, report)}–{_m(high, report)}" if low is not None and high is not None and low != high else ""
        lines.append(f"| `{_cell(display_name(p.resource))}` | {_cell(p.summary)} | {_amount(p, report)} | {rng} | "
                     f"{BASIS_LABEL[p.basis]} | {_cell(p.note)} |")
    return lines + ["", "</details>", ""]


def _qty(q: Decimal) -> str:
    q = Decimal(q)
    return f"{q:,.0f}" if q >= 100 else f"{q:,.2f}"


def _unit_price(price: Decimal | None, report: Report) -> str:
    if price is None:
        return ""
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get(report.currency, "")
    text = f"{Decimal(price):.8f}".rstrip("0").rstrip(".")
    return f"{symbol}{text}" if symbol else f"{text} {report.currency}"


def _evidence(env: EnvReport, report: Report) -> list[str]:
    """Pricing evidence: every amount rebuilt as meter × quantity × unit price."""
    billable = [p for p in env.head if p.basis != FREE]
    billable.sort(key=lambda p: p.monthly or Decimal(0), reverse=True)
    lines = [f"#### Pricing evidence · {env.name} ({len(billable)} billable resources)", "",
             "| Resource | Configuration | Meter | Quantity /mo | Unit price | Monthly | Basis |",
             "| --- | --- | --- | ---: | ---: | ---: | --- |"]
    for p in billable:
        name, conf = f"`{_cell(display_name(p.resource))}`", _cell(p.summary)
        if not p.components:
            lines.append(f"| {name} | {conf} | {_cell(p.note) or '—'} | | | {_amount(p, report)} | "
                         f"{BASIS_LABEL[p.basis]} |")
            continue
        for i, comp in enumerate(p.components):
            first = i == 0
            lines.append(f"| {name if first else ''} | {conf if first else ''} | {_cell(comp.meter or comp.label)} | "
                         f"{_qty(comp.quantity)} {comp.unit} | {_unit_price(comp.unit_price, report)} | "
                         f"{_m(comp.monthly, report)} | {BASIS_LABEL[comp.basis]} |")
        if len(p.components) > 1 or (p.monthly is not None and p.components[0].monthly != p.monthly):
            low, high = p.span()
            rng = f" (range {_m(low, report)}–{_m(high, report)})" if low is not None and high != low else ""
            lines.append(f"| | | **Total**{_cell(rng)} | | | **{_amount(p, report)}** | |")
    lines += ["", "Quantities are per month at 730 hours; unit prices are the matched retail meters per base unit.", ""]
    return lines


def _other_envs(report: Report) -> list[str]:
    """Diff blocks for environments that differ from the headline one."""
    primary = report.primary
    out = []
    for e in report.environments:
        if e is primary or (e.delta == primary.delta and e.head_totals.monthly == primary.head_totals.monthly):
            continue
        block = _diff_block(e, report)
        if block:
            out += [f"#### {e.name}"] + block[1:]
    return out


def _free(env: EnvReport) -> list[str]:
    free = env.free
    if not free:
        return []
    counts = Counter(p.summary.split(" (")[0] if p.service == "No direct charge" else p.service for p in free)
    listing = ", ".join(f"{n} × {k.lower()}" for k, n in counts.most_common())
    return [f"<details><summary><b>{len(free)} resources with no direct charge hidden</b></summary>", "",
            _cell(listing), "", "</details>", ""]


def _method(report: Report) -> list[str]:
    assumptions = sorted({a for e in report.environments for p in e.head for a in p.assumptions})
    notes = sorted({n for e in report.environments for n in e.notes})
    pricing = report.pricing or {}
    if pricing.get("source") == "negotiated":
        source = (f"- Your negotiated prices from `{pricing.get('sheet')}` for {pricing.get('matched_meters')} meters; "
                  f"other meters at pay-as-you-go retail prices in {report.currency}. 730 hours per month. "
                  "Reservations, savings plans and free grants are not applied.")
    else:
        source = (f"- Public pay-as-you-go retail prices in {report.currency}, 730 hours per month. Negotiated rates, "
                  "reservations, savings plans and free grants are not applied.")
    lines = ["<details><summary><b>Assumptions and method</b></summary>", "", source,
             "- **exact**: fixed SKU or capacity × a unique retail meter · **assumed**: usage from "
             "`infra/cost-policy.yml` · **observed**: usage measured from your own telemetry (Tier 2) · "
             "**unknown**: not priced and not counted.",
             "- Container Apps with min replicas are shown at the active rate (upper bound); the range starts at "
             "the idle rate. Scale-out above min replicas, requests and the monthly free grant are not included.",
             "- Ambiguous or missing price meters fail closed: the resource is listed as unknown, never guessed."]
    if report.policy and len(report.policy.chain) > 1:
        lines.append("- Policy layers (org first): " + " → ".join(f"`{_cell(c)}`" for c in report.policy.chain))
    for note in (report.policy.notes if report.policy else []):
        lines.append(f"- Kept from the org baseline: {_cell(note)}")
    if report.policy_from:
        lines.append(f"- Policy read from {report.policy_from}: `{report.policy.source.split('/')[-1] if report.policy else ''}`.")
    lines += [f"- Usage assumption: {_cell(a)}" for a in assumptions]
    lines += [f"- Template note: {_cell(n)}" for n in notes]
    return lines + ["", "</details>", ""]


def _encode_data(report: Report) -> str:
    data = to_dict(report, include_unchanged=False)
    raw = json.dumps(data, separators=(",", ":")).encode()
    blob = base64.b64encode(zlib.compress(raw, 9)).decode()
    if len(blob) > 40_000:
        for env in data["environments"]:
            for c in env["changes"]:
                for side in ("before", "after"):
                    if c.get(side):
                        c[side].pop("components", None)
        blob = base64.b64encode(zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 9)).decode()
    return f"{DATA_PREFIX}{blob} -->"


def decode_data(body: str) -> dict | None:
    start = body.find(DATA_PREFIX)
    if start < 0:
        return None
    end = body.find(" -->", start)
    blob = body[start + len(DATA_PREFIX):end]
    try:
        return json.loads(zlib.decompress(base64.b64decode(blob)))
    except (ValueError, zlib.error):
        return None


ADO_ALERTS = {"CAUTION": ("\U0001f6d1", "Caution"), "WARNING": ("\u26a0\ufe0f", "Warning"),
              "IMPORTANT": ("\u2757", "Important"), "NOTE": ("\u2139\ufe0f", "Note"), "TIP": ("\u2705", "Tip")}


def _plain_alerts(lines: list[str]) -> list[str]:
    """Azure DevOps has no ``> [!WARNING]`` alerts: fold each marker into a bold line with an emoji."""
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        kind = line[4:-1] if line.startswith("> [!") and line.endswith("]") else ""
        if kind in ADO_ALERTS:
            emoji, label = ADO_ALERTS[kind]
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if nxt.startswith("> "):
                text = nxt[2:]
                out.append(f"> {emoji} {text}" if text.startswith("**") else f"> {emoji} **{label}:** {text}")
                i += 2
                continue
            out.append(f"> {emoji} **{label}**")
        else:
            out.append(line)
        i += 1
    return out


def render(report: Report, *, for_summary: bool = False, flavor: str = "github") -> str:
    """Markdown for the PR comment or job summary. ``flavor="ado"`` avoids GitHub-only alert syntax."""
    env = report.primary
    lines = [] if for_summary else [MARKER]
    lines += ["### Haris Preflight · IaC cost check", ""]
    lines += _headline(env, report) + [""]
    lines += _verdict(env, report) + [""]
    lines += _tiles(env, report) + [""]
    if report.summary:
        lines += [f"**Haris summary.** {report.summary}", ""]
    style = report.policy.changes_style if report.policy else "diff"
    if style == "table":
        lines += _changes_table(env, report)
        lines += _chart(env, report)
    else:
        lines += _diff_block(env, report)
    lines += _recommendations(env, report)
    lines += _environments(report)
    lines += _unpriced(env, report)
    if for_summary:
        lines += _other_envs(report)
        lines += _evidence(env, report)
    else:
        lines += _breakdown(env, report, open_=False)
    lines += _free(env)
    lines += _method(report)
    ref = f" · `{report.head_ref[:7]}`" if report.head_ref else ""
    lines.append(f"<sub>Azure Retail Prices API · {report.currency} · public list prices, not your negotiated rates · "
                 f"Tier: {report.tier}{ref} · Haris Preflight v{__version__}</sub>")
    if not for_summary:
        lines += ["", _encode_data(report)]
    if flavor == "ado":
        lines = _plain_alerts(lines)
    return "\n".join(lines) + "\n"


def review(report: Report, repo_root: str = "") -> dict | None:
    """One batched PR review holding only one-click suggestions on lines this PR changed."""
    comments, seen = [], set()
    for env in report.environments:
        for r in env.recommendations:
            if not (r.file and r.line and r.suggestion and r.in_diff) or (r.file, r.line) in seen:
                continue
            seen.add((r.file, r.line))
            path = r.file
            if repo_root and path.startswith(repo_root):
                path = path[len(repo_root):].lstrip("/")
            saving = f" Saves up to {_m(r.monthly_saving, report)}/mo in {env.name}." if r.monthly_saving else ""
            comments.append({"path": path, "line": r.line, "side": "RIGHT",
                             "body": f"**{r.title}.**{saving}\n\n{r.detail} _{r.tradeoff}_\n\n"
                                     f"```suggestion\n{r.suggestion}\n```\n<!-- haris-preflight -->"})
    if not comments:
        return None
    env = report.primary
    head = (f"{_m(env.delta, report, signed=True)}/mo in {env.name}{_unpriced_text(env)}" if env.has_baseline
            else f"{_m(env.head_totals.monthly, report)}/mo in {env.name}")
    return {"event": "COMMENT", "comments": comments,
            "body": f"**Haris Preflight** · {head} · {len(comments)} suggested change(s) you can commit in one click. "
                    "Savings are alternatives, not additive. The full report is in the PR comment."}


def check(report: Report) -> dict:
    """The "Haris Preflight" check run: conclusion, title, summary and line annotations."""
    env = report.primary
    policy = report.policy
    blocking = policy is not None and policy.mode == "block"
    head = (f"{_m(env.delta, report, signed=True)}/mo in {env.name}{_unpriced_text(env)}" if env.has_baseline
            else f"{_m(env.head_totals.monthly, report)}/mo in {env.name}")
    if report.status == OK:
        conclusion, verdict = "success", "within policy"
    else:
        verdict = "over budget" if report.status == OVER_BUDGET else "needs review"
        conclusion = "failure" if blocking else "neutral"
    title = f"{head} · {verdict}"
    if conclusion == "failure":
        approve = policy.approval_label if policy else "cost-approved"
        title += f" · add {approve} to approve"
    summary = _headline(env, report) + [""] + _verdict(env, report) + [""] + _diff_block(env, report)
    if report.summary:
        summary += [f"**Haris summary.** {report.summary}", ""]
    merged: dict[tuple, dict] = {}
    for e in report.environments:  # identical notes across environments become one, e.g. "(prod, dev)"
        for a in e.annotations:
            key = (a["path"], a["start_line"], a["title"].rsplit(" (", 1)[0], a["message"])
            if key in merged:
                merged[key]["_envs"].append(e.name)
            else:
                merged[key] = {**a, "_envs": [e.name]}
    unique = []
    for a in merged.values():
        envs = a.pop("_envs")
        a["title"] = a["title"].rsplit(" (", 1)[0] + f" ({', '.join(envs)})"
        unique.append(a)
    owners = sorted({o for e in report.environments if e.status != OK for o in e.owners})
    return {"name": "Haris Preflight", "conclusion": conclusion, "blocking": blocking, "owners": owners,
            "needs_review": report.status != OK,
            "label": policy.review_label if policy else "cost-review",
            "approval_label": policy.approval_label if policy else "cost-approved",
            "output": {"title": title[:255], "summary": "\n".join(summary)[:60000], "annotations": unique[:50]}}
