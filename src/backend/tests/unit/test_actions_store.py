from __future__ import annotations

import sys
import re
import base64
from pathlib import Path

import pytest
BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.actions.models import ActionAuditEvent, ActionProposal, ActionStatus, Approval
from services.actions.store import CosmosActionStore, InMemoryActionStore, JsonActionStore


class FakeContainer:
    def __init__(self):
        self.documents = []
        self.last_query = None

    def upsert_item(self, body):
        self.documents = [
            item
            for item in self.documents
            if not (item["id"] == body["id"] and item["ownerId"] == body["ownerId"])
        ]
        self.documents.append(dict(body))

    def create_item(self, body):
        if any(item["id"] == body["id"] for item in self.documents):
            raise ValueError("Duplicate audit id")
        self.documents.append(dict(body))

    def patch_item(
        self, item, partition_key, patch_operations, filter_predicate=None
    ):
        for document in self.documents:
            if document["id"] != item or document["ownerId"] != partition_key:
                continue
            if document.get("status") != "approved" or document.get("docType") != "proposal":
                error = RuntimeError("Precondition failed")
                error.status_code = 412
                raise error
            for operation in patch_operations:
                document[operation["path"].lstrip("/")] = operation["value"]
            return dict(document)
        error = RuntimeError("Not found")
        error.status_code = 404
        raise error

    def read_item(self, item, partition_key):
        for document in self.documents:
            if document["id"] == item and document["ownerId"] == partition_key:
                return dict(document)
        error = RuntimeError("Not found")
        error.status_code = 404
        raise error

    def query_items(self, query, parameters, **kwargs):
        self.last_query = {"query": query, "parameters": parameters, **kwargs}
        values = {item["name"]: item["value"] for item in parameters}
        result = self.documents
        if "@id" in values:
            result = [item for item in result if item["id"] == values["@id"]]
        if "@tenant" in values:
            result = [item for item in result if item.get("tenant_id") == values["@tenant"]
                      or ("IS_NULL(c.tenant_id)" in query and item.get("tenant_id") is None)]
        elif "IS_NULL(c.tenant_id)" in query:
            result = [item for item in result if item.get("tenant_id") is None]
        if "@owner" in values:
            result = [item for item in result if item["ownerId"] == values["@owner"]]
        if "@type" in values:
            result = [item for item in result if item["docType"] == values["@type"]]
        if "@status" in values:
            result = [item for item in result if item["status"] == values["@status"]]
        if "@after" in values:
            result = sorted([item for item in result if item["id"] > values["@after"]],
                            key=lambda item: item["id"])
            result = result[:int(re.search(r"TOP (\d+)", query).group(1))]
        if "@limit" in values:
            result = result[: values["@limit"]]
        return [dict(item) for item in result]


def test_in_memory_store_lists_only_tenant_proposed_items_with_limit():
    store = InMemoryActionStore()
    for owner_id, tenant_id, status in (
        ("owner-1", "tenant-1", ActionStatus.PROPOSED),
        ("owner-2", "tenant-1", ActionStatus.PROPOSED),
        ("owner-3", "tenant-2", ActionStatus.PROPOSED),
        ("owner-4", "tenant-1", ActionStatus.APPROVED),
    ):
        store.save_proposal(
            ActionProposal(
                type="vm_resize",
                target_resource_id="/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm",
                proposed={"vm_size": "Standard_B2s"},
                estimated_savings={"monthly_usd": 100, "provenance": {"source": "test"}},
                monthly_impact_usd=100,
                owner_id=owner_id,
                tenant_id=tenant_id,
                created_by=owner_id,
                status=status,
            )
        )

    items = store.list_proposals_for_approval("tenant-1", limit=1)

    assert len(items) == 1
    assert items[0]["tenant_id"] == "tenant-1"
    assert items[0]["status"] == ActionStatus.PROPOSED.value


