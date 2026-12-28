"""Read a pull request's Preflight report back into Haris.

The PR comment carries the full report as compressed JSON, so Haris can answer
"what will PR #142 cost and why?" from exactly the numbers the reviewer saw,
without re-pricing or guessing.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.request import Request, urlopen

from .narrate import validate
from .render import MARKER, decode_data

_PR_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)/?(?:[?#].*)?$")
GROUNDING = (
    "Quote money amounts only from this report. Amounts with basis 'assumed' come from the repository's "
    "cost-policy usage assumptions; 'unknown' items are not priced and must not be described as zero. "
    "Recommendation savings are alternatives, not additive."
)


def _github_get(url: str, token: str | None) -> Any:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "haris-preflight"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        return json.load(response)


def parse_pr_url(pr_url: str) -> tuple[str, str, int]:
    match = _PR_URL.match(pr_url.strip())
    if not match:
        raise ValueError("pr_url must look like https://github.com/<owner>/<repo>/pull/<number>")
    owner, repo, number = match.groups()
    return owner, repo, int(number)


def fetch_pr_report(pr_url: str, get: Callable[[str, str | None], Any] | None = None) -> dict[str, Any] | None:
    owner, repo, number = parse_pr_url(pr_url)
    get = get or _github_get
    token = os.getenv("HARIS_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")
    page = 1
    while page <= 10:
        comments = get(f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/comments"
                       f"?per_page=100&page={page}", token)
        if not comments:
            return None
        for comment in comments:
            body = comment.get("body") or ""
            if body.startswith(MARKER):
                data = decode_data(body)
                if data:
                    data["comment_url"] = comment.get("html_url")
                    return data
        page += 1
    return None


def review(pr_url: str = "", report_json: str = "",
           get: Callable[[str, str | None], Any] | None = None) -> dict[str, Any]:
    """Return a grounded Preflight review for a PR URL or a report.json payload."""
    if report_json.strip():
        data = json.loads(report_json)
    elif pr_url.strip():
        data = fetch_pr_report(pr_url, get)
        if data is None:
            return {"status": "not_found",
                    "guidance": "No Haris Preflight comment on that PR. It runs on PRs that change infra/."}
    else:
        raise ValueError("Provide pr_url or report_json")
    if not str(data.get("schema", "")).startswith("preflight/"):
        raise ValueError("Not a Haris Preflight report")
    problems = validate(data.get("summary", ""), data)
    return {"status": "ok", "report": data, "grounding": GROUNDING,
            "summary_grounded": not problems, "ungrounded_amounts": problems}


def check_narrative(text: str, report_json: str) -> dict[str, Any]:
    data = json.loads(report_json)
    problems = validate(text, data)
    return {"grounded": not problems, "ungrounded_amounts": problems}
