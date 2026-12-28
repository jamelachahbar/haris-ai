"""Preflight verification: did a merged change cost what Preflight said it would?

For every merged review in the Preflight store that is at least ``PREFLIGHT_VERIFY_AFTER_DAYS``
(default 14) days old and has no final verification yet, the job:

1. resolves the changed resources (``doc.changes[]``) to resource ids inside the repository's
   scope: Resource Graph for added and changed resources, the before window's billing records for
   removed ones (they no longer exist in Resource Graph). Child types Resource Graph does not
   index (Foundry deployments) are measured on their parent account,
2. reads actual cost from Cost Management, daily and grouped by ResourceId, filtered to those
   ids, for a before window (the 14 days before the merge day) and an after window (days 7 to 21
   after the merge day: the first week of rollout is skipped). Billing data is given 72 hours to
   settle after the after window ends; until then the doc is ``pending``,
3. billed monthly delta = (after daily average - before daily average) x 30.4167 (an added
   resource has no before cost, a removed one no after cost; a day without billing records is a
   zero-cost day), error = (billed - estimated) / |estimated| x 100,
4. writes ``verification|{owner}~{name}|{number}`` (see docs/operations/preflight-hub.md) and, for a fix
   PR (``fix_rule``) with a positive saving, a Savings Ledger entry
   (``verification_method`` ``preflight-fix-billed-delta``) for ``PREFLIGHT_LEDGER_OWNER_ID``.

A review is marked ``unresolved`` when nothing resolves or cost data is still missing
``PREFLIGHT_VERIFY_UNRESOLVED_DAYS`` (default 45) days after the merge. ``verified`` and
``unresolved`` docs are final: a later run never touches them, so running twice never duplicates.

Scheduled daily (03:00 UTC) when ``PREFLIGHT_VERIFY_ENABLED=true``; admins listed in
``PREFLIGHT_ADMINS`` can also run it from ``POST /api/preflight/verify/run``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from .azure_http import (
    ARM,
    AzureHttp,
    Scope,
    Wanted,
    describe_error,
    get_azure_http,
    resolve,
    scope_for_repo,
    wanted_from,
)
from .store import doc_id, get_preflight_store

logger = logging.getLogger(__name__)

DAYS_PER_MONTH = 30.4167
BEFORE_DAYS = 14
AFTER_SKIP_DAYS = 7
AFTER_END_DAYS = 21
SETTLE_HOURS = 72
VERIFY_METHOD = "preflight-fix-billed-delta"
COST_API = "2023-11-01"
MAX_IDS_PER_QUERY = 100
MAX_COST_PAGES = 10
MAX_REVIEWS = 1000
FINAL = {"verified", "unresolved"}
ACTIONS = {"added", "changed", "removed"}


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(low, min(high, value))


def verify_enabled() -> bool:
    return os.getenv("PREFLIGHT_VERIFY_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


def after_days() -> int:
    return _int_env("PREFLIGHT_VERIFY_AFTER_DAYS", 14, 1, 90)


def unresolved_days() -> int:
    return _int_env("PREFLIGHT_VERIFY_UNRESOLVED_DAYS", 45, 22, 365)


def ledger_owner_id() -> str:
    configured = os.getenv("PREFLIGHT_LEDGER_OWNER_ID", "").strip()
    if configured:
        return configured
    from services.owner_context import current_owner_id

    return current_owner_id()


def _parse(value: Any) -> datetime | None:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def windows(merged_at: datetime) -> dict[str, tuple[datetime, datetime]]:
    """Half-open [start, end) UTC day windows around the merge day."""
    day = merged_at.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"before": (day - timedelta(days=BEFORE_DAYS), day),
            "after": (day + timedelta(days=AFTER_SKIP_DAYS), day + timedelta(days=AFTER_END_DAYS))}


def _display(window: tuple[datetime, datetime]) -> list[str]:
    """Inclusive first and last day, as shown in the panel."""
    return [window[0].date().isoformat(), (window[1] - timedelta(days=1)).date().isoformat()]


# ── Cost Management ──────────────────────────────────────────────────────

def _query_scope(scope: Scope, resource_id: str) -> str | None:
    parts = resource_id.strip("/").split("/")
    if len(parts) < 4 or not scope.contains(resource_id):
        return None
    sub, rg = parts[1].lower(), parts[3].lower()
    return f"/subscriptions/{sub}" if sub in scope.subscriptions else f"/subscriptions/{sub}/resourceGroups/{rg}"


def _cost_rows(http: AzureHttp, query_scope: str, body: dict[str, Any], timeout: float) -> tuple[list[str], list[list]]:
    url = f"{ARM}{query_scope}/providers/Microsoft.CostManagement/query?api-version={COST_API}"
    columns: list[str] = []
    rows: list[list] = []
    for _ in range(MAX_COST_PAGES):
        data = http.request("POST", url, json=body, timeout=timeout)
        props = data.get("properties", data)
        columns = [str(c.get("name")) for c in props.get("columns") or []] or columns
        rows.extend(props.get("rows") or [])
        url = props.get("nextLink")
        if not url:
            break
    return columns, rows


def _column(columns: list[str], *names: str) -> int | None:
    lowered = [c.lower() for c in columns]
    for name in names:
        if name.lower() in lowered:
            return lowered.index(name.lower())
    return None


def _period(start: datetime, end: datetime) -> dict[str, str]:
    return {"from": start.strftime("%Y-%m-%dT00:00:00Z"),
            "to": (end - timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")}


def daily_costs(http: AzureHttp, scope: Scope, resource_ids: list[str], start: datetime, end: datetime,
                timeout: float = 30.0) -> tuple[dict[str, dict[str, float]], set[str]]:
    """Actual cost per resource id (lower case) per day, and the currencies seen.

    Each query runs at the narrowest allowed scope that holds the resource (its subscription,
    or its resource group when only that is in scope).
    """
    groups: dict[str, list[str]] = {}
    for rid in resource_ids:
        q = _query_scope(scope, rid)
        if q:
            groups.setdefault(q, []).append(rid)
    costs: dict[str, dict[str, float]] = {}
    currencies: set[str] = set()
    for query_scope, ids in groups.items():
        for i in range(0, len(ids), MAX_IDS_PER_QUERY):
            chunk = ids[i:i + MAX_IDS_PER_QUERY]
            body = {"type": "ActualCost", "timeframe": "Custom", "timePeriod": _period(start, end),
                    "dataset": {"granularity": "Daily",
                                "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
                                "grouping": [{"type": "Dimension", "name": "ResourceId"}],
                                "filter": {"dimensions": {"name": "ResourceId", "operator": "In", "values": chunk}}}}
            columns, rows = _cost_rows(http, query_scope, body, timeout)
            cost_i = _column(columns, "Cost", "PreTaxCost", "totalCost", "CostUSD")
            date_i, rid_i, cur_i = _column(columns, "UsageDate"), _column(columns, "ResourceId"), _column(columns, "Currency")
            if cost_i is None or date_i is None or rid_i is None:
                raise ValueError("Cost Management response is missing cost, date or ResourceId columns")
            wanted = {r.lower() for r in chunk}
            for row in rows:
                rid = str(row[rid_i]).lower().rstrip("/")
                if rid not in wanted:
                    continue
                raw = str(int(row[date_i])) if isinstance(row[date_i], (int, float)) else str(row[date_i])
                day = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}" if raw[:8].isdigit() else raw[:10]
                per_day = costs.setdefault(rid, {})
                per_day[day] = per_day.get(day, 0.0) + float(row[cost_i] or 0)
                if cur_i is not None and row[cur_i]:
                    currencies.add(str(row[cur_i]).upper())
    return costs, currencies


def removed_resource_ids(http: AzureHttp, scope: Scope, wanted: list[Wanted], start: datetime, end: datetime,
                         timeout: float = 30.0) -> tuple[dict[int, str], list[str]]:
    """Removed resources are gone from Resource Graph: find them in the before window's billing."""
    found: dict[int, str] = {}
    notes: list[str] = []
    if not wanted:
        return found, notes
    types = sorted({w.graph_type for w in wanted})
    scopes = [f"/subscriptions/{s}" for s in sorted(scope.subscriptions)]
    scopes += [f"/subscriptions/{s}/resourceGroups/{rg}" for s, rg in sorted(scope.resource_groups)
               if s not in scope.subscriptions]
    ids: set[str] = set()
    for query_scope in scopes:
        body = {"type": "ActualCost", "timeframe": "Custom", "timePeriod": _period(start, end),
                "dataset": {"granularity": "None",
                            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
                            "grouping": [{"type": "Dimension", "name": "ResourceId"}],
                            "filter": {"dimensions": {"name": "ResourceType", "operator": "In", "values": types}}}}
        columns, rows = _cost_rows(http, query_scope, body, timeout)
        rid_i = _column(columns, "ResourceId")
        if rid_i is None:
            continue
        ids.update(str(row[rid_i]).lower().rstrip("/") for row in rows)
    ids = {i for i in ids if scope.contains(i)}
    for index, w in enumerate(wanted):
        suffix = f"/providers/{w.graph_type}/{w.name.lower()}"
        matches = sorted(i for i in ids if i.endswith(suffix))
        if len(matches) == 1:
            found[index] = matches[0]
        elif matches:
            notes.append(f"{w.key}: {len(matches)} billed resources share this name; not guessing which")
        else:
            notes.append(f"{w.key}: removed, and no billing record found in the before window")
    return found, notes