def test_cosmos_store_scopes_reads_and_tenant_approval_lookup():
    ledger = FakeContainer()
    audit = FakeContainer()
    store = CosmosActionStore(containers=(ledger, audit))
    proposal = ActionProposal(
        type="vm_resize",
        target_resource_id=(
            "/subscriptions/sub-1/resourceGroups/rg/providers/"
            "Microsoft.Compute/virtualMachines/vm-1"
        ),
        estimated_savings={
            "monthly_usd": 100,
            "provenance": {"source": "test"},
        },
        monthly_impact_usd=100,
        owner_id="requester",
        tenant_id="tenant-1",
        created_by="alex",
    )
    store.save_proposal(proposal)

    assert store.get_proposal(proposal.id, "requester")["id"] == proposal.id
    assert store.find_proposal_for_approval(proposal.id, "tenant-1")["id"] == proposal.id
    assert store.find_proposal_for_approval(proposal.id, "tenant-2") is None
    assert ledger.last_query["enable_cross_partition_query"] is True
    assert "ownerId" not in store.find_proposal_for_approval(proposal.id, "tenant-1")

    listed = store.list_proposals_for_approval("tenant-1", limit=7)
    assert len(listed) == 1
    assert listed[0]["id"] == proposal.id
    query = ledger.last_query
    assert "TOP @limit" in query["query"]
    assert "c.tenant_id = @tenant" in query["query"]
    assert "c.docType = @type" in query["query"]
    assert "c.status = @status" in query["query"]
    assert {item["name"]: item["value"] for item in query["parameters"]} == {
        "@limit": 7,
        "@tenant": "tenant-1",
        "@type": "proposal",
        "@status": "proposed",
    }
    assert query["enable_cross_partition_query"] is True

    event = ActionAuditEvent(
        owner_id="requester",
        action_id=proposal.id,
        event_type="proposal_created",
        actor_id="requester",
        actor_name="alex",
    )
    store.append_audit(event)
    assert audit.documents[0]["docType"] == "audit"


def test_cosmos_store_claims_approved_execution_once():
    ledger = FakeContainer()
    store = CosmosActionStore(containers=(ledger, FakeContainer()))
    proposal = ActionProposal(
        type="vm_resize",
        target_resource_id=(
            "/subscriptions/sub-1/resourceGroups/rg/providers/"
            "Microsoft.Compute/virtualMachines/vm-1"
        ),
        estimated_savings={"monthly_usd": 100, "provenance": {"source": "test"}},
        monthly_impact_usd=100,
        owner_id="requester",
        tenant_id="tenant-1",
        created_by="alex",
        status="approved",
        execution_attempt_id="attempt-1",
    )
    store.save_proposal(proposal)
    proposal.transition(ActionStatus.EXECUTING)

    assert store.claim_execution(proposal) is True
    assert store.claim_execution(proposal) is False
    assert ledger.documents[0]["execution_attempt_id"] == "attempt-1"


def test_cosmos_roundtrips_execution_identity_on_proposal_ledger_and_audit():
    from datetime import timedelta
    from services.savings_ledger import verify_savings

    ledger = FakeContainer()
    audit = FakeContainer()
    store = CosmosActionStore(containers=(ledger, audit))
    proposal = ActionProposal(
        id="obo-action", owner_id="user-oid", created_by="alex@example.test",
        type="vm_resize", status="executed",
        target_resource_id="/subscriptions/sub-1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm1",
        estimated_savings={"monthly_usd": 100, "provenance": {"source": "test"}},
        monthly_impact_usd=100, execution_identity="obo",
        executed_as={"oid": "user-oid", "upn": "alex@example.test"},
    )
    proposal.executed_at = proposal.created_at
    store.save_proposal(proposal)
    saved = store.get_proposal(proposal.id, "user-oid")
    assert saved["execution_identity"] == "obo"
    assert saved["executed_as"] == {"oid": "user-oid", "upn": "alex@example.test"}
    entry = verify_savings(proposal, store, demo_mode=True,
                           now=proposal.executed_at + timedelta(days=7))
    assert entry.execution_identity == "obo"
    saved_entry = store.list_ledger("user-oid")[0]
    assert saved_entry["execution_identity"] == "obo"
    assert saved_entry["executed_as"] == saved["executed_as"]
    store.append_audit(ActionAuditEvent(
        owner_id="user-oid", action_id=proposal.id, event_type="execution_succeeded",
        actor_id="user-oid", actor_name="alex@example.test",
        details={"execution_identity": proposal.execution_identity,
                 "executed_as": proposal.executed_as.model_dump()},
    ))
    assert store.list_audit("user-oid")[0]["details"]["executed_as"] == saved["executed_as"]
    legacy = dict(saved)
    legacy.pop("execution_identity")
    legacy.pop("executed_as")
    assert ActionProposal.model_validate(legacy).execution_identity is None
    assert ActionProposal.model_validate(legacy).executed_as is None


