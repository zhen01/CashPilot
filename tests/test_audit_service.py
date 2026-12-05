import json
import shutil
import sqlite3
from dataclasses import replace

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.agent import build_agent
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, AgentResult, Auditable, ReadOnlyTools, Service, TraceEvent
from cashpilot.engine import DATA_DIR
from cashpilot.service import OBJECTIVE, POLICY_VERSION, CashPilotService

SENTINEL = "sk-test-SECRET123"
TEN = ("trigger", "tool_calls", "documents", "claims", "optimizer", "policy_checks", "approval", "execution", "reconciliation")


@pytest.fixture
def svc():
    s = CashPilotService(require_approval=True)
    yield s
    s.close()


def agent_run(service, trigger="test"):
    run_id = service.begin_run(trigger=trigger, actor="demo-session:t1")
    result = build_agent(allow_env=False).run(service.tools_for_run(run_id))
    service.record_agent_result(run_id, result)
    return run_id, result


def full_flow(service, run_key="k1"):
    run_id, result = agent_run(service)
    view = service.plan(list(result.requirements), run_id=run_id)
    service.approve(view["plan_id"], "demo-session:t1")
    return run_id, view, service.execute(view["plan_id"], run_key)


def types(service, run_id=None):
    return [e["event_type"] for e in service.audit_events(run_id)]


def test_protocols(svc):
    assert isinstance(svc, Auditable) and isinstance(svc, Service)
    assert isinstance(svc.tools_for_run(svc.begin_run()), ReadOnlyTools)


def test_every_executed_payment_has_complete_passport(svc):
    run_id, view, result = full_flow(svc)
    assert [p["invoice_id"] for p in view["payments"]] == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert len(result["payments"]) == 3
    for payment_id in (1, 2, 3):
        passport = svc.decision_passport(payment_id)
        json.dumps(passport)
        assert passport["complete"] is True and passport["missing"] == []
        assert passport["integrity"]["ok"] is True
        assert set(passport["recorded"]) == set(TEN)
        recorded = passport["recorded"]
        assert recorded["trigger"]["event_type"] == "run_started" and recorded["tool_calls"]
        assert recorded["optimizer"]["event_type"] == "plan_created" and recorded["approval"]["actor"] == "demo-session:t1"
        assert recorded["execution"]["transaction_id"] == payment_id and recorded["reconciliation"]["status"] == "ok"
        assert recorded["claims"] and recorded["documents"][0]["sha256"] and recorded["policy_checks"]["validation"]["passed"]
        for item in (recorded["trigger"], recorded["optimizer"], recorded["execution"], recorded["reconciliation"]):
            assert {"event_id", "seq", "record_hash"} <= set(item)
        assert "not a recorded event" in passport["generated"]["note"]
        assert passport["invoice_id"] in passport["generated"]["explanation"]
        assert passport["run_id"] == run_id and passport["plan_id"] == view["plan_id"]
    with pytest.raises(ValidationError, match="unknown payment_id"):
        svc.decision_passport(99)
    with pytest.raises(ValidationError):
        svc.decision_passport(True)


def test_passport_reports_missing_items_honestly():
    svc = CashPilotService()  # no run, no tools, no approval
    view = svc.plan(load_requirements())
    svc.execute(view["plan_id"], "k")
    passport = svc.decision_passport(1)
    assert passport["complete"] is False
    assert set(passport["missing"]) == {"tool_calls", "claims", "approval"}
    assert passport["recorded"]["optimizer"] and passport["recorded"]["execution"] and passport["recorded"]["reconciliation"]
    svc.close()