# ── One review ───────────────────────────────────────────────────────────

CostReader = Callable[[Scope, list[str], datetime, datetime], tuple[dict[str, dict[str, float]], set[str]]]


def _average(per_day: dict[str, float], start: datetime, end: datetime) -> float:
    days = (end - start).days
    total = 0.0
    cursor = start
    while cursor < end:
        total += per_day.get(cursor.date().isoformat(), 0.0)
        cursor += timedelta(days=1)
    return total / days


def _ledger_entry(doc: dict[str, Any], verification: dict[str, Any], merged_at: datetime,
                  win: dict[str, tuple[datetime, datetime]], now: datetime) -> dict[str, Any]:
    from services.actions.models import model_dict
    from services.savings_ledger import SavingsLedgerEntry

    action_id = doc_id("preflight", verification["repo"], verification["number"])  # Cosmos-safe, like the hub ids
    entry = SavingsLedgerEntry(
        id=f"ledger-{action_id}", owner_id=ledger_owner_id(), action_id=action_id,
        target_resource_id=verification["resources"][0]["resource_id"],
        estimated_monthly_savings_usd=round(-float(verification["estimated_monthly_delta"] or 0), 2),
        realized_monthly_savings_usd=round(float(verification["realized_monthly_saving"]), 2),
        verification_method=VERIFY_METHOD, verification_window_days=BEFORE_DAYS,
        before_start=win["before"][0], before_end=win["before"][1],
        after_start=win["after"][0], after_end=win["after"][1], verified_at=now,
        details={"measurement_version": 2, "cost_basis": "ActualCost", "currency": "USD",
                 "billing_freshness_delay_hours": SETTLE_HOURS, "monthly_extrapolation_days": DAYS_PER_MONTH,
                 "source": "preflight", "repo": verification["repo"], "pull_request": verification["number"],
                 "url": doc.get("url"), "fix_rule": doc.get("fix_rule"), "merged_at": merged_at.isoformat(),
                 "rollout_days_skipped": AFTER_SKIP_DAYS,
                 "resource_ids": [r["resource_id"] for r in verification["resources"]],
                 "error_percent": verification.get("error_percent"),
                 "estimation_provenance": "haris-preflight review"},
    )
    return model_dict(entry)


