"""Persistence and crash recovery of the workflow store (file-backed)."""

import pytest

from cashpilot.contracts import Workflow
from cashpilot.engine import ValidationError
from cashpilot.workflow import WorkflowEngine
from test_workflow import assert_history_matches_audit, cash, go
from workflow_support import Crash, RecordingAgent, audit_types, make_service, paid_invoice_ids


@pytest.fixture
def svc(tmp_path):
    return make_service(tmp_path)


@pytest.fixture
def store(tmp_path):
    return tmp_path / "workflow.sqlite"


EVENT = ("customer_payment_received", {"amount_cents": 1_000, "reference": "a"})


def crash_here(monkeypatch, obj, name, times=1):
    """Make obj.name raise Crash (the process 'dies') the first `times` calls, then behave normally."""
    real, left = getattr(obj, name), [times]

    def wrapper(*args, **kwargs):
        if left[0] > 0:
            left[0] -= 1
            raise Crash(name)
        return real(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)


def test_store_survives_reopen_without_recovery_work(svc, store):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    view = go(engine, *EVENT)["workflow"]
    engine.approve(view["workflow_id"], "alice")
    engine.close()
    reopened = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    assert isinstance(reopened, Workflow)
    assert reopened.recovered == [] and reopened.recover() == []
    assert reopened.get_workflow(view["workflow_id"])["approval"]["approver"] == "alice"
    assert [e["event_id"] for e in reopened.list_events()] == [view["event_id"]]
    assert reopened.submit_event(*EVENT)["duplicate"] is True  # dedupe survives a restart
    assert reopened.execute(view["workflow_id"])["state"] == "completed"


@pytest.mark.parametrize("crash_target", ["agent", "plan"])
def test_workflow_stuck_mid_pipeline_is_rerun_from_investigating(svc, store, monkeypatch, crash_target):
    agent = RecordingAgent()
    engine = WorkflowEngine(svc, agent, store_path=store)
    crash_here(monkeypatch, agent if crash_target == "agent" else svc, "run" if crash_target == "agent" else "plan")
    engine.submit_event(*EVENT)
    with pytest.raises(Crash):
        engine.process_pending()
    stuck = engine.list_workflows()[0]
    assert stuck["state"] == ("investigating" if crash_target == "agent" else "optimizing")
    engine.close()
    monkeypatch.undo()

    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    assert restarted.recovered == [stuck["workflow_id"]]
    view = restarted.get_workflow(stuck["workflow_id"])
    assert view["state"] == "awaiting_authorization" and view["plan_id"]
    assert view["history"][len(stuck["history"])]["to"] == "investigating"
    assert "recovered" in view["history"][len(stuck["history"])]["reason"]
    assert "workflow_recovered" in audit_types(svc)
    assert_history_matches_audit(svc, view)
    assert restarted.recover() == []  # nothing left to do the second time
    assert len(restarted.list_workflows()) == 1 and paid_invoice_ids(svc) == []


def test_recovery_supersedes_all_but_the_newest_stuck_workflow(svc, store, monkeypatch):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    first = go(engine, *EVENT)["workflow"]
    # a second workflow is created and stuck while the first is still open (crash between creation and supersession)
    monkeypatch.setattr(engine, "_supersede_open", lambda *a, **k: (_ for _ in ()).throw(Crash("supersede")))
    engine.submit_event("customer_payment_received", {"amount_cents": 2_000, "reference": "b"})
    with pytest.raises(Crash):
        engine.process_pending()
    engine.close()
    monkeypatch.undo()
    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    older, newer = restarted.list_workflows()
    assert newer["state"] == "awaiting_authorization"
    assert restarted.get_workflow(first["workflow_id"])["state"] == "superseded"
    assert restarted.get_workflow(first["workflow_id"])["superseded_by"] == newer["workflow_id"]


def approved_workflow(engine):
    view = go(engine, *EVENT)["workflow"]
    engine.approve(view["workflow_id"], "alice")
    return view


def test_crash_after_payment_is_resolved_from_the_ledger_without_paying_again(svc, store, monkeypatch):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    view = approved_workflow(engine)
    real_execute = svc.execute

    def pay_then_die(plan_id, run_key):
        real_execute(plan_id, run_key)
        raise Crash("died after the payment committed")

    monkeypatch.setattr(svc, "execute", pay_then_die)
    with pytest.raises(Crash):
        engine.execute(view["workflow_id"])
    assert engine.get_workflow(view["workflow_id"])["state"] == "executing"
    paid_cash, rows = cash(svc), svc.get_ledger()
    engine.close()
    monkeypatch.setattr(svc, "execute", lambda *a: pytest.fail("recovery must never call execute"))

    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    done = restarted.get_workflow(view["workflow_id"])
    assert restarted.recovered == [view["workflow_id"]] and done["state"] == "completed"
    assert [h["to"] for h in done["history"]][-3:] == ["executing", "reconciling", "completed"]
    assert svc.get_ledger() == rows and cash(svc) == paid_cash and len(rows) == 3
    assert_history_matches_audit(svc, done)
    assert restarted.execute(view["workflow_id"])["replayed"] is True
    assert len(svc.get_ledger()) == 3


