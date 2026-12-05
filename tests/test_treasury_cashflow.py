"""Advisory cash-flow outlook on the Payments page, against the real service. AppTest is not a browser."""
from __future__ import annotations

import pytest

from test_app_support import everything, texts
from treasury_support import go, open_workspace, press, submit_preset, workflows

import cashflow_panel  # noqa: E402  (app/ is on sys.path via test_app_support)


@pytest.fixture
def ws(monkeypatch, tmp_path):
    return open_workspace(monkeypatch, tmp_path)


def recorded_requirements(at):
    wf = workflows(at)[-1]
    event = next(e for e in reversed(at.session_state.service.audit_events())
                 if e["event_type"] == "plan_created" and e["plan_id"] == wf["plan_id"])
    reqs, notes = cashflow_panel.requirements_from_plan_event(event)
    return reqs, notes


def chart_series(at):
    """Series drawn by the first line chart on the page: {legend name: [y values]} decoded from the chart's own data."""
    from streamlit import dataframe_util

    def walk(block):
        for child in block:
            proto = getattr(child, "proto", None)
            if type(child).__name__ == "UnknownElement" and type(proto).__name__ == "VegaLiteChart":
                yield proto
            if hasattr(child, "children"):
                yield from walk(child.children.values())

    proto = next(walk(at.main))
    frame = dataframe_util.convert_arrow_bytes_to_pandas_df(proto.datasets[0].data.data)
    return {name: list(g["value -- streamlit-generated"]) for name, g in frame.groupby("color -- streamlit-generated", sort=False)}


def dollars(cents):
    return f"${cents / 100:,.2f}"


def test_outlook_shows_service_numbers_and_is_labelled_advisory(ws):
    submit_preset(ws, "obligation_detected", "Payroll run")
    go(ws, "Payments")
    reqs, notes = recorded_requirements(ws)
    assert reqs and not notes
    plan = ws.session_state.service.cashflow_plan(reqs)
    compare = ws.session_state.service.cashflow_compare(reqs)
    rec = plan["recommended"]
    shown = everything(ws)
    assert "Seven-day cash-flow outlook" in shown and "never authorizes or executes a payment" in shown
    assert plan["label"] in shown and plan["disclaimer"] in shown and plan["uncertainty"] in shown
    frames = [d.value for d in ws.dataframe]
    schedule = next(f for f in frames if "Suggested pay date" in f.columns)
    assert dict(zip(schedule["Invoice"], schedule["Suggested pay date"])) == {r["invoice_id"]: r["date"] for r in rec["schedule"]}
    scen = next(f for f in frames if "Headroom over reserve" in f.columns)
    for row in scen.to_dict("records"):
        s = rec["scenarios"][row["Scenario"].lower()]
        assert row["Lowest balance"] == dollars(s["min_balance_cents"])
        assert row["Headroom over reserve"] == dollars(s["headroom_cents"])
        assert row["Within reserve"] == ("yes" if s["feasible"] else "NO")
    assert set(scen["Scenario"]) == {"Optimistic", "Base", "Stress"}
    daily = next(f for f in frames if list(f.columns) == ["Optimistic", "Base", "Stress"])
    assert list(daily["Stress"]) == [dollars(c) for c in rec["scenarios"]["stress"]["daily_balance_cents"]]
    strategies = next(f for f in frames if "Within reserve in every scenario" in f.columns)
    assert len(strategies) == len(compare["strategies"]) == 3
    benefit = next(f for f in frames if "Component" in f.columns)
    assert benefit["Amount"].iloc[-1] == dollars(rec["net_benefit_cents"])
    series = chart_series(ws)
    assert set(series) == {"Optimistic", "Base", "Stress", "Reserve floor"}
    assert series["Stress"] == [c / 100 for c in rec["scenarios"]["stress"]["daily_balance_cents"]]
    assert set(series["Reserve floor"]) == {plan["reserve_floor_cents"] / 100}


def test_single_period_plan_failing_the_stress_scenario_is_called_out(ws):
    submit_preset(ws, "obligation_detected", "Payroll run")
    go(ws, "Payments")
    reqs, _ = recorded_requirements(ws)
    ref = ws.session_state.service.cashflow_plan(reqs)["single_period_reference"]
    assert ref["feasible_in_all_scenarios"] is False and ref["violating_scenarios"] == ["stress"]
    assert any("breach the protected reserve in the stress scenario" in e.value for e in ws.error)
    shortfall = max(v["shortfall_cents"] for v in ref["violations"]["stress"])
    assert dollars(shortfall) in "\n".join(e.value for e in ws.error)
    assert "How the recommended schedule differs" in everything(ws)


def test_outlook_never_adds_a_way_to_pay(ws):
    submit_preset(ws, "obligation_detected", "Payroll run")
    go(ws, "Payments")
    keys = {b.key for b in ws.button}
    assert {"ws_approve", "ws_reject", "ws_execute"} <= keys
    assert ws.button(key="ws_execute").disabled
    assert not ws.session_state.service.get_ledger()
    press(ws, "ws_approve")
    assert not ws.session_state.service.get_ledger()  # approving is still separate from paying; the outlook paid nothing


def test_outlook_is_only_for_a_plan_still_awaiting_a_decision(ws):
    submit_preset(ws, "obligation_detected", "Payroll run")
    go(ws, "Payments")
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    assert not ws.warning or not any("could not be computed" in w.value for w in ws.warning)
    assert "shown only for a plan that is still awaiting a decision" in texts(ws)


def test_outlook_unavailable_without_cashflow_methods(ws, monkeypatch):
    from cashpilot.service import CashPilotService

    submit_preset(ws, "obligation_detected", "Payroll run")
    monkeypatch.delattr(CashPilotService, "cashflow_compare")
    go(ws, "Payments")
    assert "cash-flow outlook is not available in this build" in everything(ws)


def test_outlook_without_recorded_requirements_is_an_honest_empty_state():
    reqs, notes = cashflow_panel.requirements_from_plan_event(None)
    assert reqs == [] and notes == []
    reqs, notes = cashflow_panel.requirements_from_plan_event({"inputs": {"requirements": [{"invoice_id": "X-1"}]}})
    assert reqs == [] and "incomplete" in notes[0]


def test_held_invoices_are_excluded_from_the_outlook_not_scheduled(ws):
    submit_preset(ws, "evidence_conflict_detected")
    go(ws, "Payments")
    scheduled = {r for f in (d.value for d in ws.dataframe) if "Suggested pay date" in f.columns for r in f["Invoice"]}
    assert "CLOUD-001" not in scheduled
    assert not ws.exception