class Verifier:
    def __init__(self, *, store: Any | None = None, http: AzureHttp | None = None, ledger_store: Any | None = None,
                 now: Callable[[], datetime] | None = None, cost_reader: CostReader | None = None) -> None:
        from core.persistence_policy import require_cosmos_store, select_backend
        select_backend("PREFLIGHT_BACKEND", default="file")
        self.store = require_cosmos_store(store if store is not None else get_preflight_store(), "PREFLIGHT_BACKEND")
        self._http = http
        self._ledger_store = ledger_store
        self._now = now or (lambda: datetime.now(UTC))
        self._cost_reader = cost_reader

    @property
    def http(self) -> AzureHttp:
        return self._http or get_azure_http()

    @property
    def ledger_store(self) -> Any:
        if self._ledger_store is None:
            from services.actions.store import get_action_store

            self._ledger_store = get_action_store()
        from core.persistence_policy import require_cosmos_store
        return require_cosmos_store(self._ledger_store, "ACTIONS_BACKEND")

    def costs(self, scope: Scope, ids: list[str], start: datetime, end: datetime):
        if self._cost_reader is not None:
            return self._cost_reader(scope, ids, start, end)
        return daily_costs(self.http, scope, ids, start, end)

    def run(self) -> dict[str, Any]:
        now = self._now()
        summary = {"checked": 0, "verified": 0, "pending": 0, "unresolved": 0, "skipped": 0, "ledger_entries": 0,
                   "errors": 0}
        for doc in self.store.query("review", limit=MAX_REVIEWS):
            if not doc.get("merged"):
                continue
            merged_at = _parse(doc.get("merged_at"))
            if merged_at is None or now - merged_at < timedelta(days=after_days()):
                summary["skipped"] += 1
                continue
            existing = self.store.get(doc["repo"], doc_id("verification", doc["repo"], doc["number"]))
            if existing and existing.get("status") in FINAL:
                summary["skipped"] += 1
                continue
            summary["checked"] += 1
            try:
                result = self.verify(doc, merged_at, now)
            except Exception:  # noqa: BLE001 - one bad review never stops the run
                logger.exception("Preflight verification of %s#%s failed", doc.get("repo"), doc.get("number"))
                summary["errors"] += 1
                continue
            summary[result["status"]] += 1
            summary["ledger_entries"] += 1 if result.get("ledger_entry_id") and result.get("_new_ledger") else 0
            result.pop("_new_ledger", None)
        return summary

    def verify(self, doc: dict[str, Any], merged_at: datetime, now: datetime) -> dict[str, Any]:
        repo, number = doc["repo"], int(doc["number"])
        win = windows(merged_at)
        final_if_failing = now - merged_at >= timedelta(days=unresolved_days())
        changes = [c for c in doc.get("changes") or [] if c.get("action") in ACTIONS]
        out: dict[str, Any] = {
            "id": doc_id("verification", repo, number), "docType": "verification", "repo": repo, "number": number,
            "kind": "fix" if doc.get("fix_rule") else "change", "status": "pending",
            "title": doc.get("title"), "url": doc.get("url"), "fix_rule": doc.get("fix_rule"),
            "merged_at": merged_at.isoformat(), "currency": doc.get("currency"),
            "estimated_monthly_delta": round(sum(float(c.get("delta") or 0) for c in changes), 2),
            "billed_monthly_delta": None, "error_percent": None, "realized_monthly_saving": None,
            "window": {"before": _display(win["before"]), "after": _display(win["after"])},
            "resources": [], "received_at": now.isoformat(), "notes": [],
        }

        def finish(status: str) -> dict[str, Any]:
            out["status"] = status
            self.store.upsert(out)
            return out

        def failing(note: str) -> dict[str, Any]:
            out["notes"].append(note)
            if final_if_failing:
                out["notes"].append(f"Still unresolved {unresolved_days()} days after the merge; no longer retried")
                return finish("unresolved")
            return finish("pending")

        if not changes:
            out["notes"].append("The review recorded no added, changed or removed resources")
            return finish("unresolved")
        settled = win["after"][1] + timedelta(hours=SETTLE_HOURS)
        if now < settled:
            out["notes"].append(f"Waiting for the after window and billing to settle (from {settled.date().isoformat()})")
            return finish("pending")

        scope = scope_for_repo(repo)
        if scope.empty:
            why = f": {scope.note}" if scope.note else ""
            return failing(f"No Azure scope for this repository{why} (PREFLIGHT_SUBSCRIPTIONS / PREFLIGHT_REPO_SCOPES)")

        # 1. Resolve the changed resources inside the scope.
        live_wanted, live_changes, gone_wanted, gone_changes = [], [], [], []
        for change in changes:
            w = wanted_from(change, str(change.get("name") or change.get("address") or ""))
            if isinstance(w, str):
                out["notes"].append(w)
                continue
            (gone_wanted if change["action"] == "removed" else live_wanted).append(w)
            (gone_changes if change["action"] == "removed" else live_changes).append(change)
        resolved: list[tuple[dict[str, Any], str]] = []
        try:
            resolution = resolve(self.http, scope, live_wanted, timeout=30.0)
            out["notes"].extend(resolution.notes)
            resolved += [(live_changes[i], str(row["id"]).lower()) for i, row in sorted(resolution.found.items())]
        except Exception as exc:  # noqa: BLE001
            out["notes"].append(f"Resource Graph: {describe_error(exc)}")
        if gone_wanted:
            try:
                found, notes = removed_resource_ids(self.http, scope, gone_wanted, *win["before"])
                out["notes"].extend(notes)
                resolved += [(gone_changes[i], rid) for i, rid in sorted(found.items())]
            except Exception as exc:  # noqa: BLE001
                out["notes"].append(f"Cost Management (removed resources): {describe_error(exc)}")
        resolved = [(c, rid) for c, rid in resolved if scope.contains(rid)]
        if not resolved:
            return failing("None of the changed resources resolved to a deployed resource")

        # Several changes can land on one resource id (deployments on one account): measure it once.
        by_id: dict[str, dict[str, Any]] = {}
        for change, rid in resolved:
            row = by_id.setdefault(rid, {"address": [], "resource_id": rid, "estimated": 0.0, "actions": set()})
            row["address"].append(str(change.get("address") or change.get("name")))
            row["estimated"] += float(change.get("delta") or 0)
            row["actions"].add(change["action"])
        ids = list(by_id)
        need_before = [rid for rid in ids if by_id[rid]["actions"] != {"added"}]
        need_after = [rid for rid in ids if by_id[rid]["actions"] != {"removed"}]

        # 2. Billed cost before and after.
        try:
            before, cur_b = self.costs(scope, need_before, *win["before"]) if need_before else ({}, set())
            after, cur_a = self.costs(scope, need_after, *win["after"]) if need_after else ({}, set())
        except Exception as exc:  # noqa: BLE001
            return failing(f"Cost Management: {describe_error(exc)}")
        if not any(before.get(rid) for rid in need_before) and not any(after.get(rid) for rid in need_after):
            return failing("Cost Management has no billing records for these resources in either window")
        currencies = cur_b | cur_a
        expected = str(doc.get("currency") or "USD").upper()
        if currencies and currencies != {expected}:
            return failing(f"Billed in {', '.join(sorted(currencies))} but estimated in {expected}; "
                           "no currency conversion is configured")

        # 3. Compare.
        resources, billed_total, estimated_total = [], 0.0, 0.0
        for rid, row in by_id.items():
            before_avg = 0.0 if row["actions"] == {"added"} else _average(before.get(rid, {}), *win["before"])
            after_avg = 0.0 if row["actions"] == {"removed"} else _average(after.get(rid, {}), *win["after"])
            billed = (after_avg - before_avg) * DAYS_PER_MONTH
            billed_total += billed
            estimated_total += row["estimated"]
            resources.append({"address": ", ".join(row["address"]), "resource_id": rid,
                              "action": "/".join(sorted(row["actions"])),
                              "estimated": round(row["estimated"], 2), "billed": round(billed, 2),
                              "before_daily": round(before_avg, 4), "after_daily": round(after_avg, 4)})
        unresolved_count = len(changes) - len(resolved)
        if unresolved_count:
            out["notes"].append(f"{unresolved_count} of {len(changes)} changed resources did not resolve; "
                                "the comparison covers the resolved ones only")
        out["resources"] = resources
        out["estimated_monthly_delta"] = round(estimated_total, 2)
        out["billed_monthly_delta"] = round(billed_total, 2)
        out["error_percent"] = (round((billed_total - estimated_total) / abs(estimated_total) * 100, 1)
                                if estimated_total else None)
        if out["kind"] == "fix":
            out["realized_monthly_saving"] = round(-billed_total, 2) if billed_total < 0 else 0.0

        # 4. Savings Ledger for fix PRs that saved money.
        if out["kind"] == "fix" and (out["realized_monthly_saving"] or 0) > 0:
            if expected != "USD":
                out["notes"].append("Savings Ledger entries are in USD; this saving is only in the verification")
            else:
                try:
                    entry = _ledger_entry(doc, out, merged_at, win, now)
                    existing = next((e for e in self.ledger_store.list_ledger(entry["owner_id"], limit=500)
                                     if e.get("action_id") == entry["action_id"]), None)
                    if existing is None:
                        self.ledger_store.save_ledger(entry)
                        out["_new_ledger"] = True
                    out["ledger_entry_id"] = entry["id"]
                except Exception as exc:  # noqa: BLE001 - the verification itself still stands
                    logger.exception("Savings Ledger entry for %s#%s failed", repo, number)
                    out["notes"].append(f"Savings Ledger entry could not be written: {type(exc).__name__}")
        new_ledger = out.pop("_new_ledger", False)
        finish("verified")
        out["_new_ledger"] = new_ledger
        return out


