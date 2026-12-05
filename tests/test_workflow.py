"""Workflow state machine end to end: events, dedupe, approval binding, supersession, review, failure and retry."""

import json

import pytest

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import EVENT_TYPES, WORKFLOW_STATES, Treasury, Workflow
from cashpilot.engine import ValidationError
from cashpilot.workflow import WorkflowEngine
from workflow_support import (EmptyAgent, FakeLLMAgent, NoContextAgent, RecordingAgent, TamperingAgent, audit_types, contract,
                              make_service, paid_invoice_ids, transitions_in_audit)

BASELINE_PAYMENTS = ["CLOUD-001", "LOG-001", "SOFT-001"]
VIEW_KEYS = {"workflow_id", "event_id", "event_type", "state", "run_id", "plan_id", "agent_mode", "llm_requested",
             "fallback_reason", "history", "needs_review", "reasons", "approval", "plan_summary", "error",
             "superseded_by", "created_ts", "updated_ts"}


@pytest.fixture
def svc(tmp_path):
    return make_service(tmp_path)


@pytest.fixture
def wf(svc):
    return WorkflowEngine(svc, RecordingAgent())


def go(engine, event_type, payload, **kwargs):
    """Submit one event and process it; returns the processed event view (with its workflow)."""
    receipt = engine.submit_event(event_type, payload, **kwargs)
    for done in engine.process_pending():
        if done["event_id"] == receipt["event_id"]:
            return done
    return engine.get_event(receipt["event_id"])


def cash(svc):
    return svc.get_cash_position()["cash_cents"]


def one_invoice_world(tmp_path, **extra):
    return make_service(tmp_path, documents={"a_contract.md": contract("X-001", "2026-12-10", loss=5_000)},
                        verified={"a_contract.md"}, invoices=[("X-001", "Vendor X", 100_000)], **extra)


def svc_runs(service):
    return {e["run_id"] for e in service.audit_events() if e["event_type"] == "run_started"}


def assert_history_matches_audit(service, view):
    """Every transition is in the history AND in the audit store, and the history references the audit record."""
    audit = {e["event_id"]: e for e in transitions_in_audit(service, view["workflow_id"])}
    history = view["history"]
    assert len(audit) == len(history)
    previous = None
    for entry in history:
        record = audit[entry["audit_event_id"]]
        assert (record["inputs"]["from"], record["inputs"]["to"]) == (entry["from"], entry["to"])
        assert record["inputs"]["reason"] == entry["reason"]
        assert record["run_id"] is None or record["run_id"] in svc_runs(service)  # a retry opens a new run
        assert entry["to"] in WORKFLOW_STATES and entry["ts"]
        if previous is not None:
            assert entry["from"] == previous
        previous = entry["to"]
    assert history[-1]["to"] == view["state"]


# ----- protocols and shapes -------------------------------------------------------------------------------------

def test_protocols_and_view_shape(svc, wf):
    assert isinstance(wf, Workflow)
    assert isinstance(svc, Treasury)
    view = go(wf, "customer_payment_received", {"amount_cents": 50_000, "reference": "R-1"})["workflow"]
    assert set(view) == VIEW_KEYS
    json.dumps(view)
    json.dumps(wf.list_events())
    assert wf.get_workflow(view["workflow_id"]) == view
    with pytest.raises(ValidationError):
        wf.get_workflow("nope")


def test_non_treasury_service_is_refused():
    with pytest.raises(TypeError):
        WorkflowEngine(object(), ReplayAgent())


def test_happy_path_walks_every_state_and_pays_nothing(svc, wf):
    before = cash(svc)
    view = go(wf, "customer_payment_received", {"amount_cents": 50_000, "reference": "R-1"})["workflow"]
    assert [h["to"] for h in view["history"]] == ["investigating", "validating_evidence", "optimizing",
                                                  "validating_policy", "awaiting_authorization"]
    assert view["state"] == "awaiting_authorization"
    assert view["plan_summary"]["payments"] == BASELINE_PAYMENTS
    assert view["plan_summary"]["total_cents"] == 1_335_000
    assert view["approval"] is None and view["error"] is None and view["superseded_by"] is None
    assert view["run_id"] and view["plan_id"]
    assert paid_invoice_ids(svc) == [] and cash(svc) == before + 50_000  # the event moved cash in; nothing was paid
    assert_history_matches_audit(svc, view)
    context = wf._agent.contexts[-1]
    assert context["event"]["type"] == context["event"]["event_type"] == "customer_payment_received"
    assert context["reuse"] is True
    types = audit_types(svc)
    assert types.index("workflow_event_received") < types.index("run_started") < types.index("plan_created")
    run_start = next(e for e in svc.audit_events() if e["event_type"] == "run_started")
    received = next(e for e in svc.audit_events() if e["event_type"] == "workflow_event_received")
    assert run_start["parent_event_id"] == received["event_id"]  # the passport can trace the run to its business event
    assert run_start["inputs"]["trigger"] == "event:customer_payment_received"


# ----- every event type end to end ------------------------------------------------------------------------------

def test_invoice_received_with_document(svc, wf):
    go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "warm-up"})  # a full investigation first
    payload = {"invoice_id": "NEW-001", "vendor": "New Vendor", "face_cents": 120_000,
               "document": {"document_id": "new_contract.md", "trust": "verified",
                            "text": contract("NEW-001", "2026-12-08", fee=100, loss=9_000)}}
    done = go(wf, "invoice_received", payload)
    view = done["workflow"]
    assert done["status"] == "processed" and view["state"] == "awaiting_authorization"
    assert "NEW-001" in [i["id"] for i in svc.list_outstanding_invoices()]
    mentioned = set(view["plan_summary"]["payments"]) | set(view["plan_summary"]["deferred"])
    assert "NEW-001" in mentioned
    assert wf._agent.contexts[-1]["focus_invoice_ids"] == ["NEW-001"]
    sent = wf._agent.contexts[-1]["event"]["payload"]["document"]["text"]
    assert set(sent) == {"sha256", "length"}  # documents are data: the agent reads them through tools, not the event


