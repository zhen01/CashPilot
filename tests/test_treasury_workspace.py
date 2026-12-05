"""Acceptance test for the alternative treasury UI; requires the app extra."""
from pathlib import Path
from streamlit.testing.v1 import AppTest

# Existing test helper puts app/ on sys.path for imported UI modules.
from test_app_support import click, apply_scenario, metrics, texts

APP = Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py"

def navigate(at, page):
    at.sidebar.radio(key="workspace_page").set_value(page).run()
    assert not at.exception

def test_treasury_workspace_navigation_and_payment(monkeypatch):
    monkeypatch.delenv("CASHPILOT_FORCE_STUBS", raising=False)
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    assert not at.exception
    assert at.session_state.service_backend == "engine"
    assert metrics(at)["Cash balance"] == "$25,000.00"
    apply_scenario(at, "payroll_run")
    assert metrics(at)["Available to pay"] == "$11,000.00"
    navigate(at, "Agent Activity")
    click(at, "run_agent")
    navigate(at, "Payments")
    click(at, "create_plan")
    assert metrics(at)["Total to pay"] == "$10,500.00"
    assert at.button(key="execute").disabled
    click(at, "approve")
    click(at, "execute")
    assert not at.exception
    navigate(at, "Overview")
    assert metrics(at)["Cash balance"] == "$14,500.00"


def test_event_replans_and_requires_fresh_approval(monkeypatch):
    monkeypatch.delenv("CASHPILOT_FORCE_STUBS", raising=False)
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    click(at, "ws_investigate")
    old = at.session_state.plan
    assert old["total_cents"] == 1_335_000
    navigate(at, "Payments")
    click(at, "approve")
    assert not at.button(key="execute").disabled
    apply_scenario(at, "payroll_run")
    replacement = at.session_state.plan
    assert replacement["total_cents"] == 1_050_000
    assert replacement["plan_id"] != old["plan_id"]
    assert at.button(key="execute").disabled
    assert at.session_state.event_review["previous"]["plan_id"] == old["plan_id"]
    assert any("Latest financial event" in h.value for h in at.subheader)
    assert "SOFT-001" in texts(at)
    svc = at.session_state.service
    assert svc.get_ledger() == []
    events = svc.audit_events(at.session_state.run_id)
    assert events[0]["inputs"]["trigger"] == "event:payroll_run"
    comparison = next(e for e in events if e["event_type"] == "replan_completed")
    assert comparison["inputs"]["previous_plan_id"] == old["plan_id"]
    assert {"invoice_id": "SOFT-001", "before_cents": 285_000, "after_cents": 0} in comparison["outputs"]["payment_changes"]
    # Re-rendering or receiving a no-op event must not invoke the agent again.
    run_id = at.session_state.run_id
    apply_scenario(at, "payroll_run")
    assert at.session_state.run_id == run_id and at.session_state.plan["plan_id"] == replacement["plan_id"]
    click(at, "approve")
    click(at, "execute")
    for pid in (1, 2):
        passport = svc.decision_passport(pid)
        assert passport["complete"] and passport["integrity"]["ok"]
        assert passport["recorded"]["trigger"]["inputs"]["trigger"] == "event:payroll_run"
        assert passport["recorded"]["financial_event"]["inputs"]["name"] == "payroll_run"
        assert passport["recorded"]["replan"]["inputs"]["previous_plan_id"] == old["plan_id"]
    navigate(at, "Trust Center")
    assert len([e for e in at.expander if e.label.startswith("Decision passport")]) == 2
    click(at, "verify_audit")
    assert at.session_state.audit_verify["ok"]
    navigate(at, "Trust Center")
    assert metrics(at)["Recorded payments"] == "2"
    navigate(at, "Documents")
    navigate(at, "Settings")
    navigate(at, "Overview")
    assert metrics(at)["Cash balance"] == "$14,500.00"
