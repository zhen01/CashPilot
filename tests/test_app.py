"""AppTest coverage of the Streamlit demo path (stubs only, no network, no API key)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest
from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parents[1] / "app"
APP_FILE = str(APP / "streamlit_app.py")
sys.path.insert(0, str(APP))

from helpers import dollars  # noqa: E402


@pytest.fixture
def at(monkeypatch):
    monkeypatch.setenv("CASHPILOT_FORCE_STUBS", "1")
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    app = AppTest.from_file(APP_FILE, default_timeout=30)
    app.run()
    assert not app.exception
    return app


def click(app, key):
    app.button(key=key).click().run()
    assert not app.exception, [e.value for e in app.exception]
    return app


def texts(app):
    parts = [m.value for m in app.markdown] + [c.value for c in app.caption]
    parts += [m.value for m in app.success] + [m.value for m in app.error] + [m.value for m in app.warning] + [m.value for m in app.info]
    return "\n".join(parts)


def metrics(app):
    return {m.label: m.value for m in app.metric}


def frames(app):
    return [d.value for d in app.dataframe]


def test_dollar_formatting():
    assert dollars(2_500_000) == "$25,000.00"
    assert dollars(285_000) == "$2,850.00"
    assert dollars(5) == "$0.05"
    assert dollars(-150_000) == "-$1,500.00"


def test_initial_dashboard_shows_dollars_and_blocks_actions(at):
    m = metrics(at)
    assert m["Cash"] == "$25,000.00"
    assert m["Protected reserve"] == "$10,000.00"
    assert m["Upcoming obligations"] == "$0.00"
    assert m["Spendable"] == "$15,000.00"
    assert len(frames(at)[0]) == 5
    assert at.button(key="create_plan").disabled
    assert at.button(key="approve").disabled
    assert at.button(key="execute").disabled
    assert [o for o in at.sidebar.selectbox[0].options][0] == "Baseline"


def test_agent_run_shows_mode_trace_and_evidence(at):
    click(at, "run_agent")
    body = texts(at)
    assert "Agent mode: stub" in body
    assert "read_document" in body and "cloud_contract.md" in body
    assert "> Invoice CLOUD-001 is due 2026-12-06." in body
    assert not at.button(key="create_plan").disabled


def test_execute_blocked_until_plan_approved(at):
    click(at, "run_agent")
    click(at, "create_plan")
    assert at.button(key="execute").disabled
    assert not at.button(key="approve").disabled
    # Even a forged click cannot pay: the callback re-checks approval.
    at.session_state.approved_plan_id = None
    assert at.button(key="execute").disabled
    click(at, "approve")
    assert not at.button(key="execute").disabled
    assert at.session_state.service.get_ledger() == []


def test_full_demo_path(at):
    # investigate -> plan
    click(at, "run_agent")
    click(at, "create_plan")
    m = metrics(at)
    assert m["Total to pay"] == "$13,350.00"
    assert m["Cash after"] == "$11,650.00"
    assert m["Estimated avoided cost"] == "$15,350.00"
    payments, deferred = frames(at)[1], frames(at)[2]
    assert list(payments["Invoice"]) == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert list(payments[payments["Invoice"] == "SOFT-001"]["Discount"]) == ["$150.00"]
    assert set(deferred["Invoice"]) == {"MKT-001", "EQUIP-001"}
    assert all(deferred["Why not paid"].str.len() > 0)
    # approve -> execute
    click(at, "approve")
    click(at, "execute")
    assert metrics(at)["Cash"] == "$11,650.00"
    ledger = frames(at)[-1]
    assert list(ledger["Invoice"]) == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert set(ledger["Sandbox"]) == {"yes"}
    assert at.button(key="execute").disabled
    assert len(frames(at)[0]) == 2  # only MKT-001, EQUIP-001 outstanding
    # scenario -> replan (plan only covers still-outstanding invoices)
    at.sidebar.selectbox[0].select("payroll_1500").run()
    click(at, "apply_scenario")
    assert metrics(at)["Upcoming obligations"] == "$1,500.00"
    assert at.session_state.plan is None
    click(at, "create_plan")
    m = metrics(at)
    assert m["Total to pay"] == "$0.00"
    assert int(at.session_state.plan["cash_after_cents"]) >= 1_000_000 + 150_000
    deferred = frames(at)[-2]
    assert set(deferred["Invoice"]) == {"MKT-001", "EQUIP-001"}
    # nothing to pay: approve is possible but execute stays disabled
    click(at, "approve")
    assert at.button(key="execute").disabled
    assert len(at.session_state.service.get_ledger()) == 3


def test_scenario_changes_plan_and_second_execute(at):
    """Apply a scenario before paying: the plan changes, executes, then a second cycle runs."""
    at.sidebar.selectbox[0].select("tax_2000").run()
    click(at, "apply_scenario")
    assert metrics(at)["Spendable"] == "$13,000.00"
    click(at, "run_agent")
    click(at, "create_plan")
    payments, deferred = frames(at)[1], frames(at)[2]
    assert list(payments["Invoice"]) == ["CLOUD-001", "LOG-001"]
    assert "SOFT-001" in set(deferred["Invoice"])
    assert "Over capacity" in " ".join(deferred["Why not paid"])
    click(at, "approve")
    click(at, "execute")
    assert metrics(at)["Cash"] == "$14,500.00"
    # second cycle on the remaining invoices stays above reserve + obligations
    click(at, "run_agent")
    click(at, "create_plan")
    assert metrics(at)["Total to pay"] == "$0.00"
    pos = at.session_state.service.get_cash_position()
    assert pos["cash_cents"] >= pos["reserve_cents"] + pos["upcoming_obligation_cents"]


def test_reset_restores_seed_data(at):
    click(at, "run_agent")
    click(at, "create_plan")
    click(at, "approve")
    click(at, "execute")
    assert metrics(at)["Cash"] == "$11,650.00"
    click(at, "reset")
    assert metrics(at)["Cash"] == "$25,000.00"
    assert at.session_state.requirements == []
    assert at.button(key="create_plan").disabled
    assert len(frames(at)[0]) == 5


def test_engine_errors_are_readable_messages(at):
    # Obligation that cannot be protected after paying: the engine rejects it.
    click(at, "run_agent")
    click(at, "create_plan")
    click(at, "approve")
    click(at, "execute")
    at.sidebar.selectbox[0].select("tax_2000").run()
    click(at, "apply_scenario")
    errors = " ".join(e.value for e in at.error)
    assert "rejected by the engine" in errors and "protected cash" in errors
    assert not at.exception


def test_stale_plan_is_discarded(at):
    click(at, "run_agent")
    click(at, "create_plan")
    at.session_state.service.apply_scenario("payroll_1500")  # state changes behind the UI's back
    at.run()
    assert at.session_state.plan is None
    assert any("discarded" in w.value for w in at.warning)
    assert at.button(key="execute").disabled
