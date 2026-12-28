"""MCP server mode: ask "what will this change cost?" from VS Code, Copilot or Haris.

Run with ``haris-preflight-mcp`` (stdio). Needs the optional ``mcp`` extra:
``pip install "haris-preflight[mcp]"``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .engine import build_report, to_dict
from .haris import GROUNDING, check_narrative, review
from .policy import load_policy
from .prices import PriceBook
from .render import render


def estimate(head_dir: str, base_dir: str = "", policy: str = "infra/cost-policy.yml",
             offline: bool = False) -> dict[str, Any]:
    """Price a local checkout, optionally against a second checkout of the target branch."""
    head = Path(head_dir).expanduser().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir else None
    if not head.is_dir():
        raise ValueError(f"head_dir is not a directory: {head}")
    policy_path = Path(policy)
    if not policy_path.is_absolute():
        candidate = (base / policy_path) if base and (base / policy_path).exists() else head / policy_path
        policy_path = candidate
    loaded = load_policy(policy_path)
    report = build_report(loaded, head, base, PriceBook(currency=loaded.currency, offline=offline))
    return {"status": "ok", "report": to_dict(report), "comment_markdown": render(report), "grounding": GROUNDING}


def create_server():
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover - depends on the optional extra
        raise SystemExit('MCP mode needs the optional extra: pip install "haris-preflight[mcp]"') from exc

    mcp = FastMCP("Haris Preflight")

    @mcp.tool()
    def estimate_iac_change(head_dir: str, base_dir: str = "", policy: str = "infra/cost-policy.yml",
                            offline: bool = False) -> dict[str, Any]:
        """Estimate the monthly Azure cost change of local IaC (Bicep, ARM or Terraform plan JSON).

        head_dir is your working copy; base_dir is an optional checkout of the target branch for a diff.
        Quote money amounts only from the returned report.
        """
        return estimate(head_dir, base_dir, policy, offline)

    @mcp.tool()
    def review_pull_request(pr_url: str) -> dict[str, Any]:
        """Read the Haris Preflight report posted on a GitHub pull request (set GITHUB_TOKEN for private repos)."""
        return review(pr_url=pr_url)

    @mcp.tool()
    def check_grounding(text: str, report_json: str) -> dict[str, Any]:
        """Check that every money amount in a narrative appears in a Preflight report."""
        return check_narrative(text, report_json)

    return mcp


def main() -> None:
    create_server().run()


if __name__ == "__main__":
    main()