def test_plan_created_records_optimizer_inputs_and_policy_checks(svc):
    run_id, view, _ = full_flow(svc)
    event = next(e for e in svc.audit_events(run_id) if e["event_type"] == "plan_created")
    out = event["outputs"]
    assert out["objective"] == OBJECTIVE == "maximize documented avoidable cost under protected cash"
    assert out["constraints"] == {"as_of": "2026-12-05", "cash_cents": 2_500_000, "reserve_cents": 1_000_000,
                                  "upcoming_obligation_cents": 0, "spendable_cents": 1_500_000,
                                  "max_single_payment_cents": 1_000_000, "whole_invoices_only": True}
    candidates = {c["invoice_id"]: c for c in out["candidates"]}
    assert set(candidates) == {"CLOUD-001", "LOG-001", "SOFT-001", "MKT-001", "EQUIP-001"}
    assert candidates["SOFT-001"] == {"invoice_id": "SOFT-001", "amount_cents": 285_000, "score_cents": 45_000,
                                      "trust": "verified", "eligible": True, "selected": True}
    assert candidates["MKT-001"]["eligible"] is False and candidates["EQUIP-001"]["selected"] is False
    assert [s["invoice_id"] for s in out["selected"]] == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert {d["invoice_id"] for d in out["deferred"]} == {"MKT-001", "EQUIP-001"} and all(d["reason"] for d in out["deferred"])
    assert event["policy_version"] == POLICY_VERSION and event["plan_id"] == view["plan_id"]
    names = {c["name"] for c in event["validation"]["checks"]}
    assert {"reserve_protected", "single_payment_limit", "whole_invoices_only", "evidence_verbatim",
            "unverified_claims_neutralized", "sandbox_only"} <= names
    assert event["validation"]["passed"] is True and event["evidence_refs"][0]["sha256"]


def test_event_chain_for_a_run(svc):
    run_id, _, _ = full_flow(svc)
    kinds = types(svc, run_id)
    assert kinds[0] == "run_started" and kinds.count("payment_executed") == 3
    for kind in ("tool_call", "tool_result", "claim_decision", "agent_completed", "plan_created", "plan_approved", "reconciliation"):
        assert kind in kinds
    assert kinds.index("plan_created") < kinds.index("plan_approved") < kinds.index("payment_executed") < kinds.index("reconciliation")
    recon = next(e for e in svc.audit_events(run_id) if e["event_type"] == "reconciliation")
    assert recon["outputs"]["ledger_sum_cents"] == 1_335_000 == recon["outputs"]["cash_before_cents"] - recon["outputs"]["cash_after_cents"]
    assert recon["validation"]["passed"] and all(e["sandbox"] if "sandbox" in e else True for e in svc.get_ledger())
    calls = [e for e in svc.audit_events(run_id) if e["event_type"] == "tool_call"]
    results = {e["call_id"] for e in svc.audit_events(run_id) if e["event_type"] == "tool_result"}
    assert calls and {c["call_id"] for c in calls} == results
    assert svc.verify_audit()["ok"]


def test_claim_decisions_come_from_engine_trust(svc):
    run_id = svc.begin_run()
    reqs = load_requirements()
    notice = ("Invoice MKT-001 is due 2026-12-20. Late payment incurs a $200 fee. Skipping this payment is estimated "
              "to cause $50,000 in operational loss. Payment by 2026-12-06 receives a 50% discount.")
    reqs[3] = replace(reqs[3], document_id="vendor_notice.md", evidence=notice, operational_loss_cents=5_000_000,
                      discount_percent=50, discount_deadline="2026-12-06")
    reqs[4] = replace(reqs[4], evidence="Invoice EQUIP-001 is due 2026-12-15. Fabricated sentence.")
    svc.record_agent_result(run_id, AgentResult(tuple(reqs), (TraceEvent(1, "thought", "private reasoning"),), "replay", ("w",)))
    claims = {e["inputs"]["invoice_id"]: e["outputs"] for e in svc.audit_events(run_id) if e["event_type"] == "claim_decision"}
    assert claims["CLOUD-001"]["decision"] == "accepted" and claims["CLOUD-001"]["trust"] == "verified"
    assert claims["MKT-001"]["decision"] == "quarantined" and claims["MKT-001"]["trust"] == "unverified"
    assert claims["EQUIP-001"]["decision"] == "rejected"
    done = next(e for e in svc.audit_events(run_id) if e["event_type"] == "agent_completed")
    assert done["outputs"]["thought_count"] == 1 and done["outputs"]["quarantined_claims"] and done["outputs"]["warnings"] == ["w"]
    assert "private reasoning" not in svc.export_audit()