@pytest.mark.parametrize("backend", ["memory", "json", "cosmos"])
def test_history_pages_are_bounded_tenant_scoped_and_exceed_500(backend, tmp_path):
    container = FakeContainer()
    store = (CosmosActionStore(containers=(container, FakeContainer())) if backend == "cosmos"
             else JsonActionStore(tmp_path / "actions.json") if backend == "json"
             else InMemoryActionStore())
    for index in range(503):
        store.save_ledger({"id": f"ledger-{index:04}", "owner_id": "shared-name",
                           "tenant_id": "tenant-1", "verified_at": "invalid"})
    store.save_ledger({"id": "secret-tenant", "owner_id": "shared-name", "tenant_id": "tenant-2"})
    store.save_ledger({"id": "secret-owner", "owner_id": "other", "tenant_id": "tenant-1"})
    if backend == "json":
        before = store.path.read_bytes()
        store = JsonActionStore(store.path)
    seen = []
    cursor = None
    while True:
        page = store.list_history_page("shared-name", "tenant-1", page_size=71, cursor=cursor)
        assert len(page["items"]) <= 71
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
        with pytest.raises(ValueError, match="cursor"):
            store.list_history_page("shared-name", "tenant-2", cursor=cursor)
        with pytest.raises(ValueError, match="cursor"):
            store.list_history_page("other", "tenant-1", cursor=cursor)
    assert len(seen) == len(set(seen)) == 503
    assert all(item.startswith("ledger-") for item in seen)
    if backend == "cosmos":
        assert container.last_query["partition_key"] == "shared-name"
        assert "enable_cross_partition_query" not in container.last_query
        assert "ORDER BY c.id ASC" in container.last_query["query"]
        assert "TOP 72" in container.last_query["query"]
    if backend == "json":
        assert before == store.path.read_bytes()
    for invalid in ("", "not-base64", "W10=", "e30=", "x" * 16385):
        with pytest.raises(ValueError, match="cursor"):
            store.list_history_page("shared-name", "tenant-1", cursor=invalid)


@pytest.mark.parametrize("backend", ["memory", "json", "cosmos"])
def test_legacy_measurements_require_scoped_link_and_reads_never_write(backend, tmp_path, monkeypatch):
    from services.actions.service import ActionService

    store = (CosmosActionStore(containers=(FakeContainer(), FakeContainer())) if backend == "cosmos"
             else JsonActionStore(tmp_path / "history.json") if backend == "json"
             else InMemoryActionStore())
    target = "/subscriptions/12345678-1234-1234-1234-123456789012/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm"
    for action_id, owner, tenant in (("visible", "shared", "one"), ("foreign", "shared", "two"),
                                     ("unscoped", "shared", None), ("other", "other", "one")):
        store.save_proposal(ActionProposal(
            id=action_id, type="vm_resize", target_resource_id=target,
            estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
            monthly_impact_usd=0, owner_id=owner, tenant_id=tenant, created_by=owner,
        ))
        store.save_ledger({"id": f"ledger-{action_id}", "owner_id": "shared", "action_id": action_id,
                           "target_resource_id": target, "verified_at": None,
                           "realized_monthly_savings_usd": -28})
    store.save_ledger({"id": "ledger-orphan", "owner_id": "shared", "action_id": "missing"})
    store.save_ledger({"id": "ledger-explicit", "owner_id": "shared", "tenant_id": "one",
                       "action_id": "missing", "target_resource_id": target})
    store.save_ledger({"id": "ledger-wrong-tenant", "owner_id": "shared", "tenant_id": "two",
                       "action_id": "visible", "target_resource_id": target})
    for suffix, resource_id in (("mismatch", target + "2"), ("invalid", "vm")):
        store.save_ledger({"id": f"ledger-{suffix}", "owner_id": "shared", "action_id": "visible",
                           "target_resource_id": resource_id, "details": {"secret": "legacy-hidden"}})
    invalid_proposal = ActionProposal(
        id="invalid-target", type="vm_resize", target_resource_id="vm",
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
        monthly_impact_usd=0, owner_id="shared", tenant_id="one", created_by="shared",
    )
    store.save_proposal(invalid_proposal)
    store.save_ledger({"id": "ledger-both-invalid", "owner_id": "shared", "action_id": "invalid-target",
                       "target_resource_id": "vm", "details": {"secret": "legacy-hidden"}})
    store.save_ledger({"id": "ledger-explicit-invalid", "owner_id": "shared", "tenant_id": "one",
                       "action_id": "visible", "target_resource_id": "vm"})

    def no_write(*args, **kwargs):
        pytest.fail("timeline must never write")

    for method in ("save_proposal", "save_ledger", "append_audit", "claim_execution", "create_proposal_if_absent", "dismiss_proposal"):
        monkeypatch.setattr(store, method, no_write)
    if backend == "cosmos":
        for container in (store._ledger_container, store._audit_container):
            for method in ("upsert_item", "create_item", "patch_item"):
                monkeypatch.setattr(container, method, no_write)
    if backend == "json":
        monkeypatch.setattr(store, "_persist", no_write)
        before = store.path.read_bytes()
    user = {"user_id": "shared", "username": "same-name", "tenant_id": "one"}
    service = ActionService(store=store)
    proposals = service.resource_timeline(user)
    page = service.resource_timeline(user, cursor=proposals.next_cursor)
    records = [entry for group in page.resources for entry in group.entries]
    assert {entry.record["id"] for entry in records} == {"ledger-visible", "ledger-explicit"}
    assert page.excluded_unscoped_count == 7
    assert [item.entry.record["id"] for item in page.invalid_resources] == ["ledger-explicit-invalid"]
    assert "legacy-hidden" not in page.model_dump_json()
    assert page.returned_count == 3
    assert {entry.record["id"]: entry.linked_action_state for entry in records} == {
        "ledger-visible": "available", "ledger-explicit": "unresolved",
    }
    if backend == "json":
        assert store.path.read_bytes() == before


