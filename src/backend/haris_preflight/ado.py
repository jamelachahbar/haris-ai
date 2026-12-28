"""Publish a Preflight run on an Azure DevOps pull request.

The Azure Repos counterpart of ``scripts/publish.sh``, driven by the files the CLI writes to
``--out-dir``: one sticky PR thread, the ``haris-preflight/cost`` PR status, the review label,
cost owners as optional reviewers, and inline suggestion threads on changed lines. Standard
library only (urllib), REST API version 7.1.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

API_VERSION = "7.1"
MARKER = "<!-- iac-cost-check -->"
SUGGESTION_MARKER = "<!-- haris-preflight -->"
STATUS_GENRE = "haris-preflight"
STATUS_NAME = "cost"
STATES = {"success": "succeeded", "failure": "failed", "neutral": "pending"}
MAX_COMMENT = 150_000  # Azure DevOps rejects longer comments
GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# request(method, url, headers, body) -> (status, parsed JSON or None); raises AdoError on failure.
Requester = Callable[[str, str, dict, "bytes | None"], "tuple[int, object]"]


class AdoError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def urllib_request(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, object]:
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise AdoError(exc.code, detail or exc.reason) from exc
    except URLError as exc:
        raise AdoError(0, str(exc.reason)) from exc


def auth_header(token: str = "", pat: str = "") -> str:
    """Bearer for the pipeline's System.AccessToken, basic auth with an empty user for a PAT."""
    if token:
        return f"Bearer {token}"
    if pat:
        return "Basic " + base64.b64encode(f":{pat}".encode()).decode()
    raise ValueError("Set SYSTEM_ACCESSTOKEN (map $(System.AccessToken) into env) or AZURE_DEVOPS_EXT_PAT")