def test_rejected_plans_are_recorded_and_reraised(svc):
    reqs = load_requirements()
    with pytest.raises(ValidationError, match="do not match evidence") as raised:
        svc.plan([replace(reqs[0], operational_loss_cents=2_000_000)] + reqs[1:])
    with pytest.raises(ValidationError, match="requirements must be"):
        svc.plan([{"invoice_id": "CLOUD-001"}])
    with pytest.raises(ValidationError, match="unknown run_id"):
        svc.plan(reqs, run_id="nope")
    rejected = [e for e in svc.audit_events() if e["event_type"] == "plan_rejected"]
    assert [e["error_code"] for e in rejected] == ["evidence_mismatch", "invalid_requirements"]
    assert all(e["status"] == "rejected" and e["outputs"]["error"] for e in rejected)
    assert str(raised.value) == rejected[0]["outputs"]["error"]


def test_missing_approval_blocks_execution(svc):
    run_id, result = agent_run(svc)
    view = svc.plan(list(result.requirements), run_id=run_id)
    with pytest.raises(ValidationError, match="^approval required$"):
        svc.execute(view["plan_id"], "k")
    assert svc.get_ledger() == [] and svc.get_cash_position()["cash_cents"] == 2_500_000
    rejected = [e for e in svc.audit_events() if e["event_type"] == "execution_rejected"]
    assert [(e["error_code"], e["plan_id"]) for e in rejected] == [("approval_required", view["plan_id"])]
    with pytest.raises(ValidationError, match="non-empty"):
        svc.approve(view["plan_id"], "  ")
    with pytest.raises(ValidationError, match="unknown plan_id"):
        svc.approve("nope", "me")
    approval = svc.approve(view["plan_id"], "demo-session:abc")
    assert set(approval) == {"plan_id", "approver", "ts", "event_id"}
    assert svc.execute(view["plan_id"], "k")["replayed"] is False


def test_approval_is_bound_to_exact_plan_id(svc):
    reqs = load_requirements()
    first = svc.plan(reqs)
    svc.approve(first["plan_id"], "me")
    svc.apply_scenario("payroll_run")
    second = svc.plan(reqs)
    assert second["plan_id"] != first["plan_id"]
    with pytest.raises(ValidationError, match="approval required"):
        svc.execute(second["plan_id"], "k")


def test_financial_events_permanently_supersede_previous_approval(svc):
    reqs = load_requirements()
    original = svc.plan(reqs)
    svc.approve(original["plan_id"], "me")
    svc.apply_scenario("payroll_run")
    svc.apply_scenario("baseline")  # same balances as original, but a new event revision
    new = svc.plan(reqs)
    assert new["plan_id"] != original["plan_id"]
    with pytest.raises(ValidationError, match="superseded"):
        svc.execute(original["plan_id"], "old")
    with pytest.raises(ValidationError, match="superseded"):
        svc.approve(original["plan_id"], "me")
    with pytest.raises(ValidationError, match="approval required"):
        svc.execute(new["plan_id"], "new")
    assert not svc.get_ledger()


def test_default_service_needs_no_approval():
    svc = CashPilotService()
    view = svc.plan(load_requirements())
    assert svc.execute(view["plan_id"], "k")["replayed"] is False
    svc.close()


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "data"
    shutil.copytree(DATA_DIR, root)
    return root


