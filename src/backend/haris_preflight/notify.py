"""Teams and Slack notifications for reviews that need a decision and for scan digests.

The webhook URL is a secret: it is read from NOTIFY_WEBHOOK (or --webhook) and never printed.
Slack gets Block Kit; anything else gets an Adaptive Card, which both Teams Workflows webhooks
and the older Office 365 connector webhooks accept.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from . import __version__
from .narrate import fmt_money


def _d(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def review_message(report: dict, title: str, link: str) -> dict | None:
    """Headline and facts for a PR review, or None when the PR is within policy."""
    status = report.get("status", "ok")
    if status == "ok":
        return None
    cur = report.get("currency", "USD")
    label = {"over_budget": "Over budget", "review": "Needs cost review"}.get(status, status.replace("_", " ").title())
    facts = []
    for env in report.get("environments") or []:
        delta = _d(env.get("delta"))
        if delta is not None and delta != 0:
            facts.append((env.get("name", ""), f"{fmt_money(delta, cur, signed=True)}/mo"))
    budget = report.get("budget") or {}
    if budget.get("percent") is not None:
        facts.append((budget.get("name", "Budget"), f"{float(budget['percent']):.0f}% of {fmt_money(_d(budget.get('amount')), budget.get('currency') or cur)}"))
    reasons = [r for env in report.get("environments") or [] for r in env.get("reasons") or []]
    return {"headline": f"{label}: {title}", "summary": "; ".join(dict.fromkeys(reasons))[:600] or report.get("summary", ""),
            "facts": facts, "link": link, "link_text": "Open the pull request", "tone": "attention"}


def scan_message(findings: dict, title: str, link: str, top: int = 5) -> dict:
    cur = findings.get("currency", "USD")
    totals = findings.get("totals") or {}
    potential = _d(totals.get("potential_monthly_saving")) or Decimal(0)
    auto = _d(totals.get("auto_fixable_monthly_saving")) or Decimal(0)
    rows = sorted((f for f in findings.get("findings") or [] if f.get("saving")),
                  key=lambda f: -float(f["saving"]))[:top]
    facts = [(f"{f.get('environment')} · {'auto' if f.get('fix') == 'auto' else f.get('fix')}",
              f"{fmt_money(_d(f['saving']), cur)}/mo · {f.get('title')}") for f in rows]
    return {"headline": f"Cost scan: {title}",
            "summary": f"{totals.get('findings', 0)} findings, up to {fmt_money(potential, cur)}/mo in savings; "
                       f"{fmt_money(auto, cur)}/mo has an automatic fix.",
            "facts": facts, "link": link, "link_text": "Open the scan", "tone": "good" if not potential else "accent"}


def slack_payload(msg: dict) -> dict:
    fields = [{"type": "mrkdwn", "text": f"*{k}*\n{v}"} for k, v in msg["facts"][:10]]
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": msg["headline"][:150]}},
              {"type": "section", "text": {"type": "mrkdwn", "text": msg["summary"] or " "}}]
    if fields:
        blocks.append({"type": "section", "fields": fields})
    if msg.get("link"):
        blocks.append({"type": "actions", "elements": [{"type": "button", "url": msg["link"],
                                                         "text": {"type": "plain_text", "text": msg["link_text"]}}]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"Haris Preflight v{__version__}"}]})
    return {"text": msg["headline"], "blocks": blocks}


def teams_payload(msg: dict) -> dict:
    card = {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4",
        "body": [{"type": "TextBlock", "text": msg["headline"], "weight": "Bolder", "size": "Medium", "wrap": True,
                  "color": {"attention": "Attention", "good": "Good"}.get(msg.get("tone"), "Accent")},
                 {"type": "TextBlock", "text": msg["summary"] or " ", "wrap": True},
                 {"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in msg["facts"][:10]]},
                 {"type": "TextBlock", "text": f"Haris Preflight v{__version__}", "isSubtle": True, "size": "Small"}],
        "actions": [{"type": "Action.OpenUrl", "title": msg["link_text"], "url": msg["link"]}] if msg.get("link") else [],
    }
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                "contentUrl": None, "content": card}]}


def payload_for(url: str, msg: dict) -> dict:
    host = (urlparse(url).hostname or "").lower()
    return slack_payload(msg) if host.endswith("slack.com") else teams_payload(msg)


def send(url: str, msg: dict, opener: Callable | None = None) -> int:
    if urlparse(url).scheme != "https":
        raise ValueError("the webhook must be an https URL")
    body = json.dumps(payload_for(url, msg)).encode()
    req = Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with (opener or urlopen)(req, timeout=20) as resp:
        return getattr(resp, "status", 200)