def test_crash_while_reconciling_is_resolved_from_the_ledger(svc, store, monkeypatch):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    view = approved_workflow(engine)
    crash_here(monkeypatch, engine, "_ledger_problem")
    with pytest.raises(Crash):
        engine.execute(view["workflow_id"])
    assert engine.get_workflow(view["workflow_id"])["state"] == "reconciling"
    engine.close()
    monkeypatch.undo()
    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    assert restarted.get_workflow(view["workflow_id"])["state"] == "completed" and len(svc.get_ledger()) == 3


def test_crash_before_payment_fails_safely_and_retry_pays_exactly_once(svc, store, monkeypatch):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    view = approved_workflow(engine)
    start = cash(svc)
    crash_here(monkeypatch, svc, "execute")
    with pytest.raises(Crash):
        engine.execute(view["workflow_id"])
    engine.close()
    monkeypatch.undo()
    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    failed = restarted.get_workflow(view["workflow_id"])
    assert failed["state"] == "failed" and failed["error"]["code"] == "execution_interrupted"
    assert svc.get_ledger() == [] and cash(svc) == start  # nothing is executed automatically
    replanned = restarted.retry(view["workflow_id"])  # the failure revoked the approval: re-plan, then approve again
    assert replanned["state"] == "awaiting_authorization" and svc.get_ledger() == []
    restarted.approve(view["workflow_id"], "alice")
    done = restarted.execute(view["workflow_id"])
    assert done["state"] == "completed" and len(svc.get_ledger()) == 3 and cash(svc) == start - 1_335_000
    assert_history_matches_audit(svc, restarted.get_workflow(view["workflow_id"]))


def test_event_interrupted_before_its_mutation_is_not_reapplied(svc, store, monkeypatch):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    start = cash(svc)
    crash_here(monkeypatch, svc, "receive_customer_payment")
    receipt = engine.submit_event(*EVENT)
    with pytest.raises(Crash):
        engine.process_pending()
    assert engine.get_event(receipt["event_id"])["status"] == "processing"
    engine.close()
    monkeypatch.undo()
    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    event = restarted.get_event(receipt["event_id"])
    assert event["status"] == "rejected" and event["reason"].startswith("interrupted")
    assert cash(svc) == start and restarted.list_workflows() == []  # outcome unknown, so never applied twice


def test_event_applied_but_workflow_not_created_is_resumed_without_reapplying(svc, store, monkeypatch):
    engine = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    start = cash(svc)
    crash_here(monkeypatch, engine, "_create_workflow")
    receipt = engine.submit_event(*EVENT)
    with pytest.raises(Crash):
        engine.process_pending()
    assert cash(svc) == start + 1_000 and engine.get_event(receipt["event_id"])["applied"] is True
    engine.close()
    monkeypatch.undo()
    restarted = WorkflowEngine(svc, RecordingAgent(), store_path=store)
    assert cash(svc) == start + 1_000  # the mutation was not applied a second time
    (view,) = restarted.list_workflows()
    assert view["state"] == "awaiting_authorization" and restarted.get_event(receipt["event_id"])["status"] == "processed"


def test_recovery_after_a_service_restart_replans_and_never_claims_payments(tmp_path, store):
    """A file-backed service re-seeds its financial DB on restart (audit is kept); the workflow store survives."""
    db = str(tmp_path / "cash.sqlite")
    service = make_service(tmp_path / "w1", db_path=db)
    engine = WorkflowEngine(service, RecordingAgent(), store_path=store)
    view = approved_workflow(engine)
    engine.close()
    service.close()
    service2 = make_service(tmp_path / "w2", db_path=db)
    restarted = WorkflowEngine(service2, RecordingAgent(), store_path=store)
    old = restarted.get_workflow(view["workflow_id"])
    assert old["state"] == "awaiting_authorization"  # unchanged by recovery
    with pytest.raises(ValidationError):
        restarted.execute(old["workflow_id"])  # the approval did not survive the service restart
    assert service2.get_ledger() == []
    fresh = restarted.retry(old["workflow_id"])
    assert fresh["state"] == "awaiting_authorization" and fresh["approval"] is None
