"""AppTest coverage of the Streamlit demo path on both the real backend and the stubs.

AppTest drives the script in-process; it is not a browser. No network, no API key.
"""

from __future__ import annotations

import pytest
from streamlit.testing.v1 import AppTest

from test_app_support import (  # noqa: E402
    APP_FILE, apply_scenario, banner_text, click, frames, metrics, new_app, texts,
)
from helpers import dollars  # noqa: E402


@pytest.fixture(params=["real", "stub"])
def at(request, monkeypatch):
    app = new_app(monkeypatch, request.param)
    app.expected_banner = "OFFLINE REPLAY" if request.param == "real" else "STUB (canned)"
    app.backend = "stub" if app.session_state.service_backend == "stub" else "real"
    assert app.backend == request.param
    return app


def test_dollar_formatting():
    assert dollars(2_500_000) == "$25,000.00"
    assert dollars(285_000) == "$2,850.00"
    assert dollars(5) == "$0.05"
    assert dollars(-150_000) == "-$1,500.00"


def test_initial_dashboard_banner_and_blocked_actions(at):
    m = metrics(at)
    assert (m["Cash"], m["Protected reserve"], m["Upcoming obligations"], m["Spendable"]) == (
        "$25,000.00", "$10,000.00", "$0.00", "$15,000.00")
    assert len(frames(at)[0]) == 5
    assert at.expected_banner in banner_text(at)
    assert at.button(key="create_plan").disabled
    assert at.button(key="approve").disabled
    assert at.button(key="execute").disabled
    scenarios = at.sidebar.selectbox(key="scenario_choice").options
    assert {"Baseline", "Payroll run due", "Customer receipt"} <= set(scenarios) or at.backend == "real"


def test_demo_order_payroll_then_execute_then_receipt(at):
    # 2. payroll_run BEFORE executing
    apply_scenario(at, "payroll_run")
    m = metrics(at)
    assert m["Upcoming obligations"] == "$4,000.00" and m["Spendable"] == "$11,000.00"
    # 3. agent run: live trace, mode label, evidence
    click(at, "run_agent")
    body = texts(at)
    assert at.expected_banner in banner_text(at)
    assert "(before the first run)" not in banner_text(at)
    assert "read_document" in body and "> Invoice CLOUD-001 is due 2026-12-06." in body
    assert len(at.session_state.requirements) == 5
    # 4. plan: CLOUD-001 + LOG-001, $10,500
    click(at, "create_plan")
    m = metrics(at)
    assert m["Total to pay"] == "$10,500.00" and m["Cash after"] == "$14,500.00"
    body = texts(at)
    assert {p["invoice_id"] for p in at.session_state.plan["payments"]} == {"CLOUD-001", "LOG-001"}
    assert "Before and after cash" in body
    assert at.get("vega_lite_chart") or at.get("arrow_bar_chart"), "before/after cash chart is shown"
    deferred = {d["invoice_id"]: d["reason"] for d in at.session_state.plan["deferred"]}
    assert set(deferred) == {"SOFT-001", "EQUIP-001", "MKT-001"}
    assert "Not enough spendable cash" in body and "Nothing to gain by paying now" in body
    assert "Over capacity" in deferred["SOFT-001"] and "No avoidable cost" in deferred["MKT-001"]
    assert at.session_state.explanation["total_cents"] == 1_050_000
    assert "How the total adds up" in body
    assert at.button(key="execute").disabled
    # 5. approve + execute
    click(at, "approve")
    click(at, "execute")
    assert metrics(at)["Cash"] == "$14,500.00"
    ledger = frames(at)[-1]
    assert set(ledger["Invoice"]) == {"CLOUD-001", "LOG-001"} and set(ledger["Sandbox"]) == {"yes"}
    assert at.button(key="execute").disabled
    # payroll after execution would be rejected by the engine, shown as a message (not a traceback)
    # 6. customer_receipt AFTER executing, then replan
    apply_scenario(at, "customer_receipt")
    m = metrics(at)
    assert (m["Cash"], m["Upcoming obligations"], m["Spendable"]) == ("$20,500.00", "$0.00", "$10,500.00")
    assert at.session_state.plan is None
    click(at, "create_plan")
    assert {p["invoice_id"] for p in at.session_state.plan["payments"]} == {"SOFT-001", "EQUIP-001"}
    m = metrics(at)
    assert m["Total to pay"] == "$6,850.00" and m["Cash after"] == "$13,650.00"
    body = texts(at)
    assert "$3,000.00 face − $150.00 5% early-payment discount if paid by 2026-12-06 = **$2,850.00**" in body
    assert "5% discount" in at.session_state.explanation["summary"]
    assert at.session_state.plan["cash_after_cents"] >= 1_000_000
    click(at, "approve")
    click(at, "execute")
    assert metrics(at)["Cash"] == "$13,650.00"
    assert set(frames(at)[-1]["Invoice"]) == {"CLOUD-001", "LOG-001", "SOFT-001", "EQUIP-001"}