def test_invoice_received_without_document_is_flagged_but_does_not_block_the_rest(tmp_path):
    service = one_invoice_world(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    done = go(engine, "invoice_received", {"invoice_id": "X-002", "vendor": "No Docs Ltd", "face_cents": 5_000, "document": None})
    assert done["workflow"]["state"] == "awaiting_authorization"  # X-001 is still payable; X-002 is flagged
    flagged = {n["invoice_id"]: n["code"] for n in done["workflow"]["needs_review"]}
    assert flagged == {"X-002": "missing_evidence"}
    assert "X-002" not in done["workflow"]["plan_summary"]["payments"]


def test_focused_investigation_carries_over_requirements_and_widens_when_it_cannot(svc, wf):
    new = {"invoice_id": "NEW-001", "vendor": "V", "face_cents": 50_000,
           "document": {"document_id": "new_contract.md", "trust": "verified", "text": contract("NEW-001", "2026-12-08", loss=9_000)}}
    first = go(wf, "invoice_received", new)["workflow"]  # nothing to carry over yet: the whole book is investigated
    assert wf._agent.contexts[-1]["focus_invoice_ids"] is None and first["state"] == "awaiting_authorization"
    second = go(wf, "invoice_received", {**new, "invoice_id": "NEW-002", "document": {
        **new["document"], "document_id": "new2_contract.md", "text": contract("NEW-002", "2026-12-09")}})["workflow"]
    assert wf._agent.contexts[-1]["focus_invoice_ids"] == ["NEW-002"]  # now only the new invoice is investigated
    assert second["state"] == "awaiting_authorization"
    covered = set(second["plan_summary"]["payments"]) | set(second["plan_summary"]["deferred"])
    assert covered == {i["id"] for i in svc.list_outstanding_invoices()}  # carried requirements cover the rest
    assert set(first["plan_summary"]["payments"]) <= set(second["plan_summary"]["payments"])


def test_customer_payment_obligation_and_policy_events(svc, wf):
    start = cash(svc)
    done = go(wf, "customer_payment_received", {"amount_cents": 100_000, "reference": "R-7"})
    assert done["workflow"]["state"] == "awaiting_authorization" and cash(svc) == start + 100_000
    done = go(wf, "obligation_detected", {"amount_cents": 400_000, "label": "payroll"})
    assert done["workflow"]["state"] == "awaiting_authorization"
    assert svc.get_cash_position()["upcoming_obligation_cents"] == 400_000
    done = go(wf, "policy_changed", {"min_reserve_cents": 1_100_000})
    assert done["workflow"]["state"] == "awaiting_authorization"
    assert svc.get_cash_position()["reserve_cents"] == 1_100_000
    states = [w["state"] for w in wf.list_workflows()]
    assert states == ["superseded", "superseded", "awaiting_authorization"]  # only the latest is live
    for view in wf.list_workflows():
        assert_history_matches_audit(svc, view)


def test_contract_updated_event(svc, wf):
    go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "warm-up"})
    text = (svc.read_document("cloud_contract.md")["text"]).replace("2026-12-06", "2026-12-07")
    done = go(wf, "contract_updated", {"document_id": "cloud_contract.md", "text": text})
    assert done["workflow"]["state"] == "awaiting_authorization"
    assert "2026-12-07" in svc.read_document("cloud_contract.md")["text"]
    assert wf._agent.contexts[-1]["focus_invoice_ids"] == ["CLOUD-001"]


def test_evidence_conflict_event_blocks_only_the_conflicted_invoice(svc, wf):
    done = go(wf, "evidence_conflict_detected", {"document_id": "cloud_addendum.md", "trust": "verified",
                                                 "text": contract("CLOUD-001", "2026-12-30", fee=100)})
    view = done["workflow"]
    assert view["state"] == "awaiting_authorization"
    assert {n["invoice_id"]: n["code"] for n in view["needs_review"]} == {"CLOUD-001": "conflicting_trusted_documents"}
    assert "CLOUD-001" not in view["plan_summary"]["payments"] and "CLOUD-001" in view["plan_summary"]["deferred"]
    assert view["plan_summary"]["payments"]  # the other invoices are still planned
    wf.approve(view["workflow_id"], "alice")
    wf.execute(view["workflow_id"])
    assert "CLOUD-001" not in paid_invoice_ids(svc)  # a conflicted invoice is never paid or guessed


def test_unverified_conflicting_document_only_warns(svc, wf):
    done = go(wf, "evidence_conflict_detected", {"document_id": "cloud_note.md",
                                                 "text": contract("CLOUD-001", "2026-12-30", fee=999_00)})
    assert done["workflow"]["state"] == "awaiting_authorization"
    assert done["workflow"]["needs_review"] == []
    assert "CLOUD-001" in done["workflow"]["plan_summary"]["payments"]


def test_payment_execution_failed_marks_workflow_failed_and_starts_a_fresh_one(svc, wf):
    first = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(first["workflow_id"], "alice")
    wf.execute(first["workflow_id"])
    ledger = svc.get_ledger()
    done = go(wf, "payment_execution_failed", {"workflow_id": first["workflow_id"], "reason": "bank rejected CLOUD-001"})
    old, new = wf.get_workflow(first["workflow_id"]), done["workflow"]
    assert old["state"] == "failed" and old["error"]["code"] == "payment_execution_failed"
    assert "bank rejected" in old["error"]["message"]
    assert new["workflow_id"] != old["workflow_id"] and new["state"] == "awaiting_authorization"
    assert svc.get_ledger() == ledger  # reporting a failure never moves money
    assert_history_matches_audit(svc, old)
    with pytest.raises(ValidationError, match="replaced"):
        wf.retry(old["workflow_id"])
    again = go(wf, "payment_execution_failed", {"workflow_id": first["workflow_id"], "reason": "again"})
    assert again["status"] == "rejected" and again["reason"].startswith("workflow_not_failable")
    unknown = go(wf, "payment_execution_failed", {"workflow_id": "nope", "reason": "x"})
    assert unknown["status"] == "rejected" and unknown["reason"] == "unknown_workflow"


# ----- dedupe, duplicate invoices, invalid payloads -------------------------------------------------------------

