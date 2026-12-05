"""Default workspace's research features, with real deterministic engine and replay agent."""
from pathlib import Path

from streamlit.testing.v1 import AppTest
from test_app_support import click, metrics, texts


APP = Path(__file__).resolve().parents[1] / 'app' / 'streamlit_app.py'


def test_lab_end_to_end_does_not_issue_payments_or_approval(monkeypatch):
    monkeypatch.delenv('CASHPILOT_FORCE_STUBS', raising=False)
    monkeypatch.setenv('CASHPILOT_TRACE_DELAY', '0')
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    at.sidebar.radio(key='workspace_page').set_value('Decision Lab').run()
    assert not at.exception
    click(at, 'lab_investigate')
    assert metrics(at)['CashPilot estimated avoided cost'] == '$15,350.00'
    assert metrics(at)['Value vs due-date first'] == '$0.00'
    assert 'ties the optimizer' in texts(at)
    assert metrics(at)['Valid citation coverage'] == '100.0%'
    at.selectbox(key='lab_force_invoice').select('MKT-001').run()
    assert not at.exception
    assert metrics(at)['Estimated opportunity cost of override'] == '$2,900.00'
    at.selectbox(key='lab_stress').select('Severe shortfall').run()
    assert not at.exception
    click(at, 'lab_eval')
    assert metrics(at)['End-to-end cases passed'] == '4/4'
    assert at.session_state.service.get_ledger() == []
    assert at.session_state.service.get_cash_position()['cash_cents'] == 2_500_000
    assert at.session_state.plan is None and at.session_state.approved_plan_id is None
    assert 'plan_created' not in {e['event_type'] for e in at.session_state.service.audit_events()}


def test_lab_preserves_existing_approved_plan(monkeypatch):
    monkeypatch.delenv('CASHPILOT_FORCE_STUBS', raising=False)
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    click(at, 'ws_investigate')
    at.sidebar.radio(key='workspace_page').set_value('Payments').run()
    click(at, 'approve')
    plan_id = at.session_state.approved_plan_id
    at.sidebar.radio(key='workspace_page').set_value('Decision Lab').run()
    assert not at.exception and at.session_state.approved_plan_id == plan_id
    assert at.session_state.plan['plan_id'] == plan_id
    assert not at.session_state.service.get_ledger()
