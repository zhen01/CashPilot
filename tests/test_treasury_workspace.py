"""Treasury workspace AppTests against the real service (Treasury/Workflow/evals use shims only where the real part is
absent, see treasury_support.install). AppTest is an in-process harness, not a browser."""
from __future__ import annotations

import json

import pytest

from test_app_support import banner_text, everything, metrics, texts
from treasury_support import PAGES, go, open_workspace, press, submit_preset, workflows


@pytest.fixture
def ws(monkeypatch, tmp_path):
    return open_workspace(monkeypatch, tmp_path)


def audit_types(at):
    return [e["event_type"] for e in at.session_state.service.audit_events()]


def wf_audit_prefix(at):
    return workflows(at)[0]["history"][-1]["audit_event_id"][:8]


def payroll_to_plan(at):
    submit_preset(at, "obligation_detected", "Payroll run")
    go(at, "Payments")
    return at


def test_six_pages_render_on_a_fresh_session(ws):
    assert ws.session_state.service_backend == "engine"
    for page in PAGES:
        go(ws, page)
        assert not ws.error, (page, [e.value for e in ws.error])
        assert not ws.exception


def test_overview_starts_with_real_books_and_no_invented_recommendation(ws):
    m = metrics(ws)
    pos = ws.session_state.service.get_cash_position()
    assert m["Cash balance"] == f"${pos['cash_cents'] / 100:,.2f}"
    assert not workflows(ws)
    assert "Submit a business event" in [b.label for b in ws.button]
    assert "No recommendation yet" in everything(ws)


def test_obligation_event_creates_plan_that_needs_exact_approval(ws):
    payroll_to_plan(ws)
    (wf,) = workflows(ws)
    assert wf["state"] == "awaiting_authorization"
    assert wf["plan_id"] in everything(ws)  # exact plan id shown beside the Approve button
    assert ws.button(key="ws_execute").disabled
    assert not ws.button(key="ws_approve").disabled
    assert "Pay now" in everything(ws) and "Deferred" in everything(ws)
    press(ws, "ws_approve")
    assert not ws.button(key="ws_execute").disabled
    assert workflows(ws)[0]["approval"]["approver"]
    assert ws.session_state.service.is_approval_valid(wf["plan_id"])


def test_execute_moves_cash_and_completes_workflow_with_records(ws):
    before = ws.session_state.service.get_cash_position()["cash_cents"]
    payroll_to_plan(ws)
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    (wf,) = workflows(ws)
    assert wf["state"] == "completed"
    ledger = ws.session_state.service.get_ledger()
    assert ledger
    after = ws.session_state.service.get_cash_position()["cash_cents"]
    assert after == before - sum(r["amount_cents"] for r in ledger)
    assert "approval is consumed" in texts(ws)
    assert "approval is no longer valid" not in texts(ws)
    go(ws, "Overview")
    assert metrics(ws)["Cash balance"] == f"${after / 100:,.2f}"
    assert all(h["audit_event_id"] for h in wf["history"])
    assert any(t.startswith("workflow") for t in audit_types(ws))


def test_duplicate_event_is_reported_and_creates_nothing(ws):
    submit_preset(ws, "obligation_detected", "Payroll run")
    count = len(workflows(ws))
    press(ws, "ws_submit_event")  # identical payload again
    assert len(workflows(ws)) == count
    assert "Duplicate event" in texts(ws)
    assert "workflow_event_duplicate" in audit_types(ws)


def test_later_event_supersedes_workflow_and_blocks_stale_execution(ws):
    payroll_to_plan(ws)
    press(ws, "ws_approve")
    first = workflows(ws)[0]
    submit_preset(ws, "customer_payment_received")
    ids = {w["workflow_id"]: w for w in workflows(ws)}
    old = ids[first["workflow_id"]]
    assert old["state"] == "superseded" and old["superseded_by"] in ids
    assert not ws.session_state.service.is_approval_valid(first["plan_id"])
    go(ws, "Payments")
    ws.selectbox(key="wf_picker").select(first["workflow_id"]).run()
    assert ws.button(key="ws_execute").disabled
    assert "approval_invalidated" in audit_types(ws)
    assert "superseded by a newer event" in texts(ws) and "approval for this plan was invalidated" in texts(ws)
    assert ws.button(key="ws_approve").disabled


def test_invoice_without_document_needs_review_and_can_be_dismissed(ws):
    submit_preset(ws, "invoice_received", "Invoice without any document (missing evidence)")
    wf = workflows(ws)[-1]
    assert wf["state"] == "needs_review"
    go(ws, "Agent Activity")
    assert any(b.key == f"ws_resolve_{wf['workflow_id']}" for b in ws.button)
    ws.radio(key=f"resolve_{wf['workflow_id']}").set_value("dismiss").run()
    press(ws, f"ws_resolve_{wf['workflow_id']}")
    assert [w for w in workflows(ws) if w["workflow_id"] == wf["workflow_id"]][0]["state"] != "needs_review"
    go(ws, "Overview")
    assert not ws.exception


def test_unverified_document_invoice_is_never_in_pay_now(ws):
    submit_preset(ws, "invoice_received", "Facilities invoice with an unverified document")
    wf = workflows(ws)[-1]
    selected = set((wf.get("plan_summary") or {}).get("payments", []))
    assert "FAC-001" not in selected
    go(ws, "Documents")
    assert "facilities_notice.md" in everything(ws)
    assert "unverified" in everything(ws).lower()


