import json
import sqlite3
from dataclasses import replace

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.audit import _record_hash, canonical
from cashpilot.contracts import Treasury
from cashpilot.service import CashPilotService


@pytest.fixture
def reqs():
    return load_requirements()


def rewrite_chain(path, mutate, event_type="plan_created"):
    """Corrupt a recorded event and re-hash the whole chain so only semantic replay can notice."""
    db = sqlite3.connect(path, isolation_level=None)
    rows = db.execute("SELECT seq, payload FROM audit ORDER BY seq").fetchall()
    prev = "0" * 64
    for seq, payload in rows:
        record = json.loads(payload)
        if record["event_type"] == event_type:
            mutate(record)
        record["prev_hash"] = prev
        record["record_hash"] = _record_hash(record)
        prev = record["record_hash"]
        db.execute("UPDATE audit SET payload=?, record_hash=?, prev_hash=? WHERE seq=?",
                   (canonical(record), record["record_hash"], record["prev_hash"], seq))
    db.close()


def test_service_satisfies_treasury(reqs):
    s = CashPilotService()
    assert isinstance(s, Treasury)
    s.close()


def test_replay_matches_baseline_and_variants(reqs):
    s = CashPilotService()
    base = s.plan(reqs)
    result = s.replay_decision(base["plan_id"])
    json.dumps(result)
    assert result["matches"] is True and result["differences"] == []
    assert result["recorded_selected"] == result["recomputed_selected"] == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert result["objective_recorded"] == result["objective_recomputed"] == 1_535_000
    assert result["integrity"]["ok"] and result["plan_id"] == base["plan_id"]
    s.apply_scenario("payroll_run")
    reduced = s.plan(reqs)
    replay = s.replay_decision(reduced["plan_id"])
    assert replay["matches"] and replay["recomputed_selected"] == ["CLOUD-001", "LOG-001"]
    s.add_invoice("NEW-001", "V", 10_000)
    assert s.replay_decision(s.plan(reqs)["plan_id"])["matches"]  # plans with needs_review replay too
    with pytest.raises(ValidationError, match="unknown plan_id"):
        s.replay_decision("nope")
    with pytest.raises(ValidationError):
        s.replay_decision(None)
    s.close()


def test_replay_works_from_the_audit_store_alone_after_restart(tmp_path, reqs):
    s = CashPilotService(tmp_path / "cp.db")
    plan_id = s.plan(reqs)["plan_id"]
    s.close()
    reopened = CashPilotService(tmp_path / "cp.db")  # re-seeded DB, no in-memory plans
    assert plan_id not in reopened._plans
    result = reopened.replay_decision(plan_id)
    assert result["matches"] is True and result["recomputed_selected"] == ["CLOUD-001", "LOG-001", "SOFT-001"]
    reopened.close()


def test_replay_detects_tampered_chain(tmp_path, reqs):
    s = CashPilotService(tmp_path / "cp.db")
    plan_id = s.plan(reqs)["plan_id"]
    db = sqlite3.connect(tmp_path / "cp.db.audit.sqlite", isolation_level=None)
    seq, payload = db.execute("SELECT seq, payload FROM audit WHERE payload LIKE '%plan_created%'").fetchone()
    db.execute("UPDATE audit SET payload=? WHERE seq=?", (payload.replace("CLOUD-001", "XLOUD-001", 1), seq))
    db.close()
    result = s.replay_decision(plan_id)
    assert result["matches"] is False and result["integrity"]["ok"] is False
    assert any("failed verification" in d for d in result["differences"])
    s.close()


@pytest.mark.parametrize("label, mutate, expect", [
    ("dropped selection", lambda r: r["outputs"].update(selected=[x for x in r["outputs"]["selected"] if x["invoice_id"] != "SOFT-001"]),
     "selected invoices differ"),
    ("swapped selection", lambda r: r["outputs"].update(selected=[{**r["outputs"]["selected"][0], "invoice_id": "EQUIP-001"}]),
     "selected invoices differ"),
    ("inflated objective", lambda r: r["outputs"].update(estimated_avoided_cost_cents=9_999_999), "objective differs"),
    ("inflated candidate score", lambda r: r["outputs"]["candidates"][4].update(score_cents=5_000_000), "objective differs"),
    ("inflated score of a rejected candidate", lambda r: r["outputs"]["candidates"][1].update(score_cents=50_000_000), "selected invoices differ"),
    ("shrunk capacity", lambda r: r["outputs"]["constraints"].update(cash_cents=1_500_000, spendable_cents=500_000), "capacity"),
    ("edited amount", lambda r: r["outputs"]["selected"][0].update(amount_cents=1), "candidate amount"),
    ("edited total", lambda r: r["outputs"].update(total_cents=1), "total"),
    ("flipped eligible", lambda r: r["outputs"]["candidates"][3].update(eligible=True), "eligible"),
    ("malformed", lambda r: r["outputs"].pop("candidates"), "malformed"),
])
def test_corrupted_recorded_plan_is_reported_even_with_a_consistently_rewritten_chain(tmp_path, reqs, label, mutate, expect):
    s = CashPilotService(tmp_path / "cp.db")
    plan_id = s.plan(reqs)["plan_id"]
    assert s.replay_decision(plan_id)["matches"] is True
    rewrite_chain(tmp_path / "cp.db.audit.sqlite", mutate)
    assert s.verify_audit()["ok"] is True  # the chain itself was rewritten consistently...
    result = s.replay_decision(plan_id)
    assert result["matches"] is False, label  # ...but the recorded decision no longer reproduces
    assert any(expect in d for d in result["differences"]), result["differences"]
    s.close()