def test_history_cursors_are_stateless_canonical_and_scope_bound():
    import json
    import subprocess
    import services.actions.store as module

    for tenant in ("tenant", None):
        token = module._history_cursor("owner", tenant, "ledger", "position")
        result = subprocess.run([
            sys.executable, "-c",
            "import json,sys; from services.actions.store import _history_position; "
            "print(json.dumps(_history_position('owner', json.loads(sys.argv[1]), sys.argv[2])))",
            json.dumps(tenant), token,
        ], cwd=BACKEND, check=True, capture_output=True, text=True)
        assert json.loads(result.stdout) == ["ledger", "position"]
        assert module._history_position("owner", tenant, token) == ("ledger", "position")
        for owner, wrong_tenant in (("other", tenant), ("owner", "other"), ("owner", None if tenant else "tenant")):
            with pytest.raises(ValueError, match="cursor"):
                module._history_position(owner, wrong_tenant, token)
        for invalid in (token + "=", token + "\n", "!", "x" * 16385):
            with pytest.raises(ValueError, match="cursor"):
                module._history_position("owner", tenant, invalid)
        nested = base64.urlsafe_b64encode(b"[" * 1100 + b"]" * 1100).decode().rstrip("=")
        with pytest.raises(ValueError, match="cursor"):
            module._history_position("owner", tenant, nested)
        for payload in ([True, module._history_scope("owner", tenant), "ledger", "id"],
                        [1, module._history_scope("owner", tenant), [], "id"],
                        [1, module._history_scope("owner", tenant), "ledger", "x" * 1025],
                        {"owner": "other"}):
            invalid = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
            with pytest.raises(ValueError, match="cursor"):
                module._history_position("owner", tenant, invalid)


@pytest.mark.parametrize("backend", ["memory", "json", "cosmos"])
@pytest.mark.parametrize("tenant", [None, "one"])
def test_forged_history_positions_only_navigate_authenticated_scope(backend, tenant, tmp_path):
    from services.actions.service import ActionService
    from services.actions.store import _history_cursor

    container = FakeContainer()
    store = (CosmosActionStore(containers=(container, FakeContainer())) if backend == "cosmos"
             else JsonActionStore(tmp_path / "scope.json") if backend == "json"
             else InMemoryActionStore())
    target = "/subscriptions/12345678-1234-1234-1234-123456789012/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm"
    for action_id, owner, record_tenant in (
        ("a-missing", "shared", None), ("b-null", "shared", None),
        ("c-tenant", "shared", "one"), ("d-foreign", "shared", "two"),
        ("e-owner", "other", tenant), ("f-empty", "shared", ""),
    ):
        store.save_proposal(ActionProposal(
            id=action_id, type="vm_resize", owner_id=owner, tenant_id=record_tenant,
            target_resource_id=target, created_by="same-name",
            estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
            monthly_impact_usd=0,
        ))
        record = {"id": "ledger-" + action_id, "owner_id": owner, "tenant_id": record_tenant,
                  "target_resource_id": target, "action_id": action_id}
        if action_id == "a-missing":
            record.pop("tenant_id")
            if backend == "cosmos":
                container.documents[-1].pop("tenant_id")
            else:
                store._proposals[(owner, action_id)].pop("tenant_id")
        store.save_ledger(record)
    service = ActionService(store=store)
    user = {"user_id": "shared", "username": "same-name", "tenant_id": tenant}
    for kind in ("proposal", "ledger"):
        prefix = "ledger-" if kind == "ledger" else ""
        expected = {prefix + record_id for record_id in (
            {"a-missing", "b-null"} if tenant is None else {"c-tenant"}
        )}
        for after_id in ("", prefix + "a-missing", prefix + "d-foreign", prefix + "e-owner", "' OR true"):
            token = _history_cursor("shared", tenant, kind, after_id)
            if backend == "json":
                service = ActionService(store=JsonActionStore(store.path))
            page = service.resource_timeline(user, cursor=token)
            seen = {entry.record["id"] for group in page.resources for entry in group.entries}
            assert seen == {record_id for record_id in expected if record_id > after_id}
            assert page.visibility_scope == ("owner_only" if tenant is None else "owner_and_tenant")
            for foreign_owner, foreign_tenant in (("other", tenant), ("shared", "two"),
                                                  ("shared", "one" if tenant is None else None)):
                with pytest.raises(ValueError, match="cursor"):
                    service.resource_timeline(user, cursor=_history_cursor(foreign_owner, foreign_tenant, kind, after_id))
    if backend == "cosmos":
        query = container.last_query
        assert query["partition_key"] == "shared"
        assert "enable_cross_partition_query" not in query
        assert "c.ownerId = @owner" in query["query"]
        if tenant is None:
            assert "(NOT IS_DEFINED(c.tenant_id) OR IS_NULL(c.tenant_id))" in query["query"]
            assert "@tenant" not in query["query"]


