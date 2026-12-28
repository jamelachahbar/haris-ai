"""Command line entry point: ``python -m preflight``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, catalog
from .engine import build_report, to_dict
from .model import UNKNOWN, Resource
from .policy import load_policy
from .pricers import Usage, price
from .prices import PriceBook
from .render import check, render, review
from .resolve import ResolveError


def _self_check(region: str, currency: str) -> int:
    """Price one sample of each supported type against the live API to catch meter-name drift."""
    book = PriceBook(currency=currency)
    usage = Usage({"sample": {"ingestion_gb_per_day": 1, "operations_per_month": 100000,
                              "input_tokens_per_day": 1_000_000, "output_tokens_per_day": 100_000}})
    samples = [
        Resource("sample", "microsoft.app/containerapps", "sample", "sample", region,
                 properties={"template": {"containers": [{"resources": {"cpu": "0.5", "memory": "1Gi"}}],
                                          "scale": {"minReplicas": 1, "maxReplicas": 1}}}),
        Resource("sample", "microsoft.containerregistry/registries", "sample", "sample", region, sku={"name": "Standard"}),
        Resource("sample", "microsoft.operationalinsights/workspaces", "sample", "sample", region,
                 properties={"sku": {"name": "PerGB2018"}, "retentionInDays": 90}),
        Resource("sample", "microsoft.keyvault/vaults", "sample", "sample", region, properties={"sku": {"name": "standard"}}),
        Resource("sample", "microsoft.documentdb/databaseaccounts/sqldatabases", "sample", "sample", region,
                 properties={"options": {"throughput": 400}}),
        Resource("sample", "microsoft.documentdb/databaseaccounts/sqldatabases", "sample", "sample", region,
                 properties={"options": {"autoscaleSettings": {"maxThroughput": 1000}}}),
        Resource("sample", "microsoft.cognitiveservices/accounts/deployments", "sample", "sample", region,
                 sku={"name": "GlobalStandard", "capacity": 10}, properties={"model": {"name": "gpt-4.1-mini"}}),
        Resource("sample", "microsoft.cognitiveservices/accounts/deployments", "sample", "sample", region,
                 sku={"name": "GlobalStandard", "capacity": 10}, properties={"model": {"name": "gpt-5.4"}}),
        Resource("sample", "microsoft.cognitiveservices/accounts/deployments", "sample", "sample", region,
                 sku={"name": "GlobalProvisionedManaged", "capacity": 15}, properties={"model": {"name": "gpt-4.1"}}),
        Resource("sample", "microsoft.compute/virtualmachines", "sample", "sample", region,
                 properties={"hardwareProfile": {"vmSize": "Standard_D2s_v5"},
                             "storageProfile": {"osDisk": {"managedDisk": {"storageAccountType": "Premium_LRS"}}}}),
        Resource("sample", "microsoft.compute/virtualmachinescalesets", "sample", "sample", region,
                 sku={"name": "Standard_D2s_v5", "capacity": 2}),
        Resource("sample", "microsoft.containerservice/managedclusters", "sample", "sample", region,
                 sku={"name": "Base", "tier": "Standard"},
                 properties={"agentPoolProfiles": [{"name": "system", "vmSize": "Standard_D4s_v5", "count": 3}]}),
        Resource("sample", "microsoft.web/serverfarms", "sample", "sample", region, sku={"name": "EP1", "capacity": 1}),
        Resource("sample", "microsoft.web/serverfarms", "sample", "sample", region, sku={"name": "WS1", "capacity": 1}),
    ]
    checks = [(r, usage, None) for r in samples]
    for entry, r, sample_usage, _ in catalog.sample_resources(region=region):
        checks.append((r, Usage({r.module: sample_usage}), entry.query.get("serviceName")))
    failures = 0
    for r, u, service_name in checks:
        p = price(r, book, u)
        ok = p.basis != UNKNOWN and p.monthly is not None
        failures += 0 if ok else 1
        meters = ", ".join(c.meter for c in p.components) or p.note
        print(f"{'OK  ' if ok else 'FAIL'} {r.type:55} {p.monthly and round(p.monthly, 2)!s:>10} {p.summary} | {meters}")
        if not ok:
            print(f"      reason: {p.note}")
            _print_candidates(book, service_name or p.service)
    print(f"{len(checks) - failures}/{len(checks)} samples priced against the live API")
    return 1 if failures else 0


def _print_candidates(book: PriceBook, service: str) -> None:
    """Show the live meters for a failed service so a mismatch can be fixed from the log."""
    names = {"Container Registry": "Container Registry", "Key Vault": "Key Vault", "Cosmos DB": "Azure Cosmos DB",
             "Log Analytics": "Log Analytics", "Container Apps": "Azure Container Apps",
             "Virtual Machines": "Virtual Machines", "Foundry models": "Foundry Models"}
    wanted = names.get(service, service)
    if "{" in wanted:  # templated service name: show every service the run queried
        wanted = ""
    rows = set()
    for key, items in book._cache.items():
        if wanted and f"serviceName eq '{wanted}'" not in key:
            continue
        for i in items:
            if i.get("type") != "Consumption" or float(i.get("tierMinimumUnits") or 0) != 0:
                continue
            rows.add((str(i.get("productName")), str(i.get("skuName")), str(i.get("meterName")),
                      str(i.get("unitOfMeasure")), str(i.get("isPrimaryMeterRegion")), str(i.get("retailPrice"))))
    if service == "Foundry models":
        rows = {r for r in rows if any(m in r[2].lower() for m in ("4.1 mini", "5.4", "5 4"))}
    for row in sorted(rows)[:60]:
        print("      candidate: " + " | ".join(row))


def _sheet(args, policy, root: Path) -> tuple[dict | None, str]:
    """Negotiated price sheet from --price-sheet or the policy's prices.sheet (path, URL or github: ref)."""
    from .policy import read_text
    from .prices import load_price_sheet

    ref = str(getattr(args, "price_sheet", None) or "") or policy.price_sheet
    if not ref:
        return None, ""
    name = ref.rsplit("/", 1)[-1].split("@")[0]
    return load_price_sheet(read_text(ref, root), name), name