def test_replay_uses_the_latest_plan_created_for_a_plan_id(reqs):
    s = CashPilotService()
    first = s.plan(reqs)
    again = s.plan(reqs)
    assert first["plan_id"] == again["plan_id"]
    assert s.replay_decision(first["plan_id"])["event_id"] == [e for e in s.audit_events() if e["event_type"] == "plan_created"][-1]["event_id"]
    s.close()


# ---- passport extensions -------------------------------------------------------------------

def run_with_workflow_event(s, reqs):
    received = s.record_audit_event("workflow_event_received", actor="workflow", component="workflow", run_id="wf-run",
                                    inputs={"event_type": "invoice_received", "payload": {"invoice_id": "X"}})
    run_id = s.begin_run("event:invoice_received", "workflow", parent_event_id=received["event_id"])
    tools = s.tools_for_run(run_id)
    tools.list_documents()
    from cashpilot.contracts import AgentResult
    s.record_agent_result(run_id, AgentResult(tuple(reqs), (), "replay"))
    s.record_audit_event("workflow_transition", run_id=run_id, actor="workflow", component="workflow",
                         inputs={"from": "received", "to": "investigating", "reason": "start", "workflow_id": "wf1"})
    s.record_audit_event("workflow_transition", run_id=run_id, actor="workflow", component="workflow",
                         inputs={"from": "investigating", "to": "optimizing", "reason": "agent done", "workflow_id": "wf1"})
    view = s.plan(reqs, run_id=run_id)
    s.approve(view["plan_id"], "demo-session:t")
    return received, run_id, view


def test_passport_shows_workflow_trigger_transitions_and_invalidations(reqs):
    s = CashPilotService(require_approval=True)
    received, run_id, view = run_with_workflow_event(s, reqs)
    # an earlier approval of a different plan gets invalidated; it is only listed for its own plan
    s.execute(view["plan_id"], "wf1")
    passport = s.decision_passport(1)
    recorded = passport["recorded"]
    assert recorded["trigger"]["event_type"] == "workflow_event_received" and recorded["trigger"]["event_id"] == received["event_id"]
    assert recorded["run"]["event_type"] == "run_started" and recorded["run"]["parent_event_id"] == received["event_id"]
    assert [(e["inputs"]["from"], e["inputs"]["to"]) for e in recorded["workflow"]] == [("received", "investigating"), ("investigating", "optimizing")]
    assert recorded["invalidations"] == [] and passport["complete"] is True and passport["missing"] == []
    json.dumps(passport)
    s.close()


def test_passport_lists_invalidations_for_the_plan_and_keeps_manual_runs_trigger(reqs):
    s = CashPilotService(require_approval=True)
    run_id = s.begin_run()
    first = s.plan(reqs, run_id=run_id)
    s.approve(first["plan_id"], "me")
    s.apply_scenario("customer_receipt")  # invalidates `first`
    assert [e["plan_id"] for e in s.audit_events() if e["event_type"] == "approval_invalidated"] == [first["plan_id"]]
    second = s.plan(reqs, run_id=run_id)
    s.approve(second["plan_id"], "me")
    s.execute(second["plan_id"], "k")
    passport = s.decision_passport(1)
    assert passport["recorded"]["trigger"]["event_type"] == "run_started" and passport["recorded"]["workflow"] == []
    assert passport["recorded"]["invalidations"] == []  # the executed plan itself was never invalidated
    s.close()


def test_passport_invalidations_for_the_same_plan_id(reqs):
    s = CashPilotService(require_approval=True)
    s.plan(reqs)  # same plan content will be re-created after an invalidate/restore cycle
    view = s.plan(reqs)
    s.approve(view["plan_id"], "me")
    s.apply_scenario("payroll_run")
    s.apply_scenario("baseline")
    again = s.plan(reqs)
    assert again["plan_id"] == view["plan_id"] and s.is_approval_valid(again["plan_id"]) is False
    s.approve(again["plan_id"], "me2")
    s.execute(again["plan_id"], "k")
    passport = s.decision_passport(1)
    assert [e["plan_id"] for e in passport["recorded"]["invalidations"]] == [view["plan_id"]]
    assert passport["recorded"]["approval"]["actor"] == "me2"
    s.close()