@pytest.mark.parametrize("backend", ["memory", "json", "cosmos"])
def test_stores_guard_withdrawal_against_claim_and_persist_quorum(backend, tmp_path):
    if backend == "memory":
        store = InMemoryActionStore()
    elif backend == "json":
        store = JsonActionStore(tmp_path / "withdrawal.json")
    else:
        store = CosmosActionStore(containers=(FakeContainer(), FakeContainer()))
    proposal = ActionProposal(
        id="withdraw", type="vm_resize",
        target_resource_id="/subscriptions/12345678-1234-1234-1234-123456789012/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm",
        proposed={"vm_size": "Standard_B2s"},
        estimated_savings={"monthly_usd": 1, "provenance": {"source": "test"}},
        monthly_impact_usd=1, owner_id="owner", created_by="owner",
        status=ActionStatus.APPROVED, approvals_required=2,
        approvals=[Approval(user_id="one", username="one"), Approval(user_id="two", username="two")],
    )
    store.save_proposal(proposal)
    code, saved = store.withdraw_approval(
        proposal, actor_id="two", actor_name="two", withdrawn_at="2026-10-22T20:00:00+00:00",
    )
    assert code == "ok"
    assert saved["status"] == "proposed"
    assert [item["user_id"] for item in saved["approvals"]] == ["one"]
    assert saved["approval_withdrawals"][0]["user_id"] == "two"
    if backend == "json":
        saved = JsonActionStore(store.path).get_proposal("withdraw", "owner")
        assert saved["status"] == "proposed"

    stale = ActionProposal.model_validate(saved)
    current = store.get_proposal("withdraw", "owner")
    current["status"] = "approved"
    current["execution_attempt_id"] = "claimed"
    if backend == "cosmos":
        store._ledger_container.upsert_item(body=store._document(current, "proposal"))
    else:
        store._proposals[("owner", "withdraw")] = current
    code, _ = store.withdraw_approval(
        stale, actor_id="one", actor_name="one", withdrawn_at="2026-10-22T20:01:00+00:00",
    )
    assert code == "approval_withdrawal_not_pre_execution"


@pytest.mark.parametrize("backend", ["memory", "json", "cosmos"])
def test_stores_complete_reservation_handoff_without_execution_semantics(backend, tmp_path):
    if backend == "memory":
        store = InMemoryActionStore()
    elif backend == "json":
        store = JsonActionStore(tmp_path / "handoff.json")
    else:
        store = CosmosActionStore(containers=(FakeContainer(), FakeContainer()))
    proposal = ActionProposal(
        id="ri", type="buy_reservation",
        target_resource_id="/subscriptions/12345678-1234-1234-1234-123456789012",
        proposed={"sku": "Standard_D4s_v5"},
        estimated_savings={"monthly_usd": 1, "provenance": {"source": "test"}},
        monthly_impact_usd=1, owner_id="owner", created_by="owner",
        status=ActionStatus.APPROVED,
    )
    store.save_proposal(proposal)
    code, saved = store.complete_reservation_handoff(
        proposal, actor_id="actor", actor_name="Actor",
        completed_at="2026-10-22T20:00:00+00:00",
    )
    assert code == "ok"
    assert saved["status"] == "handoff_completed"
    assert saved["reservation_handoff_completed_by"] == "actor"
    assert saved.get("executed_at") is None
    assert saved.get("execution_result") is None