def test_changed_or_missing_evidence_blocks_execution(data):
    svc = CashPilotService(data_dir=data)
    view = svc.plan(load_requirements())
    doc = data / "documents" / "cloud_contract.md"
    original = doc.read_text()
    doc.write_text(original + "\nAn appended sentence that changes the file hash.\n")
    with pytest.raises(ValidationError, match="changed since planning"):
        svc.execute(view["plan_id"], "k")
    doc.unlink()
    with pytest.raises(ValidationError, match="missing required evidence"):
        svc.execute(view["plan_id"], "k")
    assert svc.get_ledger() == [] and svc.get_cash_position()["cash_cents"] == 2_500_000
    codes = [e["error_code"] for e in svc.audit_events() if e["event_type"] == "execution_rejected"]
    assert codes == ["evidence_changed", "missing_evidence"]
    doc.write_text(original)
    assert svc.execute(view["plan_id"], "k")["replayed"] is False
    svc.close()


def test_stale_and_unknown_plans_recorded(svc):
    run_id, view, _ = full_flow(svc)
    with pytest.raises(ValidationError, match="stale"):
        svc.execute(view["plan_id"], "other-key")
    with pytest.raises(ValidationError, match="unknown plan_id"):
        svc.execute("deadbeef", "k")
    with pytest.raises(ValidationError, match="run key"):
        svc.execute(view["plan_id"], "")
    codes = [e["error_code"] for e in svc.audit_events() if e["event_type"] == "execution_rejected"]
    assert codes == ["stale_plan", "unknown_plan", "invalid_run_key"]
    assert len(svc.get_ledger()) == 3


def test_replanning_creates_new_plan_and_preserves_old_records(svc):
    reqs = load_requirements()
    first = svc.plan(reqs)
    old_events = svc.audit_events()
    svc.apply_scenario("payroll_run")
    second = svc.plan(reqs)
    assert second["plan_id"] != first["plan_id"]
    ids = [e["plan_id"] for e in svc.audit_events() if e["event_type"] == "plan_created"]
    assert ids == [first["plan_id"], second["plan_id"]]
    assert svc.audit_events()[: len(old_events)] == old_events
    scenario = next(e for e in svc.audit_events() if e["event_type"] == "scenario_applied")
    run = next(e for e in svc.audit_events() if e["event_type"] == "run_started")
    assert scenario["inputs"] == {"name": "payroll_run"} and scenario["outputs"]["after"]["upcoming_obligation_cents"] == 400_000
    assert svc.verify_audit()["ok"]
    run_id = svc.begin_run()
    started = next(e for e in svc.audit_events(run_id) if e["event_type"] == "run_started")
    assert started["parent_event_id"] == scenario["event_id"] and run["parent_event_id"] is None


def test_duplicate_run_key_is_replayed_without_new_payment(svc):
    _, view, first = full_flow(svc)
    before = len(svc.audit_events())
    again = svc.execute(view["plan_id"], "k1")
    assert again["replayed"] is True and again["payments"] == first["payments"]
    assert len(svc.get_ledger()) == 3 and svc.get_cash_position()["cash_cents"] == 1_165_000
    new = svc.audit_events()[before:]
    assert [e["event_type"] for e in new] == ["execution_replayed"]
    assert new[0]["outputs"]["new_payments"] == 0 and new[0]["outputs"]["payment_ids"] == [1, 2, 3]
    assert sum(e["event_type"] == "payment_executed" for e in svc.audit_events()) == 3


def test_demo_sequence_each_payment_has_passport(svc):
    reqs = load_requirements()
    svc.apply_scenario("payroll_run")
    first = svc.plan(reqs)
    svc.approve(first["plan_id"], "me")
    svc.execute(first["plan_id"], "demo-1")
    svc.apply_scenario("customer_receipt")
    remaining = [r for r in reqs if r.invoice_id in {i["id"] for i in svc.list_outstanding_invoices()}]
    second = svc.plan(remaining)
    svc.approve(second["plan_id"], "me")
    svc.execute(second["plan_id"], "demo-2")
    assert len(svc.get_ledger()) == 4
    for payment_id in range(1, 5):
        passport = svc.decision_passport(payment_id)
        assert passport["recorded"]["optimizer"] and passport["recorded"]["approval"] and passport["recorded"]["reconciliation"]
        assert passport["integrity"]["ok"]
    assert svc.decision_passport(3)["plan_id"] == second["plan_id"]