def test_evidence_conflict_shows_on_documents_page(ws):
    submit_preset(ws, "evidence_conflict_detected")
    assert not ws.error
    go(ws, "Documents")
    assert "conflicting_notice.md" in everything(ws)
    go(ws, "Trust Center")
    assert not ws.exception


def test_policy_change_event_changes_the_reserve_through_the_event_path(ws):
    before = ws.session_state.service.get_cash_position()["reserve_cents"]
    submit_preset(ws, "policy_changed")
    assert ws.session_state.service.get_cash_position()["reserve_cents"] == before + 100_000
    go(ws, "Settings")
    assert not ws.exception
    assert any(e["event_type"] == "policy_changed" for e in ws.session_state.workflow.list_events())


def test_settings_policy_form_submits_a_policy_changed_event(ws):
    go(ws, "Settings")
    before = ws.session_state.service.get_cash_position()["reserve_cents"]
    ws.text_input(key="ws_policy_reserve").set_value(f"{(before + 50_000) / 100:.2f}").run()
    press(ws, "ws_policy_apply")
    assert ws.session_state.service.get_cash_position()["reserve_cents"] == before + 50_000
    assert any(e["event_type"] == "policy_changed" for e in ws.session_state.workflow.list_events())
    assert "always" in texts(ws).lower() or "explicit approval" in everything(ws)


def test_trust_center_passport_verify_export_and_replay(ws):
    payroll_to_plan(ws)
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    go(ws, "Trust Center")
    assert metrics(ws)["Recorded payments"] == str(len(ws.session_state.service.get_ledger()))
    assert any("Decision passport" in e.label for e in ws.expander)
    assert "Recorded" in everything(ws) or "recorded" in everything(ws)
    press(ws, "ws_replay")
    assert ws.session_state.replay_result["matches"] is True
    assert "Replay matches" in texts(ws)


def test_evaluation_results_are_not_run_until_the_harness_writes_them(ws):
    go(ws, "Trust Center")
    assert "not run yet" in texts(ws)
    assert ws.button(key="ws_eval_live").disabled  # no key, no acknowledgement
    press(ws, "ws_eval_engine")
    assert not ws.exception
    from helpers import load_eval_results

    assert load_eval_results()["engine"].get("status") not in (None, "not_run")
    assert "evaluation ran" in texts(ws) or "evaluation was skipped" in texts(ws)


def test_agent_activity_shows_event_and_state_timelines_with_audit_ids(ws):
    payroll_to_plan(ws)
    go(ws, "Agent Activity")
    frames = [d.value for d in ws.dataframe]
    joined = "\n".join(f.to_csv() for f in frames)
    assert "Awaiting authorization" in joined
    assert wf_audit_prefix(ws) in joined
    assert "Offline replay" in everything(ws)


def test_workflow_engine_missing_is_an_honest_state(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest

    import treasury_support as ts
    import wiring

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CASHPILOT_FORCE_STUBS", raising=False)
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    ts.install(monkeypatch, tmp_path)
    monkeypatch.setattr(wiring, "make_workflow", lambda service, agent: (None, "no_workflow_module"))
    at = AppTest.from_file(ts.WS_FILE, default_timeout=90).run()
    assert not at.exception
    for page in ("Overview", "Payments", "Agent Activity"):
        go(at, page)
    assert "Workflow engine not available in this build" in texts(at)
    assert not [b for b in at.button if b.key in ("ws_submit_event", "ws_approve", "ws_execute")]
    for page in PAGES:
        go(at, page)
        assert not at.exception


def test_two_sessions_do_not_share_workflows_or_books(monkeypatch, tmp_path):
    a = open_workspace(monkeypatch, tmp_path)
    b = open_workspace(monkeypatch, tmp_path)
    payroll_to_plan(a)
    press(a, "ws_approve")
    press(a, "ws_execute")
    assert workflows(a) and not workflows(b)
    assert a.session_state.service.get_ledger() and not b.session_state.service.get_ledger()
    go(b, "Overview")
    assert metrics(b)["Cash balance"] == "$25,000.00"
    assert a.session_state.service is not b.session_state.service


def test_needs_review_workflow_lists_reasons_and_exceptions(ws):
    submit_preset(ws, "invoice_received", "Invoice without any document (missing evidence)")
    wf = workflows(ws)[-1]
    shown = everything(ws)
    assert wf["state"] == "needs_review" and wf["reasons"]
    assert wf["reasons"][0] in shown or "MISC-001" in shown
    go(ws, "Overview")
    assert "needs review" in everything(ws).lower()
    go(ws, "Payments")
    assert not any(b.key in ("ws_approve", "ws_execute") and not b.disabled for b in ws.button)


def test_passport_shows_workflow_transitions_for_workflow_payments(ws):
    payroll_to_plan(ws)
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    go(ws, "Trust Center")
    shown = everything(ws)
    assert "Workflow transitions" in shown and "Decision passport" in shown


def test_documents_page_lists_real_documents_and_versions(ws):
    go(ws, "Documents")
    docs = ws.session_state.service.list_documents()
    shown = everything(ws)
    assert docs and all(d["document_id"] in shown for d in docs)
    submit_preset(ws, "contract_updated")
    versions = ws.session_state.service.list_document_versions(docs[0]["document_id"])
    assert len(versions) >= 2
    go(ws, "Documents")
    assert not ws.exception


def test_settings_states_that_execution_always_needs_approval(ws):
    go(ws, "Settings")
    shown = everything(ws).lower()
    assert "explicit approval" in shown and "sandbox" in shown