def _book(args, policy, root: Path | None = None):
    fetch = None
    if getattr(args, "prices_fixture", None):
        from .testing import fixture_fetch
        fetch = fixture_fetch(args.prices_fixture, policy.region)
    sheet, name = _sheet(args, policy, root or Path("."))
    return PriceBook(currency=policy.currency, fetch=fetch, offline=getattr(args, "offline", False),
                     cache_file=getattr(args, "price_cache", None), sheet=sheet, sheet_name=name)


def _scan_main(argv: list[str]) -> int:
    from . import optimize

    parser = argparse.ArgumentParser(prog="haris-preflight scan",
                                     description="Find savings and policy gaps in what a branch already deploys")
    parser.add_argument("--policy", type=Path, default=Path("infra/cost-policy.yml"))
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository checkout (usually the default branch)")
    parser.add_argument("--out-dir", type=Path, default=Path("preflight-scan"))
    parser.add_argument("--ref", default="", help="Branch or commit being scanned, for the report")
    parser.add_argument("--observed", type=Path, help="Tier 2: observed usage JSON keyed like cost-policy usage")
    parser.add_argument("--prices-fixture", type=Path)
    parser.add_argument("--price-cache", type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--currency", default=None)
    parser.add_argument("--price-sheet", help="Negotiated EA/MCA price sheet (CSV or JSON): path, https URL or github: ref")
    args = parser.parse_args(argv)
    try:
        policy = load_policy(args.policy if args.policy.is_absolute() else args.root / args.policy)
        if args.currency:
            policy.currency = args.currency.upper()
        observed = json.loads(args.observed.read_text(encoding="utf-8")) if args.observed else None
        report = optimize.scan(policy, args.root, _book(args, policy, args.root), observed, ref=args.ref)
    except (OSError, ValueError, ResolveError, json.JSONDecodeError) as exc:
        print(f"Haris Preflight scan failed: {exc}", file=sys.stderr)
        return 2
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "findings.json").write_text(json.dumps(optimize.to_dict(report), indent=2), encoding="utf-8")
    (args.out_dir / "scan.md").write_text(optimize.render(report), encoding="utf-8")
    (args.out_dir / "findings.sarif").write_text(json.dumps(optimize.sarif(report), indent=2), encoding="utf-8")
    auto = sum(1 for f in report.findings if f.fix == "auto")
    print(f"{len(report.findings)} findings, {auto} with an automatic fix; "
          f"up to {round(report.potential, 2)} {report.currency}/mo")
    return 0