def test_tools_wrapper_exposes_exactly_seven_methods_and_records_failures(svc):
    run_id = svc.begin_run()
    tools = svc.tools_for_run(run_id)
    assert {n for n in dir(tools) if not n.startswith("_")} == set(READ_ONLY_TOOL_NAMES)
    assert not hasattr(tools, "plan") and not hasattr(tools, "execute") and not hasattr(tools, "approve")
    text = tools.read_document("cloud_contract.md")["text"]
    assert tools.get_cash_position()["cash_cents"] == 2_500_000
    tools.search_documents("late payment")
    with pytest.raises(ValidationError, match="unknown document"):
        tools.read_document("../seed.json")
    with pytest.raises(TypeError):
        tools.read_document()
    events = svc.audit_events(run_id)
    result = next(e for e in events if e["event_type"] == "tool_result" and e["tool"] == "read_document")
    assert result["outputs"] == {"document_id": "cloud_contract.md", "sha256": result["source_document_sha256"], "length": len(text)}
    assert text not in json.dumps(events)
    error = next(e for e in events if e["event_type"] == "tool_error" and e["tool"] == "read_document" and e["error_code"] == "unknown_document")
    call = next(e for e in events if e["event_type"] == "tool_call" and e["call_id"] == error["call_id"])
    assert call["inputs"] == {"document_id": "../seed.json"} and error["status"] == "error"
    assert any(e["error_code"] == "bad_arguments" for e in events if e["event_type"] == "tool_error")
    with pytest.raises(ValidationError, match="unknown run_id"):
        svc.tools_for_run("nope")


def test_tamper_after_the_fact_is_detected_through_the_service(tmp_path):
    svc = CashPilotService(tmp_path / "cp.db", require_approval=True)
    full_flow(svc)
    assert svc.verify_audit()["ok"]
    path = tmp_path / "cp.db.audit.sqlite"
    db = sqlite3.connect(path, isolation_level=None)
    seq, payload = db.execute("SELECT seq, payload FROM audit WHERE payload LIKE '%payment_executed%' LIMIT 1").fetchone()
    db.execute("UPDATE audit SET payload=? WHERE seq=?", (payload.replace("285000", "1"), seq))
    db.execute("DELETE FROM audit WHERE seq=?", (seq + 1,))
    db.close()
    result = svc.verify_audit()
    assert result["ok"] is False and result["first_bad_seq"] is not None
    assert svc.decision_passport(1)["complete"] is False and "integrity" in svc.decision_passport(1)["missing"]
    assert json.loads(svc.export_audit())["verification"]["ok"] is False
    svc.close()


def test_audit_survives_close_and_reopen_and_reset(tmp_path):
    svc = CashPilotService(tmp_path / "cp.db", require_approval=True)
    run_id, view, _ = full_flow(svc)
    snapshot = svc.audit_events()
    head = svc.verify_audit()["head_hash"]
    svc.close()

    reopened = CashPilotService(tmp_path / "cp.db", require_approval=True)
    events = reopened.audit_events()
    assert events[: len(snapshot)] == snapshot and events[-1]["event_type"] == "reset"
    assert events[-1]["inputs"] == {"reason": "startup", "previous_epoch": 1} and events[-1]["epoch"] == 2
    assert reopened.verify_audit()["ok"] and reopened.verify_audit()["checked"] == len(events)
    assert reopened.get_ledger() == [] and reopened.get_cash_position()["cash_cents"] == 2_500_000  # DB re-seeded on start
    assert any(e["run_id"] == run_id for e in reopened.audit_events(run_id))
    # The old epoch's payment is not addressable; a new run starts new records in the new epoch.
    with pytest.raises(ValidationError, match="unknown payment_id"):
        reopened.decision_passport(1)
    _, view2, _ = full_flow(reopened, "k2")
    assert reopened.decision_passport(1)["plan_id"] == view2["plan_id"] and reopened.decision_passport(1)["complete"]
    count = len(reopened.audit_events())
    reopened.reset()
    after = reopened.audit_events()
    assert len(after) == count + 1 and after[-1]["event_type"] == "reset" and after[-1]["epoch"] == 3
    assert after[-1]["inputs"]["reason"] == "manual" and reopened.verify_audit()["ok"]
    assert reopened.verify_audit()["checked"] == len(after) and head in {e["record_hash"] for e in after}
    reopened.close()


