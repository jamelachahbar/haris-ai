"""Agent tool: explain an infrastructure PR's cost impact from its Haris Preflight report."""

import json


def review_iac_change(pr_url: str | None = None, report_json: str | None = None) -> str:
    """Explain the monthly cost impact of an infrastructure pull request.

    Reads the Haris Preflight report that the IaC cost workflow posts on PRs that
    change infra/. Use for "What will PR #142 cost?", "Why does this PR need a
    cost review?" or "What can we save in this infra change?".

    Quote money amounts only from the returned report. Items with basis
    "assumed" rely on the repository's cost-policy usage assumptions, items
    with basis "unknown" are not priced and are never zero, and recommendation
    savings are alternatives that must not be added together.

    Args:
        pr_url: GitHub pull request URL, e.g. https://github.com/org/repo/pull/142.
        report_json: Alternatively, the report.json produced by `haris-preflight` (vendored as haris_preflight).

    Returns:
        JSON string with status, the report, and grounding rules.
    """
    from haris_preflight.haris import review

    try:
        return json.dumps(review(pr_url or "", report_json or ""), default=str)
    except (ValueError, OSError) as exc:
        return json.dumps({"status": "error", "error": str(exc)})