def _fix_main(argv: list[str]) -> int:
    from . import optimize

    parser = argparse.ArgumentParser(prog="haris-preflight fix", description="Apply the automatic fixes from a scan")
    parser.add_argument("--findings", type=Path, default=Path("preflight-scan/findings.json"))
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--rule", action="append", help="Only this rule (repeatable); default: every automatic fix")
    parser.add_argument("--env", action="append", help="Only this environment (repeatable)")
    parser.add_argument("--apply", action="store_true", help="Write the changes; without it only the patch is written")
    parser.add_argument("--out-dir", type=Path, default=Path("preflight-fix"))
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.findings.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Haris Preflight fix failed: {exc}", file=sys.stderr)
        return 2
    result = optimize.fix(optimize.from_dict(data), args.root, args.rule, args.env, write=args.apply)
    title, body = optimize.pr_body(result, data.get("currency", "USD"))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "fix.patch").write_text(optimize.patch(result), encoding="utf-8")
    (args.out_dir / "pr-title.txt").write_text(title + "\n", encoding="utf-8")
    (args.out_dir / "pr-body.md").write_text(body, encoding="utf-8")
    print(f"{'applied' if args.apply else 'prepared'} {len(result.applied)} fixes in {len(result.files)} files"
          + (f", skipped {len(result.skipped)}" if result.skipped else ""))
    return 0 if result.applied or not result.skipped else 1