def test_duplicate_event_is_deduped_with_an_audit_record(svc, wf):
    payload = {"amount_cents": 100_000, "reference": "R-1"}
    start = cash(svc)
    first = wf.submit_event("customer_payment_received", payload)
    again = wf.submit_event("customer_payment_received", dict(payload))
    assert again["duplicate"] is True and again["event_id"] == first["event_id"] and first["duplicate"] is False
    wf.process_pending()
    after = wf.submit_event("customer_payment_received", payload)
    assert after["duplicate"] is True and after["status"] == "processed" and after["workflow_id"]
    assert len(wf.list_events()) == 1 and len(wf.list_workflows()) == 1
    assert cash(svc) == start + 100_000  # applied once
    assert audit_types(svc).count("workflow_event_duplicate") == 2
    assert wf.list_events()[0]["duplicate_count"] == 2


def test_explicit_idempotency_key_dedupes_different_payloads(svc, wf):
    a = wf.submit_event("customer_payment_received", {"amount_cents": 1_000, "reference": "a"}, idempotency_key="k-1")
    b = wf.submit_event("customer_payment_received", {"amount_cents": 9_000, "reference": "b"}, idempotency_key="k-1")
    c = wf.submit_event("customer_payment_received", {"amount_cents": 9_000, "reference": "b"}, idempotency_key="k-2")
    assert b["duplicate"] is True and b["event_id"] == a["event_id"] and c["duplicate"] is False
    start = cash(svc)
    wf.process_pending()
    assert cash(svc) == start + 10_000
    with pytest.raises(ValidationError):
        wf.submit_event("customer_payment_received", {"amount_cents": 1, "reference": ""}, idempotency_key="")


def test_duplicate_invoice_id_is_rejected_without_a_second_invoice(svc, wf):
    payload = {"invoice_id": "NEW-001", "vendor": "V", "face_cents": 10_000, "document": None}
    assert go(wf, "invoice_received", payload)["status"] == "processed"
    live = wf.list_workflows()[-1]
    again = go(wf, "invoice_received", {**payload, "vendor": "Someone else"})  # different payload => different key
    assert again["status"] == "rejected" and again["reason"] == "duplicate_invoice" and again["workflow"] is None
    seeded = go(wf, "invoice_received", {**payload, "invoice_id": "CLOUD-001"})
    assert seeded["reason"] == "duplicate_invoice"
    assert [i["id"] for i in svc.list_outstanding_invoices()].count("NEW-001") == 1
    assert wf.get_workflow(live["workflow_id"])["state"] == "awaiting_authorization"  # a rejected event supersedes nothing
    assert len(wf.list_workflows()) == 1
    rejected = [e for e in svc.audit_events() if e["event_type"] == "workflow_event_rejected"]
    assert [e["error_code"] for e in rejected] == ["duplicate_invoice", "duplicate_invoice"]


def test_invoice_that_was_already_paid_is_still_a_duplicate(svc, wf):
    first = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(first["workflow_id"], "alice")
    wf.execute(first["workflow_id"])
    done = go(wf, "invoice_received", {"invoice_id": "CLOUD-001", "vendor": "V", "face_cents": 5_000, "document": None})
    assert done["reason"] == "duplicate_invoice"


@pytest.mark.parametrize("event_type,payload", [
    ("not_an_event", {"x": 1}),
    (None, {}),
    ("customer_payment_received", None),
    ("customer_payment_received", "100"),
    ("customer_payment_received", {"amount_cents": -5, "reference": "r"}),
    ("customer_payment_received", {"amount_cents": True, "reference": "r"}),
    ("customer_payment_received", {"amount_cents": 10.5, "reference": "r"}),
    ("customer_payment_received", {"reference": "r"}),
    ("obligation_detected", {"amount_cents": 0, "label": "x"}),
    ("invoice_received", {"invoice_id": "../etc", "vendor": "v", "face_cents": 5, "document": None}),
    ("invoice_received", {"invoice_id": "A-1", "vendor": "", "face_cents": 5}),
    ("invoice_received", {"invoice_id": "A-1", "vendor": "v", "face_cents": 5, "document": {"document_id": "../x.md", "text": "t"}}),
    ("invoice_received", {"invoice_id": "A-1", "vendor": "v", "face_cents": 5, "document": {"document_id": "x.md", "text": "t", "trust": "root"}}),
    ("contract_updated", {"document_id": "cloud_contract.txt", "text": "x"}),
    ("evidence_conflict_detected", {"document_id": "a.md", "text": "   "}),
    ("policy_changed", {}),
    ("policy_changed", {"min_reserve_cents": -1}),
    ("payment_execution_failed", {"reason": "no workflow id"}),
    ("customer_payment_received", {1: "mixed", "keys": 2}),
])
def test_invalid_events_are_stored_as_rejected_never_raised(svc, wf, event_type, payload):
    start = cash(svc)
    receipt = wf.submit_event(event_type, payload)
    assert receipt["status"] == "rejected" and receipt["reason"].startswith("invalid_payload") and receipt["duplicate"] is False
    assert wf.process_pending() == []
    event = wf.get_event(receipt["event_id"])
    assert event["status"] == "rejected" and event["audit_event_id"]
    assert wf.list_workflows() == [] and cash(svc) == start
    record = next(e for e in svc.audit_events() if e["event_id"] == event["audit_event_id"])
    assert record["event_type"] == "workflow_event_rejected" and record["error_code"] == "invalid_payload"
    assert wf.submit_event(event_type, payload)["duplicate"] is True  # even a rejected event is deduped


def test_non_serializable_payload_does_not_crash(svc, wf):
    receipt = wf.submit_event("customer_payment_received", {"amount_cents": 5, "reference": object()})
    assert receipt["status"] == "rejected"  # an object is not a string; nothing raised
    json.dumps(wf.get_event(receipt["event_id"]))


def test_state_dependent_rejections_do_not_touch_state(svc, wf):
    go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})
    live = wf.list_workflows()[-1]["workflow_id"]
    start = svc.get_cash_position()
    too_big = go(wf, "obligation_detected", {"amount_cents": 99_999_999, "label": "impossible"})
    assert too_big["status"] == "rejected" and too_big["reason"].startswith("engine_rejected")
    assert go(wf, "contract_updated", {"document_id": "ghost.md", "text": "x"})["reason"] == "unknown_document"
    assert go(wf, "policy_changed", {"min_reserve_cents": 99_999_999})["status"] == "rejected"
    dup = go(wf, "evidence_conflict_detected", {"document_id": "cloud_contract.md", "text": "dup"})
    assert dup["reason"] == "duplicate_document"
    assert svc.get_cash_position() == start
    assert wf.get_workflow(live)["state"] == "awaiting_authorization" and len(wf.list_workflows()) == 1