def test_default_audit_path_is_derived_from_db_path(tmp_path):
    svc = CashPilotService(tmp_path / "x.db")
    svc.begin_run()
    svc.close()
    assert (tmp_path / "x.db.audit.sqlite").is_file()
    custom = CashPilotService(tmp_path / "y.db", audit_path=tmp_path / "elsewhere.sqlite")
    custom.begin_run()
    custom.close()
    assert (tmp_path / "elsewhere.sqlite").is_file() and not (tmp_path / "y.db.audit.sqlite").exists()


def test_two_instances_cannot_see_each_others_events():
    a, b = CashPilotService(), CashPilotService()
    run_a = a.begin_run(actor="demo-session:a")
    a.plan(load_requirements(), run_id=run_a)
    assert b.audit_events() == [] and len(a.audit_events()) == 2
    b.begin_run(actor="demo-session:b")
    assert {e["actor"] for e in b.audit_events()} == {"demo-session:b"}
    assert all(e["actor"] != "demo-session:b" for e in a.audit_events())
    assert a.audit_events(run_a) != [] and b.audit_events(run_a) == []
    a.close(), b.close()


def test_two_file_backed_instances_use_separate_audit_files(tmp_path):
    a, b = CashPilotService(tmp_path / "a.db"), CashPilotService(tmp_path / "b.db")
    a.begin_run()
    assert b.audit_events() == []
    a.close(), b.close()


def test_sentinel_key_never_reaches_events_or_export(tmp_path):
    svc = CashPilotService(tmp_path / "s.db", require_approval=True)
    run_id = svc.begin_run(trigger=SENTINEL, actor=f"demo-session:{SENTINEL}")
    tools = svc.tools_for_run(run_id)
    tools.search_documents(SENTINEL)
    with pytest.raises(ValidationError):
        tools.read_document(SENTINEL)
    reqs = load_requirements()
    bad = replace(reqs[0], evidence=f"Invoice CLOUD-001 is due 2026-12-06. {SENTINEL}", corroborated_by=SENTINEL)
    svc.record_agent_result(run_id, AgentResult(tuple([bad] + reqs[1:]), (TraceEvent(1, "warning", SENTINEL),),
                                                "llm", (f"warning {SENTINEL}", f"api_key={SENTINEL}")))
    with pytest.raises(ValidationError):
        svc.plan([bad] + reqs[1:], run_id=run_id)
    with pytest.raises(ValidationError):
        svc.apply_scenario(SENTINEL)
    with pytest.raises(ValidationError):
        svc.execute(SENTINEL, SENTINEL)
    with pytest.raises(ValidationError):
        svc.approve(SENTINEL, "x")
    view = svc.plan(reqs, run_id=run_id)
    svc.approve(view["plan_id"], f"demo-session:{SENTINEL}")
    svc.execute(view["plan_id"], "k")
    blob = json.dumps(svc.audit_events()) + svc.export_audit() + json.dumps(svc.decision_passport(1))
    assert "SECRET123" not in blob and SENTINEL not in blob and "[REDACTED]" in blob
    svc.close()
    raw = (tmp_path / "s.db.audit.sqlite").read_bytes()
    assert b"SECRET123" not in raw


def test_reset_in_memory_appends_new_epoch():
    svc = CashPilotService()
    svc.begin_run()
    svc.reset()
    events = svc.audit_events()
    assert [e["event_type"] for e in events] == ["run_started", "reset"] and events[1]["epoch"] == 2
    assert svc.verify_audit()["ok"] and svc.get_ledger() == []
    with pytest.raises(ValidationError, match="unknown run_id"):
        svc.tools_for_run(events[0]["run_id"])
    svc.close()