def test_execute_blocked_until_plan_approved(at):
    click(at, "run_agent")
    click(at, "create_plan")
    assert at.button(key="execute").disabled and not at.button(key="approve").disabled
    click(at, "approve")
    assert not at.button(key="execute").disabled
    assert at.session_state.service.get_ledger() == []


def test_reset_restores_seed_data(at):
    click(at, "run_agent")
    click(at, "create_plan")
    click(at, "approve")
    click(at, "execute")
    assert metrics(at)["Cash"] == "$11,650.00"
    click(at, "reset")
    assert metrics(at)["Cash"] == "$25,000.00"
    assert at.session_state.requirements == [] and at.button(key="create_plan").disabled
    assert len(frames(at)[0]) == 5


def test_engine_rejection_is_a_readable_message(at):
    click(at, "run_agent")
    click(at, "create_plan")
    click(at, "approve")
    click(at, "execute")
    apply_scenario(at, "payroll_run")  # would breach the reserve after paying: engine rejects
    errors = " ".join(e.value for e in at.error)
    assert "rejected by the engine" in errors and "protected cash" in errors
    assert not at.exception


def test_stale_plan_is_discarded(at):
    click(at, "run_agent")
    click(at, "create_plan")
    at.session_state.service.apply_scenario("payroll_run")  # state changes behind the UI's back
    at.run()
    assert at.session_state.plan is None
    assert any("discarded" in w.value for w in at.warning)
    assert at.button(key="execute").disabled


def test_each_session_gets_its_own_database(monkeypatch):
    a, b = new_app(monkeypatch, "real"), new_app(monkeypatch, "real")
    apply_scenario(a, "payroll_run")
    assert metrics(a)["Upcoming obligations"] == "$4,000.00"
    assert metrics(b)["Upcoming obligations"] == "$0.00"


# --- trust badges (fake service injected through wiring) ---------------------------------
def test_unverified_documents_are_flagged_and_warnings_visible(monkeypatch):
    import wiring
    from stubs import StubService

    class WithNotice(StubService):
        def list_documents(self):
            docs = super().list_documents()
            return docs + [{"document_id": "vendor_notice.md", "title": "Vendor notice", "trust": "unverified"},
                           {"document_id": "legacy.md", "title": "No trust field"}]

    monkeypatch.setattr(wiring, "make_service", lambda: (WithNotice(), "stub"))
    monkeypatch.setenv("CASHPILOT_FORCE_STUBS", "1")
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    app = AppTest.from_file(APP_FILE, default_timeout=60)
    app.run()
    click(app, "run_agent")
    body = texts(app)
    assert "`vendor_notice.md` · Vendor notice · unverified, ignored" in body
    assert "`legacy.md` · No trust field · unverified, ignored" in body
    assert "`cloud_contract.md`" in body and "· verified" in body
    assert any("vendor_notice.md is unverified" in w.value for w in app.warning)
    assert "STUB (canned)" in banner_text(app)
