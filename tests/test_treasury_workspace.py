"""Acceptance test for the alternative treasury UI; requires the app extra."""
from pathlib import Path
from streamlit.testing.v1 import AppTest

# Existing test helper puts app/ on sys.path for imported UI modules.
from test_app_support import click, apply_scenario, metrics

APP = Path(__file__).resolve().parents[1] / "app" / "treasury_workspace.py"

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
    navigate(at, "Trust Center")
    assert metrics(at)["Recorded payments"] == "2"
    navigate(at, "Documents")
    navigate(at, "Settings")
    navigate(at, "Overview")
    assert metrics(at)["Cash balance"] == "$14,500.00"