# ----- approval, execution, supersession ------------------------------------------------------------------------

def test_execution_is_impossible_without_approval(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    start = cash(svc)
    with pytest.raises(ValidationError, match="approval_required"):
        wf.execute(view["workflow_id"])
    assert wf.get_workflow(view["workflow_id"])["state"] == "awaiting_authorization"
    # an approval given straight to the service (not through the workflow) is not an approval of this workflow
    svc.approve(view["plan_id"], "someone")
    with pytest.raises(ValidationError, match="approval_required"):
        wf.execute(view["workflow_id"])
    assert paid_invoice_ids(svc) == [] and cash(svc) == start
    refusals = [e for e in svc.audit_events() if e["event_type"] == "workflow_execution_refused"]
    assert len(refusals) == 2 and all(e["error_code"] == "approval_required" for e in refusals)
    # processing events, however many, never pays
    for i in range(3):
        go(wf, "customer_payment_received", {"amount_cents": 1_000 + i, "reference": f"r{i}"})
    assert paid_invoice_ids(svc) == []


def test_approve_is_bound_to_the_exact_plan_and_state(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    with pytest.raises(ValidationError):
        wf.approve(view["workflow_id"], "  ")
    with pytest.raises(ValidationError):
        wf.approve("unknown", "alice")
    approved = wf.approve(view["workflow_id"], "alice")
    assert approved["approval"]["approver"] == "alice" and approved["approval"]["ts"] and approved["state"] == "awaiting_authorization"
    assert svc.is_approval_valid(view["plan_id"]) and not svc.is_approval_valid("0" * 16)
    event = [e for e in svc.audit_events() if e["event_type"] == "plan_approved"][-1]
    assert event["plan_id"] == view["plan_id"] and event["approval"]["plan_id"] == view["plan_id"]
    assert wf.approve(view["workflow_id"], "alice")["approval"] == approved["approval"]  # idempotent
    assert [e["event_type"] for e in svc.audit_events()].count("plan_approved") == 1
    done = wf.execute(view["workflow_id"])
    with pytest.raises(ValidationError):
        wf.approve(view["workflow_id"], "alice")  # completed workflows cannot be approved


def test_full_execution_completes_and_is_idempotent(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    before = cash(svc)
    wf.approve(view["workflow_id"], "alice")
    result = wf.execute(view["workflow_id"])
    assert result["state"] == "completed" and result["replayed"] is False
    assert [p["invoice_id"] for p in result["payments"]] == BASELINE_PAYMENTS
    assert result["cash_after_cents"] == before - 1_335_000 == cash(svc)
    assert all(p["idempotency_key"].startswith(view["workflow_id"] + ":") for p in svc.get_ledger())  # run_key = workflow_id
    again = wf.execute(view["workflow_id"])
    assert again["replayed"] is True and again["payments"] == result["payments"]
    assert again["cash_after_cents"] == result["cash_after_cents"]
    assert len(svc.get_ledger()) == 3 and cash(svc) == result["cash_after_cents"]
    final = wf.get_workflow(view["workflow_id"])
    assert [h["to"] for h in final["history"]][-3:] == ["executing", "reconciling", "completed"]
    assert_history_matches_audit(svc, final)
    assert svc.verify_audit()["ok"]
    complete = [svc.decision_passport(i)["complete"] for i in range(1, 4)]
    assert all(complete)


def test_later_event_supersedes_and_invalidates_the_approval(svc, wf):
    first = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(first["workflow_id"], "alice")
    assert svc.is_approval_valid(first["plan_id"])
    second = go(wf, "customer_payment_received", {"amount_cents": 2_000, "reference": "b"})["workflow"]
    old = wf.get_workflow(first["workflow_id"])
    assert old["state"] == "superseded" and old["superseded_by"] == second["workflow_id"]
    assert not svc.is_approval_valid(first["plan_id"])
    assert "approval_invalidated" in audit_types(svc)
    superseded = [e for e in svc.audit_events() if e["event_type"] == "workflow_superseded"]
    assert len(superseded) == 1 and superseded[0]["inputs"]["workflow_id"] == first["workflow_id"]
    assert superseded[0]["outputs"]["approval_valid_after"] is False
    start = cash(svc)
    with pytest.raises(ValidationError):
        wf.execute(first["workflow_id"])
    with pytest.raises(ValidationError):
        wf.approve(first["workflow_id"], "alice")
    assert paid_invoice_ids(svc) == [] and cash(svc) == start
    assert_history_matches_audit(svc, old)
    # the new workflow needs its own approval: the old one does not carry over
    with pytest.raises(ValidationError, match="approval_required"):
        wf.execute(second["workflow_id"])


def test_state_changed_between_plan_and_execute_is_refused(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    svc.receive_customer_payment(5_000, "outside the workflow")  # state moves without the workflow knowing
    start = cash(svc)
    with pytest.raises(ValidationError, match="approval_invalidated|plan_stale"):
        wf.execute(view["workflow_id"])
    failed = wf.get_workflow(view["workflow_id"])
    assert failed["state"] == "failed" and failed["error"]["code"] in ("approval_invalidated", "plan_stale")
    assert paid_invoice_ids(svc) == [] and cash(svc) == start
    assert_history_matches_audit(svc, failed)
    # retry re-plans from investigating against the current state and can then be approved and executed
    retried = wf.retry(view["workflow_id"])
    assert retried["state"] == "awaiting_authorization" and retried["plan_id"] != view["plan_id"]
    assert retried["approval"] is None and retried["error"] is None
    assert retried["history"][-6]["to"] == "failed" and retried["history"][-5]["to"] == "investigating"
    wf.approve(view["workflow_id"], "alice")
    assert wf.execute(view["workflow_id"])["state"] == "completed"
    assert len(svc.get_ledger()) == 3


def test_stale_unapproved_workflow_cannot_be_approved_but_can_be_retried(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    svc.receive_customer_payment(5_000, "outside")
    with pytest.raises(ValidationError, match="plan_stale"):
        wf.approve(view["workflow_id"], "alice")
    retried = wf.retry(view["workflow_id"])
    assert retried["state"] == "awaiting_authorization" and retried["plan_id"] != view["plan_id"]
    assert_history_matches_audit(svc, retried)


def test_reject_closes_the_workflow(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    rejected = wf.reject(view["workflow_id"], "alice", "not now")
    assert rejected["state"] == "rejected" and "not now" in rejected["history"][-1]["reason"]
    with pytest.raises(ValidationError):
        wf.execute(view["workflow_id"])
    with pytest.raises(ValidationError):
        wf.reject(view["workflow_id"], "alice")
    assert paid_invoice_ids(svc) == []


def test_empty_plan_still_needs_an_explicit_approval(svc, wf):
    done = go(wf, "obligation_detected", {"amount_cents": 1_500_000, "label": "everything is spoken for"})
    view = done["workflow"]
    assert view["state"] == "awaiting_authorization" and view["plan_summary"]["payments"] == []
    with pytest.raises(ValidationError, match="approval_required"):
        wf.execute(view["workflow_id"])


# ----- needs_review ---------------------------------------------------------------------------------------------

def test_blocking_findings_with_nothing_payable_go_to_needs_review(tmp_path):
    service = one_invoice_world(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    done = go(engine, "evidence_conflict_detected", {"document_id": "b_contract.md", "trust": "verified",
                                                     "text": contract("X-001", "2026-12-20")})
    view = done["workflow"]
    assert view["state"] == "needs_review" and view["plan_id"] is None and view["plan_summary"] is None
    assert view["reasons"] and any("conflicting_trusted_documents" in r for r in view["reasons"])
    assert [n["code"] for n in view["needs_review"]] == ["conflicting_trusted_documents"]
    assert view["needs_review"][0]["invoice_id"] == "X-001"
    assert [h["to"] for h in view["history"]] == ["investigating", "validating_evidence", "needs_review"]
    assert_history_matches_audit(service, view)
    with pytest.raises(ValidationError):
        engine.approve(view["workflow_id"], "alice")
    with pytest.raises(ValidationError):
        engine.execute(view["workflow_id"])
    assert service.get_ledger() == []


def test_resolve_review_proceed_excluding_then_dismiss(tmp_path):
    service = one_invoice_world(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    conflict = {"document_id": "b_contract.md", "trust": "verified", "text": contract("X-001", "2026-12-20")}
    view = go(engine, "evidence_conflict_detected", conflict)["workflow"]
    with pytest.raises(ValidationError):
        engine.resolve_review(view["workflow_id"], "alice", "pay_anyway")
    with pytest.raises(ValidationError):
        engine.resolve_review(view["workflow_id"], "", "dismiss")
    resolved = engine.resolve_review(view["workflow_id"], "alice", "proceed_excluding")
    assert resolved["state"] == "awaiting_authorization" and resolved["plan_summary"]["payments"] == []
    assert [h["to"] for h in resolved["history"]][-3:] == ["optimizing", "validating_policy", "awaiting_authorization"]
    assert "alice" in next(h for h in resolved["history"] if h["to"] == "optimizing")["reason"]
    assert_history_matches_audit(service, resolved)
    assert "workflow_review_resolved" in audit_types(service)
    with pytest.raises(ValidationError):
        engine.resolve_review(view["workflow_id"], "alice", "dismiss")  # no longer in needs_review
    # the conflict is still there, so a new invoice without evidence leaves nothing payable again
    other = go(engine, "invoice_received", {"invoice_id": "X-002", "vendor": "v", "face_cents": 1_000, "document": None})["workflow"]
    assert other["state"] == "needs_review"
    assert {n["code"] for n in other["needs_review"]} == {"conflicting_trusted_documents", "missing_evidence"}
    assert engine.resolve_review(other["workflow_id"], "alice", "dismiss")["state"] == "rejected"


def test_dismiss_rejects_the_workflow(tmp_path):
    service = one_invoice_world(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    view = go(engine, "evidence_conflict_detected", {"document_id": "b_contract.md", "trust": "verified",
                                                     "text": contract("X-001", "2026-12-20")})["workflow"]
    dismissed = engine.resolve_review(view["workflow_id"], "alice", "dismiss")
    assert dismissed["state"] == "rejected" and "dismissed by alice" in dismissed["history"][-1]["reason"]
    assert_history_matches_audit(service, dismissed)


def test_agent_without_requirements_goes_to_needs_review_not_failed(svc):
    engine = WorkflowEngine(svc, EmptyAgent("Replay agent stopped: RuntimeError: boom"))
    view = go(engine, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    assert view["state"] == "needs_review" and view["error"] is None
    assert any("no requirements" in r and "boom" in r for r in view["reasons"])
    assert view["agent_mode"] == "replay" and view["plan_id"] is None
    engine.set_agent(RecordingAgent())  # the user fixes the agent; retry re-investigates
    retried = engine.retry(view["workflow_id"])
    assert retried["state"] == "awaiting_authorization" and retried["reasons"] == []
    assert_history_matches_audit(svc, retried)


# ----- agent and execution failures -----------------------------------------------------------------------------

def test_agent_exception_fails_the_workflow_and_retry_recovers(svc):
    agent = RecordingAgent(fail_times=1, exc=RuntimeError("model exploded"))
    engine = WorkflowEngine(svc, agent)
    view = go(engine, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    assert view["state"] == "failed" and view["error"]["code"] == "agent_error" and "model exploded" in view["error"]["message"]
    last = view["history"][-1]
    record = next(e for e in svc.audit_events() if e["event_id"] == last["audit_event_id"])
    assert record["status"] == "error" and record["error_code"] == "agent_error"
    assert paid_invoice_ids(svc) == []
    with pytest.raises(ValidationError):
        engine.approve(view["workflow_id"], "alice")
    retried = engine.retry(view["workflow_id"])
    assert retried["state"] == "awaiting_authorization" and retried["error"] is None
    assert [h["to"] for h in retried["history"]][-6:] == ["failed", "investigating", "validating_evidence", "optimizing",
                                                         "validating_policy", "awaiting_authorization"]
    assert retried["run_id"] != view["run_id"]
    assert_history_matches_audit(svc, retried)
    with pytest.raises(ValidationError):
        engine.retry(view["workflow_id"])  # only failed / needs_review workflows can be retried


def test_execution_failure_leaves_cash_unchanged_and_retry_is_idempotent(svc, wf, monkeypatch):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    real_execute, calls = svc.execute, []

    def flaky(plan_id, run_key):
        calls.append(run_key)
        if len(calls) == 1:
            raise ValidationError("sandbox ledger unavailable")
        return real_execute(plan_id, run_key)

    monkeypatch.setattr(svc, "execute", flaky)
    start = cash(svc)
    with pytest.raises(ValidationError, match="sandbox ledger unavailable"):
        wf.execute(view["workflow_id"])
    failed = wf.get_workflow(view["workflow_id"])
    assert failed["state"] == "failed" and failed["error"]["code"] == "execution_error"
    assert cash(svc) == start and svc.get_ledger() == []
    assert [h["to"] for h in failed["history"]][-2:] == ["executing", "failed"]
    assert not svc.is_approval_valid(view["plan_id"])  # a failed workflow leaves no executable approval behind
    retried = wf.retry(view["workflow_id"])  # re-plans; paying again needs a fresh, explicit approval
    assert retried["state"] == "awaiting_authorization" and retried["approval"] is None
    with pytest.raises(ValidationError, match="approval_required"):
        wf.execute(view["workflow_id"])
    wf.approve(view["workflow_id"], "alice")
    assert wf.execute(view["workflow_id"])["state"] == "completed"
    assert calls == [view["workflow_id"]] * 2  # run_key = workflow_id both times
    assert len(svc.get_ledger()) == 3 and cash(svc) == start - 1_335_000
    assert wf.execute(view["workflow_id"])["replayed"] is True
    assert len(svc.get_ledger()) == 3
    assert_history_matches_audit(svc, wf.get_workflow(view["workflow_id"]))


def test_failure_after_payment_is_resolved_from_the_ledger_never_paid_twice(svc, wf, monkeypatch):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    real_execute = svc.execute

    def pays_then_breaks(plan_id, run_key):
        real_execute(plan_id, run_key)
        raise RuntimeError("connection lost after commit")

    monkeypatch.setattr(svc, "execute", pays_then_breaks)
    with pytest.raises(ValidationError):
        wf.execute(view["workflow_id"])
    after_payment = cash(svc)
    assert len(svc.get_ledger()) == 3 and wf.get_workflow(view["workflow_id"])["state"] == "failed"
    monkeypatch.setattr(svc, "execute", lambda *a: pytest.fail("a retry must not call the service again"))
    retried = wf.retry(view["workflow_id"])
    assert retried["state"] == "completed" and len(svc.get_ledger()) == 3 and cash(svc) == after_payment
    assert [h["to"] for h in retried["history"]][-4:] == ["executing", "failed", "reconciling", "completed"]
    assert wf.execute(view["workflow_id"])["payments"] == wf.execute(view["workflow_id"])["payments"]


def test_reconciliation_mismatch_fails_the_workflow(svc, wf, monkeypatch):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    real_get_ledger = svc.get_ledger
    monkeypatch.setattr(svc, "get_ledger", lambda: [{**r, "amount_cents": r["amount_cents"] + 1} for r in real_get_ledger()])
    with pytest.raises(ValidationError, match="reconciliation_failed"):
        wf.execute(view["workflow_id"])
    failed = wf.get_workflow(view["workflow_id"])
    assert failed["state"] == "failed" and failed["error"]["code"] == "reconciliation_failed"


def test_policy_validation_failures(svc, wf, monkeypatch):
    mismatch = {"matches": False, "differences": ["recorded ['A'] != recomputed ['B']"], "recorded_selected": [],
                "recomputed_selected": []}
    monkeypatch.setattr(svc, "replay_decision", lambda plan_id: mismatch)
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    assert view["state"] == "needs_review" and "does not match" in view["reasons"][0]
    assert view["plan_id"]  # the plan exists but cannot be approved
    with pytest.raises(ValidationError):
        wf.approve(view["workflow_id"], "alice")
    monkeypatch.undo()
    fingerprint = svc.state_fingerprint
    monkeypatch.setattr(svc, "state_fingerprint", lambda: "different-each-time" + str(len(svc.audit_events())))
    stale = go(wf, "customer_payment_received", {"amount_cents": 2_000, "reference": "b"})["workflow"]
    assert stale["state"] == "failed" and stale["error"]["code"] == "plan_stale"
    monkeypatch.setattr(svc, "state_fingerprint", fingerprint)


# ----- honest mode fields, agents -------------------------------------------------------------------------------

def test_agent_mode_fields_are_honest(svc):
    engine = WorkflowEngine(svc, ReplayAgent())
    replay = go(engine, "customer_payment_received", {"amount_cents": 1, "reference": "a"})["workflow"]
    assert (replay["agent_mode"], replay["llm_requested"], replay["fallback_reason"]) == ("replay", False, None)
    engine.set_agent(FakeLLMAgent())
    live = go(engine, "customer_payment_received", {"amount_cents": 2, "reference": "b"})["workflow"]
    assert (live["agent_mode"], live["llm_requested"], live["fallback_reason"]) == ("llm", True, None)
    engine.set_agent(FakeLLMAgent(fallback="the model did not answer"))
    fell_back = go(engine, "customer_payment_received", {"amount_cents": 3, "reference": "c"})["workflow"]
    assert fell_back["agent_mode"] == "replay" and fell_back["llm_requested"] is True
    assert fell_back["fallback_reason"].startswith("LLM unavailable") and "did not answer" in fell_back["fallback_reason"]
    assert fell_back["state"] == "awaiting_authorization"  # the fallback still produces a plan
    # history of earlier workflows is untouched by swapping agents
    first = engine.get_workflow(replay["workflow_id"])
    assert first["llm_requested"] is False and first["agent_mode"] == "replay" and first["state"] == "superseded"
    with pytest.raises(ValidationError):
        engine.set_agent(object())


def test_llm_requested_without_a_reason_is_reported_as_unknown(svc):
    class SilentFallback(FakeLLMAgent):
        def run(self, tools, on_event=None, context=None):
            result = ReplayAgent.run(self, tools, on_event)
            return type(result)(result.requirements, result.trace, "replay", ())

    view = go(WorkflowEngine(svc, SilentFallback()), "customer_payment_received", {"amount_cents": 1, "reference": "a"})["workflow"]
    assert view["llm_requested"] and view["agent_mode"] == "replay" and "no reason" in view["fallback_reason"]


def test_agents_without_context_support_still_work(svc):
    view = go(WorkflowEngine(svc, NoContextAgent()), "customer_payment_received", {"amount_cents": 1, "reference": "a"})["workflow"]
    assert view["state"] == "awaiting_authorization"


# ----- queue behaviour ------------------------------------------------------------------------------------------

def test_process_pending_is_fifo_and_respects_max_events(svc, wf):
    ids = [wf.submit_event("customer_payment_received", {"amount_cents": 100 + i, "reference": f"r{i}"})["event_id"] for i in range(3)]
    first_two = wf.process_pending(max_events=2)
    assert [e["event_id"] for e in first_two] == ids[:2]
    assert [e["status"] for e in wf.list_events()] == ["processed", "processed", "pending"]
    assert [e["event_id"] for e in wf.process_pending()] == ids[2:]
    assert wf.process_pending() == []
    assert [w["state"] for w in wf.list_workflows()] == ["superseded", "superseded", "awaiting_authorization"]


def test_two_engines_are_isolated(tmp_path):
    a = WorkflowEngine(make_service(tmp_path / "a"), RecordingAgent())
    b = WorkflowEngine(make_service(tmp_path / "b"), RecordingAgent())
    go(a, "customer_payment_received", {"amount_cents": 1_000, "reference": "same"})
    assert b.list_events() == [] and b.list_workflows() == []
    # the same event is not a duplicate in another session
    receipt = b.submit_event("customer_payment_received", {"amount_cents": 1_000, "reference": "same"})
    assert receipt["duplicate"] is False
    with pytest.raises(ValidationError):
        b.get_workflow(a.list_workflows()[0]["workflow_id"])


def test_two_engines_over_one_service_do_not_share_events_or_workflows(svc):
    a, b = WorkflowEngine(svc, RecordingAgent()), WorkflowEngine(svc, RecordingAgent())
    go(a, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})
    assert b.list_events() == [] and b.list_workflows() == []


def test_injected_clock_is_used_for_timestamps(svc):
    ticks = iter(range(1, 10_000))
    engine = WorkflowEngine(svc, RecordingAgent(), clock=lambda: f"t{next(ticks):05d}")
    view = go(engine, "customer_payment_received", {"amount_cents": 1, "reference": "a"})["workflow"]
    assert view["created_ts"].startswith("t") and all(h["ts"].startswith("t") for h in view["history"])
    stamps = [h["ts"] for h in view["history"]]
    assert stamps == sorted(stamps) and view["updated_ts"] == stamps[-1]


def test_unsupported_claim_is_deferred_for_review_not_raised(svc):
    engine = WorkflowEngine(svc, TamperingAgent("SOFT-001"))
    view = go(engine, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    assert view["state"] == "awaiting_authorization" and view["error"] is None
    assert {n["invoice_id"]: n["code"] for n in view["needs_review"]} == {"SOFT-001": "unsupported_claim"}
    assert "SOFT-001" not in view["plan_summary"]["payments"] and "SOFT-001" in view["plan_summary"]["deferred"]
    engine.approve(view["workflow_id"], "alice")
    engine.execute(view["workflow_id"])
    assert "SOFT-001" not in paid_invoice_ids(svc) and paid_invoice_ids(svc)


def test_passport_links_payments_back_to_the_business_event_and_workflow(svc, wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    wf.execute(view["workflow_id"])
    passport = svc.decision_passport(1)
    assert passport["complete"] and passport["missing"] == []
    assert passport["recorded"]["trigger"]["event_type"] == "workflow_event_received"
    transitions = [e["inputs"]["to"] for e in passport["recorded"]["workflow"]]
    assert transitions[:5] == ["investigating", "validating_evidence", "optimizing", "validating_policy", "awaiting_authorization"]
    assert transitions[-3:] == ["executing", "reconciling", "completed"]


def test_back_to_back_events_leave_exactly_one_open_workflow(svc, wf):
    open_states = ("received", "investigating", "validating_evidence", "optimizing", "validating_policy",
                   "awaiting_authorization", "needs_review", "executing", "reconciling")
    for i in range(4):
        wf.submit_event("customer_payment_received", {"amount_cents": 100 + i, "reference": f"r{i}"})
    wf.process_pending()
    wf.submit_event("policy_changed", {"min_reserve_cents": 1_050_000})
    wf.process_pending()
    workflows = wf.list_workflows()
    assert len(workflows) == 5
    assert [w["state"] for w in workflows if w["state"] in open_states] == ["awaiting_authorization"]
    assert [w["state"] for w in workflows].count("superseded") == 4
    latest = workflows[-1]
    assert all(w["superseded_by"] for w in workflows[:-1]) and workflows[-2]["superseded_by"] == latest["workflow_id"]


def test_event_claiming_verified_trust_for_an_unknown_document_is_audited_with_the_trust_used(svc, wf):
    claim = {"document_id": "pretender.md", "trust": "verified", "text": contract("CLOUD-001", "2026-12-30", fee=1)}
    done = go(wf, "evidence_conflict_detected", claim)
    assert done["status"] == "processed"
    used = next(d["trust"] for d in svc.list_documents() if d["document_id"] == "pretender.md")
    events = svc.audit_events()
    received = next(e for e in events if e["event_type"] == "workflow_event_received")
    added = next(e for e in events if e["event_type"] == "document_added")
    assert received["inputs"]["payload"]["trust"] == "verified"  # what the event asked for
    assert added["inputs"]["trust"] == added["outputs"]["trust"] == used  # what the service actually applied
    assert received["seq"] < added["seq"]
    # an event that does not ask for trust gets (and is audited with) 'unverified'
    plain = go(wf, "evidence_conflict_detected", {"document_id": "plain.md", "text": contract("CLOUD-001", "2026-12-31", fee=1)})
    assert plain["status"] == "processed"
    added = [e for e in svc.audit_events() if e["event_type"] == "document_added"][-1]
    assert added["inputs"]["trust"] == "unverified" and next(
        d["trust"] for d in svc.list_documents() if d["document_id"] == "plain.md") == "unverified"


# ----- closing a workflow never leaves an executable approval at the service --------------------------------------

def assert_nothing_executable(svc, plan_id, cash_before):
    """The plan's approval is gone and a direct service.execute is refused with nothing paid."""
    assert svc.is_approval_valid(plan_id) is False
    with pytest.raises(ValidationError):
        svc.execute(plan_id, "direct-bypass")
    assert svc.get_ledger() == [] and cash(svc) == cash_before


def approved_awaiting(wf):
    view = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(view["workflow_id"], "alice")
    assert wf._svc.is_approval_valid(view["plan_id"])
    return view


def test_payment_execution_failed_report_revokes_the_approval(svc, wf):
    view = approved_awaiting(wf)
    start = cash(svc)
    go(wf, "payment_execution_failed", {"workflow_id": view["workflow_id"], "reason": "bank rejected"})
    closed = wf.get_workflow(view["workflow_id"])
    assert closed["state"] == "failed" and "approval revoked" in closed["history"][-1]["reason"]
    assert_nothing_executable(svc, view["plan_id"], start)
    assert "approval_revoked" in audit_types(svc)


def test_rejecting_an_approved_workflow_revokes_the_approval(svc, wf):
    view = approved_awaiting(wf)
    start = cash(svc)
    wf.reject(view["workflow_id"], "alice", "changed my mind")
    assert wf.get_workflow(view["workflow_id"])["state"] == "rejected"
    assert_nothing_executable(svc, view["plan_id"], start)


def test_superseding_by_an_event_without_a_state_change_revokes_the_approval(svc, wf):
    first = go(wf, "customer_payment_received", {"amount_cents": 1_000, "reference": "a"})["workflow"]
    wf.approve(first["workflow_id"], "alice")
    wf.execute(first["workflow_id"])  # completed; its payments are in the ledger
    second = go(wf, "customer_payment_received", {"amount_cents": 2_000, "reference": "b"})["workflow"]
    wf.approve(second["workflow_id"], "alice")
    assert svc.is_approval_valid(second["plan_id"])
    ledger, start = svc.get_ledger(), cash(svc)
    # reporting a failure for the first workflow changes no financial state, but it supersedes the open one
    go(wf, "payment_execution_failed", {"workflow_id": first["workflow_id"], "reason": "bank rejected"})
    old = wf.get_workflow(second["workflow_id"])
    assert old["state"] == "superseded" and "approval revoked" in old["history"][-1]["reason"]
    assert svc.is_approval_valid(second["plan_id"]) is False
    with pytest.raises(ValidationError):
        svc.execute(second["plan_id"], "direct-bypass")
    assert svc.get_ledger() == ledger and cash(svc) == start


def test_superseding_by_a_state_changing_event_leaves_nothing_executable(svc, wf):
    view = approved_awaiting(wf)
    start = cash(svc)
    go(wf, "customer_payment_received", {"amount_cents": 2_000, "reference": "b"})
    assert wf.get_workflow(view["workflow_id"])["state"] == "superseded"
    assert_nothing_executable(svc, view["plan_id"], start + 2_000)


def test_failed_execution_attempts_revoke_the_approval(svc, wf, monkeypatch):
    view = approved_awaiting(wf)
    start = cash(svc)
    monkeypatch.setattr(svc, "execute", lambda *a: (_ for _ in ()).throw(ValidationError("sandbox ledger unavailable")))
    with pytest.raises(ValidationError):
        wf.execute(view["workflow_id"])
    monkeypatch.undo()
    assert wf.get_workflow(view["workflow_id"])["state"] == "failed"
    assert_nothing_executable(svc, view["plan_id"], start)


def test_agent_failure_after_a_retry_of_an_approved_workflow_revokes_the_old_plan(svc):
    agent = RecordingAgent()
    engine = WorkflowEngine(svc, agent)
    view = approved_awaiting(engine)
    start = cash(svc)
    agent.fail_times = 1
    svc.receive_customer_payment(1, "outside")  # stale: retry must re-investigate, and the agent fails
    start += 1
    retried = engine.retry(view["workflow_id"])
    assert retried["state"] == "failed" and retried["error"]["code"] == "agent_error"
    assert_nothing_executable(svc, view["plan_id"], start)


def test_re_investigation_ending_in_needs_review_leaves_the_old_plan_unexecutable(svc, wf):
    view = approved_awaiting(wf)
    svc.receive_customer_payment(1, "outside")  # the plan goes stale, so a retry re-investigates
    start = cash(svc)
    wf.set_agent(EmptyAgent())
    retried = wf.retry(view["workflow_id"])
    assert retried["state"] == "needs_review" and retried["approval"] is None
    assert_nothing_executable(svc, view["plan_id"], start)


def test_closing_cleanup_never_raises_when_the_service_forgot_the_plan(svc, wf, monkeypatch):
    view = approved_awaiting(wf)

    def unknown(plan_id, reason):
        raise ValidationError("unknown plan_id; create a new plan")

    monkeypatch.setattr(svc, "revoke_approval", unknown)
    rejected = wf.reject(view["workflow_id"], "alice")
    assert rejected["state"] == "rejected" and "no approval to revoke" in rejected["history"][-1]["reason"]
    monkeypatch.setattr(svc, "revoke_approval", lambda *a: (_ for _ in ()).throw(RuntimeError("boom sk-test-SECRET123")))
    other = go(wf, "customer_payment_received", {"amount_cents": 5, "reference": "z"})["workflow"]
    wf.approve(other["workflow_id"], "alice")
    wf.reject(other["workflow_id"], "alice")
    last = wf.get_workflow(other["workflow_id"])["history"][-1]["reason"]
    assert "revocation failed" in last and "SECRET123" not in last