def _lens_main(argv: list[str]) -> int:
    from .lens import lens

    parser = argparse.ArgumentParser(prog="haris-preflight lens",
                                     description="Monthly cost per module/resource of one Bicep file, as JSON (editors)")
    parser.add_argument("--policy", type=Path, default=Path("infra/cost-policy.yml"))
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root the policy paths are relative to")
    parser.add_argument("--file", type=Path, required=True, help="The .bicep file open in the editor")
    parser.add_argument("--env", default=None, help="Environment from the policy (default: the first)")
    parser.add_argument("--observed", type=Path, help="Tier 2: observed usage JSON keyed like cost-policy usage")
    parser.add_argument("--prices-fixture", type=Path)
    parser.add_argument("--price-cache", type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--currency", default=None)
    parser.add_argument("--price-sheet", help="Negotiated EA/MCA price sheet (CSV or JSON): path, https URL or github: ref")
    args = parser.parse_args(argv)
    try:
        policy = load_policy(args.policy if args.policy.is_absolute() else args.root / args.policy)
        if args.currency:
            policy.currency = args.currency.upper()
        observed = json.loads(args.observed.read_text(encoding="utf-8")) if args.observed else None
        result = lens(policy, args.root, args.file, _book(args, policy, args.root), args.env, observed)
    except (OSError, ValueError, ResolveError, json.JSONDecodeError) as exc:
        print(f"Haris Preflight lens failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


def _notify_main(argv: list[str]) -> int:
    import os

    from . import notify

    parser = argparse.ArgumentParser(prog="haris-preflight notify", description="Post to Teams or Slack")
    parser.add_argument("--report", type=Path, help="report.json from a review")
    parser.add_argument("--findings", type=Path, help="findings.json from a scan")
    parser.add_argument("--webhook", default=None, help="Webhook URL (default: NOTIFY_WEBHOOK)")
    parser.add_argument("--link", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--only-when-needed", action="store_true", help="Reviews: skip PRs within policy")
    args = parser.parse_args(argv)
    url = args.webhook or os.environ.get("NOTIFY_WEBHOOK", "")
    if not url:
        print("No webhook configured; nothing sent.")
        return 0
    if args.report:
        msg = notify.review_message(json.loads(args.report.read_text(encoding="utf-8")), args.title, args.link)
        if msg is None:
            print("Within policy; no notification.")
            return 0
    elif args.findings:
        msg = notify.scan_message(json.loads(args.findings.read_text(encoding="utf-8")), args.title, args.link)
    else:
        parser.error("pass --report or --findings")
    try:
        status = notify.send(url, msg)
    except Exception as exc:  # noqa: BLE001 - a failed notification must not fail the review
        print(f"::warning title=Haris Preflight::Notification failed: {type(exc).__name__}")
        return 0
    print(f"Notification sent ({status}).")
    return 0


def _org_main(argv: list[str]) -> int:
    import os

    from . import org

    parser = argparse.ArgumentParser(prog="haris-preflight org", description="Org-wide scans from a FinOps repository")
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("matrix", help="Print the GitHub Actions matrix for preflight-repos.yml")
    m.add_argument("--config", type=Path, default=Path("preflight-repos.yml"))
    r = sub.add_parser("report", help="Combine scans and fix PR status into one report")
    r.add_argument("--config", type=Path, default=Path("preflight-repos.yml"))
    r.add_argument("--findings-dir", type=Path, required=True, help="One <owner>__<repo>/findings.json per repository")
    r.add_argument("--out-dir", type=Path, default=Path("preflight-org"))
    r.add_argument("--currency", default=None)
    r.add_argument("--run-url", default="")
    r.add_argument("--no-prs", action="store_true", help="Skip reading fix PR status from GitHub")
    args = parser.parse_args(argv)
    entries = org.load_config(args.config.read_text(encoding="utf-8"))
    if args.cmd == "matrix":
        print(json.dumps(org.matrix(entries)))
        return 0
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    prs: dict[str, list[dict]] = {}
    if token and not args.no_prs:
        for e in entries:
            try:
                prs[e.repo] = org.fix_prs(e.repo, token)
            except Exception as exc:  # noqa: BLE001 - one unreadable repository must not hide the rest
                print(f"::warning title=Haris Preflight::Could not read pull requests of {e.repo}: {exc}")
    results = org.build(entries, args.findings_dir, prs)
    currency = args.currency or next((r.findings.get("currency") for r in results if r.findings), "USD")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "org.json").write_text(json.dumps(org.to_dict(results, currency), indent=2), encoding="utf-8")
    (args.out_dir / "org.md").write_text(org.render(results, currency, args.run_url), encoding="utf-8")
    print(f"{sum(1 for r in results if r.findings)} of {len(results)} repositories in the report")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "hub":
        from . import hub

        return hub.main(argv[1:])
    if argv and argv[0] == "org":
        return _org_main(argv[1:])
    if argv and argv[0] == "notify":
        return _notify_main(argv[1:])
    if argv and argv[0] == "lens":
        return _lens_main(argv[1:])
    if argv and argv[0] == "scan":
        return _scan_main(argv[1:])
    if argv and argv[0] == "fix":
        return _fix_main(argv[1:])
    if argv and argv[0] == "publish-ado":
        from .ado import main as ado_main
        return ado_main(argv[1:])
    parser = argparse.ArgumentParser(prog="haris-preflight", description="Haris Preflight: IaC cost review for PRs")
    parser.add_argument("--policy", type=Path, default=Path("infra/cost-policy.yml"),
                        help="cost-policy.yml, relative to the checkout it is read from")
    parser.add_argument("--policy-from", choices=("base", "head"), default="base",
                        help="Read the policy from the target branch (default), so a PR can't loosen its own policy")
    parser.add_argument("--version", action="version", version=f"haris-preflight {__version__}")
    parser.add_argument("--head", type=Path, default=Path("."), help="Checkout of the PR head")
    parser.add_argument("--base", type=Path, help="Checkout of the target branch, for the diff")
    parser.add_argument("--out-dir", type=Path, default=Path("preflight-out"))
    parser.add_argument("--head-ref", default="")
    parser.add_argument("--base-ref", default="")
    parser.add_argument("--observed", type=Path, help="Tier 2: observed usage JSON keyed like cost-policy usage")
    parser.add_argument("--prices-fixture", type=Path, help="Offline price fixture (tests and dry runs)")
    parser.add_argument("--price-cache", type=Path, help="Cache Retail Prices responses in this file")
    parser.add_argument("--offline", action="store_true", help="Skip price lookups (everything not free is unknown)")
    parser.add_argument("--price-sheet", help="Negotiated EA/MCA price sheet (CSV or JSON): path, https URL or github: ref")
    parser.add_argument("--budget-live", type=Path, help="Tier 2: live budget JSON from Haris, replacing the policy snapshot")
    parser.add_argument("--self-check", action="store_true", help="Check meter matching against the live API")
    parser.add_argument("--region", default="eastus2")
    parser.add_argument("--currency", default=None)
    parser.add_argument("--flavor", choices=("github", "ado"), default="github",
                        help="Markdown flavor of comment.md and summary.md (ado: no GitHub alert syntax)")
    args = parser.parse_args(argv)

    if args.self_check:
        return _self_check(args.region, args.currency or "EUR")

    policy_path, policy_note = args.policy, ""
    if not args.policy.is_absolute():
        base_policy = args.base / args.policy if args.base else None
        if args.policy_from == "base" and base_policy and base_policy.exists():
            policy_path, policy_note = base_policy, "target branch"
        else:
            policy_path = args.head / args.policy
            policy_note = "this PR (no policy on the target branch yet)" if args.policy_from == "base" else "this PR"
    try:
        policy = load_policy(policy_path)
        if args.currency:
            policy.currency = args.currency.upper()
        fetch = None
        if args.prices_fixture:
            from .testing import fixture_fetch
            fetch = fixture_fetch(args.prices_fixture, policy.region)
        sheet, sheet_name = _sheet(args, policy, args.head)
        book = PriceBook(currency=policy.currency, fetch=fetch, offline=args.offline, cache_file=args.price_cache,
                         sheet=sheet, sheet_name=sheet_name)
        observed = json.loads(args.observed.read_text(encoding="utf-8")) if args.observed else None
        if args.budget_live and args.budget_live.exists():
            from .hub import apply_budget

            apply_budget(policy, json.loads(args.budget_live.read_text(encoding="utf-8")))
        report = build_report(policy, args.head, args.base, book, observed, args.head_ref, args.base_ref)
        report.policy_from = policy_note
    except (OSError, ValueError, ResolveError, json.JSONDecodeError) as exc:
        print(f"Haris Preflight failed: {exc}", file=sys.stderr)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)
    head_root = str(args.head.resolve())
    for r in (rec for e in report.environments for rec in e.recommendations):
        if r.file:
            r.file = str(Path(r.file).resolve())
    (args.out_dir / "comment.md").write_text(render(report, flavor=args.flavor), encoding="utf-8")
    (args.out_dir / "summary.md").write_text(render(report, for_summary=True, flavor=args.flavor), encoding="utf-8")
    (args.out_dir / "report.json").write_text(json.dumps(to_dict(report), indent=2), encoding="utf-8")
    (args.out_dir / "review.json").write_text(json.dumps(review(report, head_root), indent=2), encoding="utf-8")
    result = check(report)
    (args.out_dir / "check.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"{result['conclusion']}: {result['output']['title']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