@dataclass
class PullRequest:
    org_url: str  # SYSTEM_COLLECTIONURI, e.g. https://dev.azure.com/contoso/
    project: str
    repo: str  # repository id (or name)
    pr_id: int
    auth: str
    request: Requester = field(default=urllib_request)

    @property
    def base(self) -> str:
        return (f"{self.org_url.rstrip('/')}/{quote(self.project, safe='')}/_apis/git/repositories/"
                f"{quote(self.repo, safe='')}/pullRequests/{self.pr_id}")

    def call(self, method: str, path: str, body: object = None, url: str = "") -> object:
        target = url or f"{self.base}{path}"
        target += ("&" if "?" in target else "?") + f"api-version={API_VERSION}"
        headers = {"Authorization": self.auth, "Accept": "application/json", "User-Agent": "haris-preflight"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        return self.request(method, target, headers, data)[1]


def _warn(message: str) -> None:
    # Shows as a warning in the pipeline run; plain text elsewhere.
    print(f"##vso[task.logissue type=warning]Haris Preflight: {message}")


def _values(payload: object) -> list:
    return list(payload.get("value", [])) if isinstance(payload, dict) else []


def _first_content(thread: dict) -> str:
    comments = thread.get("comments") or []
    return str(comments[0].get("content") or "") if comments else ""


def publish_comment(pr: PullRequest, body: str, threads: list[dict], active: bool) -> str:
    """One sticky thread: update the first comment of ours in place, matched by its marker."""
    body = body if len(body) <= MAX_COMMENT else body[:MAX_COMMENT - 40] + "\n\n_(truncated)_\n"
    status = "active" if active else "closed"
    for t in threads:
        if not t.get("isDeleted") and _first_content(t).lstrip().startswith(MARKER):
            comment_id = t["comments"][0]["id"]
            pr.call("PATCH", f"/threads/{t['id']}/comments/{comment_id}", {"content": body})
            if t.get("status") != status:
                pr.call("PATCH", f"/threads/{t['id']}", {"status": status})
            return "updated"
    pr.call("POST", "/threads", {"comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
                                 "status": status})
    return "created"


def publish_status(pr: PullRequest, check: dict, target_url: str = "") -> str:
    state = STATES.get(check.get("conclusion", ""), "pending")
    status = {"state": state, "description": check.get("output", {}).get("title", "")[:255],
              "context": {"genre": STATUS_GENRE, "name": STATUS_NAME}}
    if target_url:
        status["targetUrl"] = target_url
    pr.call("POST", "/statuses", status)
    return state


def sync_label(pr: PullRequest, label: str, needs_review: bool, labels: list[str]) -> str:
    """Tag the PR while a cost owner is needed; remove the tag when it is back within policy."""
    present = label.lower() in (n.lower() for n in labels)
    if needs_review and not present:
        pr.call("POST", "/labels", {"name": label})
        return "added"
    if not needs_review and present:
        try:
            pr.call("DELETE", f"/labels/{quote(label, safe='')}")
        except AdoError as exc:
            _warn(f"could not remove the '{label}' tag ({exc})")
            return "kept"
        return "removed"
    return "unchanged"


def _identity_url(org_url: str) -> str:
    """Identities live on vssps for Azure DevOps Services and on the collection for Server."""
    parts = urlsplit(org_url.rstrip("/"))
    host = parts.netloc.lower()
    if host == "dev.azure.com":
        return f"https://vssps.dev.azure.com{parts.path}/_apis/identities"
    if host.endswith(".visualstudio.com"):
        return f"https://{host.split('.')[0]}.vssps.visualstudio.com/_apis/identities"
    return f"{org_url.rstrip('/')}/_apis/identities"


def request_reviewers(pr: PullRequest, owners: list[str], author_id: str) -> list[str]:
    """Add cost owners as optional reviewers: a GUID, user e-mail, or ``[Project]\\Team`` name."""
    added = []
    for owner in owners:
        name = owner.lstrip("@")
        ident = name if GUID.match(name) else ""
        if not ident:
            try:
                found = _values(pr.call("GET", "", url=f"{_identity_url(pr.org_url)}?searchFilter=General"
                                                       f"&filterValue={quote(name, safe='')}&queryMembership=None"))
            except AdoError as exc:
                _warn(f"could not look up cost owner '{owner}' ({exc})")
                continue
            ident = str(found[0].get("id", "")) if found else ""
        if not ident:
            _warn(f"cost owner '{owner}' was not found; use an e-mail, [Project]\\Team or an identity id")
            continue
        if ident.lower() == author_id.lower():
            continue
        try:
            pr.call("PUT", f"/reviewers/{ident}", {"id": ident, "vote": 0, "isRequired": False})
            added.append(ident)
        except AdoError as exc:
            _warn(f"could not add cost owner '{owner}' as a reviewer ({exc})")
    return added


def _thread_location(thread: dict) -> tuple[str, int] | None:
    ctx = thread.get("threadContext") or {}
    start = ctx.get("rightFileStart") or {}
    if not ctx.get("filePath") or not start.get("line"):
        return None
    return str(ctx["filePath"]).lstrip("/"), int(start["line"])


def publish_suggestions(pr: PullRequest, review: dict | None, threads: list[dict]) -> int:
    """Inline threads with ```suggestion blocks, once per path and line."""
    if not isinstance(review, dict):
        return 0
    seen = set()
    for t in threads:
        loc = _thread_location(t)
        if loc and any(SUGGESTION_MARKER in str(c.get("content") or "") for c in t.get("comments") or []):
            seen.add(loc)
    posted = 0
    for c in review.get("comments", []):
        path, line = str(c["path"]).lstrip("/"), int(c["line"])
        if (path, line) in seen:
            continue
        seen.add((path, line))
        body = c["body"] if SUGGESTION_MARKER in c["body"] else c["body"] + f"\n{SUGGESTION_MARKER}"
        pr.call("POST", "/threads", {
            "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
            "status": "active",
            "threadContext": {"filePath": f"/{path}",
                              "rightFileStart": {"line": line, "offset": 1},
                              "rightFileEnd": {"line": line, "offset": 1}}})
        posted += 1
    return posted


def publish(out_dir: Path, pr: PullRequest, target_url: str = "", log: Callable[[str], None] = print) -> dict:
    """Publish everything in ``out_dir``. Returns what was done, for logs and tests."""
    check = json.loads((out_dir / "check.json").read_text(encoding="utf-8"))
    body = (out_dir / "comment.md").read_text(encoding="utf-8")
    review_file = out_dir / "review.json"
    review = json.loads(review_file.read_text(encoding="utf-8")) if review_file.exists() else None
    needs_review = bool(check.get("needs_review"))
    label = check.get("label") or "cost-review"
    approval = check.get("approval_label") or "cost-approved"

    labels = [str(lb.get("name", "")) for lb in _values(pr.call("GET", "/labels")) if lb.get("active", True)]
    threads = _values(pr.call("GET", "/threads"))
    result: dict = {}

    # 1. Sticky thread: active while a cost decision is pending, closed once within policy.
    result["comment"] = publish_comment(pr, body, threads, active=needs_review)
    # 2. Review tag.
    result["label"] = sync_label(pr, label, needs_review, labels)
    # 2b. Cost owners as optional reviewers.
    owners = list(check.get("owners") or [])
    if needs_review and owners:
        author = ""
        try:
            info = pr.call("GET", "")
            author = str(((info or {}).get("createdBy") or {}).get("id", "")) if isinstance(info, dict) else ""
        except AdoError as exc:
            _warn(f"could not read the pull request author ({exc})")
        result["reviewers"] = request_reviewers(pr, owners, author)
    # 3. Status: a failing (block mode) check passes once the approval tag is on the PR.
    if check.get("conclusion") == "failure" and approval.lower() in (n.lower() for n in labels):
        check["conclusion"] = "success"
        check.setdefault("output", {})["title"] = check.get("output", {}).get("title", "") + " · approved"
    result["status"] = publish_status(pr, check, target_url)
    # 4. Inline suggestions on changed lines, skipping lines we already commented on.
    result["suggestions"] = publish_suggestions(pr, review, threads)
    log(f"Haris Preflight: comment {result['comment']}, status {result['status']}, tag {result['label']}, "
        f"{result['suggestions']} new suggestion(s)")
    return result


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    return "" if value.startswith("$(") else value  # an undefined pipeline macro stays literal


def main(argv: list[str] | None = None, request: Requester = urllib_request) -> int:
    parser = argparse.ArgumentParser(prog="haris-preflight publish-ado",
                                     description="Publish a Preflight run on an Azure DevOps pull request")
    parser.add_argument("--out-dir", type=Path, default=Path("preflight-out"))
    parser.add_argument("--org-url", default=None, help="Default: SYSTEM_COLLECTIONURI")
    parser.add_argument("--project", default=None, help="Default: SYSTEM_TEAMPROJECT")
    parser.add_argument("--repository", default=None, help="Repository id or name. Default: BUILD_REPOSITORY_ID")
    parser.add_argument("--pr", type=int, default=None, help="Default: SYSTEM_PULLREQUEST_PULLREQUESTID")
    parser.add_argument("--target-url", default=None, help="Link on the PR status. Default: this pipeline run")
    args = parser.parse_args(argv)

    org = args.org_url or _env("SYSTEM_COLLECTIONURI")
    project = args.project or _env("SYSTEM_TEAMPROJECT")
    repo = args.repository or _env("BUILD_REPOSITORY_ID")
    pr_id = args.pr or int(_env("SYSTEM_PULLREQUEST_PULLREQUESTID") or 0)
    missing = [n for n, v in (("--org-url", org), ("--project", project), ("--repository", repo), ("--pr", pr_id))
               if not v]
    if missing:
        print(f"Haris Preflight publish-ado: missing {', '.join(missing)} (not a pull request build?)",
              file=sys.stderr)
        return 2
    target_url = args.target_url
    if target_url is None and _env("BUILD_BUILDID"):
        target_url = f"{org.rstrip('/')}/{quote(project, safe='')}/_build/results?buildId={_env('BUILD_BUILDID')}"
    try:
        auth = auth_header(_env("SYSTEM_ACCESSTOKEN"), _env("AZURE_DEVOPS_EXT_PAT"))
        publish(args.out_dir, PullRequest(org, project, repo, pr_id, auth, request), target_url or "")
    except (OSError, ValueError, AdoError) as exc:
        hint = ""
        if isinstance(exc, AdoError) and exc.status in (401, 403):
            hint = (" Give the build service 'Contribute to pull requests' on the repository and map "
                    "$(System.AccessToken) into SYSTEM_ACCESSTOKEN.")
        print(f"Haris Preflight publish-ado failed: {exc}.{hint}", file=sys.stderr)
        return 1
    return 0