def run_preflight_verification(**kwargs: Any) -> dict[str, Any]:
    summary = Verifier(**kwargs).run()
    logger.info("Preflight verification: %s", summary)
    return summary


# ── Schedule ─────────────────────────────────────────────────────────────

RUN_HOUR_UTC = 3


def next_run(now: datetime) -> datetime:
    candidate = now.replace(hour=RUN_HOUR_UTC, minute=0, second=0, microsecond=0)
    return candidate if candidate > now else candidate + timedelta(days=1)


async def scheduled_loop() -> None:
    while True:
        now = datetime.now(UTC)
        await asyncio.sleep(max(0.0, (next_run(now) - now).total_seconds()))
        try:
            await asyncio.to_thread(run_preflight_verification)
        except Exception:
            logger.exception("Scheduled Preflight verification failed")


def is_admin(user: Any) -> bool:
    admins = {a.strip().lower() for a in os.getenv("PREFLIGHT_ADMINS", "").split(",") if a.strip()}
    if isinstance(user, dict):
        ids = {str(user.get("user_id") or "").lower(), str(user.get("username") or "").lower()}
    else:
        ids = {str(getattr(user, "user_id", "") or "").lower(), str(getattr(user, "username", "") or "").lower()}
    return bool(admins & (ids - {""}))
