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


@pytest.fixture
def no_requirements_agent(monkeypatch):
    """An agent that finds nothing (e.g. an LLM failure): the engine cannot plan, so the workflow needs review."""
    from cashpilot.contracts import AgentResult

    class Empty:
        def run(self, tools, on_event=None):
            return AgentResult([], (), "replay", ("Missing evidence: the agent produced no requirements",))

    import wiring

    monkeypatch.setattr(wiring, "make_agent", lambda api_key=None, model=None: (Empty(), "agent"))


def test_invoice_without_document_is_held_for_review_inside_the_plan(ws):
    submit_preset(ws, "invoice_received", "Invoice without any document (missing evidence)")
    wf = workflows(ws)[-1]
    held = {r["invoice_id"]: r for r in wf["needs_review"]}
    assert "MISC-001" in held and held["MISC-001"]["code"] == "missing_evidence"
    assert "MISC-001" not in (wf["plan_summary"] or {}).get("payments", [])
    assert wf["state"] == "awaiting_authorization"  # other invoices stay payable; the held one is never paid or guessed
    go(ws, "Payments")
    shown = everything(ws)
    assert "Needs review" in shown and "MISC-001" in shown and "missing_evidence" in shown
    go(ws, "Overview")
    assert "MISC-001" in everything(ws)
    press(ws, "ws_to_payments")
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    assert "MISC-001" not in {r["invoice_id"] for r in ws.session_state.service.get_ledger()}


def test_workflow_without_requirements_needs_review_and_can_be_dismissed(ws, no_requirements_agent):
    submit_preset(ws, "obligation_detected", "Payroll run")
    wf = workflows(ws)[-1]
    assert wf["state"] == "needs_review" and wf["reasons"]
    go(ws, "Payments")
    assert wf["reasons"][0] in everything(ws)
    assert not any(b.key in ("ws_approve", "ws_execute") and not b.disabled for b in ws.button)
    go(ws, "Overview")
    assert "needs review" in everything(ws).lower()
    go(ws, "Agent Activity")
    ws.radio(key=f"resolve_{wf['workflow_id']}").set_value("dismiss").run()
    press(ws, f"ws_resolve_{wf['workflow_id']}")
    assert [w for w in workflows(ws) if w["workflow_id"] == wf["workflow_id"]][0]["state"] == "rejected"
    assert not ws.session_state.service.get_ledger()


def test_unverified_document_invoice_is_never_in_pay_now(ws):
    submit_preset(ws, "invoice_received", "Facilities invoice with an unverified document")
    wf = workflows(ws)[-1]
    selected = set((wf.get("plan_summary") or {}).get("payments", []))
    assert "FAC-001" not in selected
    go(ws, "Documents")
    assert "facilities_notice.md" in everything(ws)
    assert "unverified" in everything(ws).lower()


def test_evidence_conflict_blocks_the_invoice_everywhere(ws):
    submit_preset(ws, "evidence_conflict_detected")
    assert not ws.error
    service = ws.session_state.service
    blocking = [f for f in service.document_findings() if f["severity"] == "blocking"]
    assert blocking and {f["invoice_id"] for f in blocking} == {"CLOUD-001"}
    wf = workflows(ws)[-1]
    assert [r["invoice_id"] for r in wf["needs_review"]] == ["CLOUD-001"]
    go(ws, "Documents")
    shown = everything(ws)
    assert "conflicting_notice.md" in shown and "blocking: conflicting_trusted_documents" in shown
    go(ws, "Payments")
    shown = everything(ws)
    assert "Needs review" in shown and "Held out of the plan" in shown
    assert str(service.state_fingerprint())[:16] in shown
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    assert "CLOUD-001" not in {r["invoice_id"] for r in service.get_ledger()}
    go(ws, "Trust Center")
    assert "conflicting_trusted_documents" in everything(ws)


def test_contract_update_creates_a_new_document_version(ws):
    docs = ws.session_state.service.list_documents()
    submit_preset(ws, "contract_updated")
    versions = ws.session_state.service.list_document_versions(docs[0]["document_id"])
    assert [v["version"] for v in versions][-2:] == [1, 2]
    go(ws, "Documents")
    assert not ws.exception
    assert any("Version" in d.value.columns and 2 in set(d.value["Version"]) for d in ws.dataframe)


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
    assert "Audit chain at replay time: verified" in texts(ws)


def test_evaluation_tabs_say_not_run_until_the_harness_writes_a_file(ws, monkeypatch):
    from treasury_support import quick_evals
    from helpers import load_eval_results

    calls = quick_evals(monkeypatch)
    go(ws, "Trust Center")
    assert "not run yet" in everything(ws)
    assert all(r["status"] == "not_run" for r in load_eval_results().values())
    assert ws.button(key="ws_eval_live").disabled  # no key, no acknowledgement
    press(ws, "ws_eval_engine")
    assert [c[0] for c in calls] == ["engine"]
    written = load_eval_results()["engine"]
    assert written["status"] == "completed" and written["mode"] == "engine"  # written by the real harness
    assert "evaluation finished" in texts(ws)
    shown = everything(ws)
    assert written["generated_at"] in shown and str(written["git_commit"])[:10] in shown
    assert "Duplicate invoices" in shown


def _copy_repo_results(tmp_path):
    import shutil
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "eval_results"
    dest = tmp_path / "eval_results"
    dest.mkdir(parents=True, exist_ok=True)
    for f in src.glob("*.json"):
        shutil.copy(f, dest / f.name)
    return dest


def test_trust_center_renders_the_real_result_files(monkeypatch, tmp_path):
    import json

    dest = _copy_repo_results(tmp_path)
    assert {p.name for p in dest.glob("*.json")} >= {"engine.json", "replay.json"}
    at = open_workspace(monkeypatch, tmp_path)
    go(at, "Trust Center")
    shown = everything(at)
    frames = [d.value for d in at.dataframe]
    scenario_tables = [f for f in frames if {"Scenario", "Cases", "Why not fully passed"} <= set(f.columns)]
    assert len(scenario_tables) == 2  # engine, replay (live never ran)
    for mode, table in zip(("engine", "replay"), scenario_tables):
        data = json.loads((dest / f"{mode}.json").read_text())
        assert data["generated_at"] in shown and data["git_commit"][:10] in shown
        assert data["methodology"][:80] in shown
        assert data["limitations"][0][:60] in shown
        titles = [s["title"] for s in data["scenarios"]]
        assert list(table["Scenario"]) == titles
        by_title = dict(zip(table["Scenario"], table["Result"]))
        for s in data["scenarios"]:
            expected = {"passed": "Passed", "partial": "Partial", "not_applicable": "Not applicable", "failed": "FAILED"}[s["status"]]
            assert by_title[s["title"]] == expected, s["id"]
        if mode == "engine":
            partial = [s for s in data["scenarios"] if s["status"] == "partial"]
            assert partial
            text = "\n".join(table["Why not fully passed"])
            assert "missing capability: agent (engine mode runs none)" in text
    # strategy comparison and aggregate metrics come from the files, nulls are labelled
    engine = json.loads((dest / "engine.json").read_text())
    strategy = next(f for f in frames if "Strategy" in f.columns and "Constraint violations" in f.columns)  # engine tab first
    assert set(strategy["Strategy"]) >= {"cashpilot", "earliest due first", "fifo"}
    assert set(strategy["Constraint violations"]) == {"0/200"}
    metrics_table = next(f for f in frames if "Metric" in f.columns and "Basis" in f.columns)
    rows = {m: (r, b) for m, r, b in zip(metrics_table["Metric"], metrics_table["Result"], metrics_table["Basis"])}
    assert rows["decision replay match rate"] == ("100.0%", "37/37")
    assert rows["decision trace completeness"][0].startswith("not measured: no agent ran in this mode")
    assert rows["estimated cost usd"][0] == "not measured: no LLM calls in this mode"
    assert engine["aggregate"]["decision_trace_completeness"]["value"] is None


def test_replay_tab_measures_what_engine_mode_cannot(monkeypatch, tmp_path):
    _copy_repo_results(tmp_path)
    at = open_workspace(monkeypatch, tmp_path)
    go(at, "Trust Center")
    tables = [d.value for d in at.dataframe if "Metric" in d.value.columns]
    assert len(tables) == 2  # engine and replay (live was never run)
    replay = {m: (r, b) for m, r, b in zip(tables[1]["Metric"], tables[1]["Result"], tables[1]["Basis"])}
    assert replay["decision trace completeness"] == ("100.0%", "104/104")
    assert "live evaluation: not run yet" in everything(at).lower()


def test_evaluation_run_uses_a_spinner_message_and_only_the_harness_writes(ws, monkeypatch):
    from pathlib import Path
    from treasury_support import quick_evals

    quick_evals(monkeypatch)
    repo_files = sorted(p.name for p in (Path(__file__).resolve().parents[1] / "eval_results").glob("*.json"))
    before = {p: p.stat().st_mtime_ns for p in (Path(__file__).resolve().parents[1] / "eval_results").glob("*.json")}
    go(ws, "Trust Center")
    press(ws, "ws_eval_replay")
    assert ws.session_state.service is not None
    after = {p: p.stat().st_mtime_ns for p in (Path(__file__).resolve().parents[1] / "eval_results").glob("*.json")}
    assert before == after and sorted(p.name for p in after) == repo_files  # the committed results were not touched
    assert "replay evaluation finished" in texts(ws)


def test_evaluation_harness_unavailable_is_honest(ws, monkeypatch):
    import wiring

    monkeypatch.setattr(wiring, "eval_runner", lambda: None)
    go(ws, "Trust Center")
    assert ws.button(key="ws_eval_engine").disabled and ws.button(key="ws_eval_replay").disabled
    assert "cashpilot.evals" in everything(ws) and "not available in this build" in everything(ws)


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


def test_invalid_event_is_stored_as_rejected_with_its_reason(ws):
    go(ws, "Agent Activity")
    ws.selectbox(key="event_type").select("invoice_received").run()
    ws.text_input(key="ev_invoice_received_invoice_id").set_value("bad id!").run()
    ws.text_input(key="ev_invoice_received_vendor").set_value("Some vendor").run()
    ws.text_input(key="ev_invoice_received_amount").set_value("10.00").run()
    press(ws, "ws_submit_event")
    assert any("rejected" in e.value and "invoice_id has unsupported characters" in e.value for e in ws.error)
    assert not workflows(ws)
    (event,) = ws.session_state.workflow.list_events()
    assert event["status"] == "rejected" and "unsupported characters" in event["reason"]
    rows = [d.value for d in ws.dataframe]
    assert any("rejected" in set(r["Status"]) and "unsupported characters" in " ".join(r["Reason"]) for r in rows if "Status" in r)
    assert "workflow_event_rejected" in audit_types(ws)


def test_amount_must_be_positive_before_anything_is_submitted(ws):
    go(ws, "Agent Activity")
    ws.selectbox(key="event_type").select("obligation_detected").run()
    press(ws, "ws_submit_event")  # default amount is 0.00
    assert any("Cannot submit" in e.value for e in ws.error)
    assert not ws.session_state.workflow.list_events()


def test_verified_toggle_is_a_labelled_demo_control_off_by_default(ws):
    go(ws, "Agent Activity")
    ws.selectbox(key="event_type").select("invoice_received").run()
    ws.checkbox(key="ev_invoice_received_attach").check().run()
    box = ws.checkbox(key="ev_invoice_received_verified")
    assert box.value is False
    assert box.label == "Register as verified source — simulates a reviewed registry change; demo only"


def test_agent_failure_is_a_failed_workflow_that_can_be_retried(ws, monkeypatch):
    import wiring
    from cashpilot.agent import ReplayAgent

    class Flaky(ReplayAgent):
        calls = 0

        def run(self, tools, on_event=None, context=None):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise RuntimeError("model timed out")
            return super().run(tools, on_event, context)

    monkeypatch.setattr(wiring, "make_agent", lambda api_key=None, model=None: (Flaky(), "agent"))
    submit_preset(ws, "obligation_detected", "Payroll run")
    wf = workflows(ws)[-1]
    assert wf["state"] == "failed" and wf["error"]
    go(ws, "Agent Activity")
    assert "model timed out" in everything(ws)
    press(ws, f"ws_retry_{wf['workflow_id']}")
    assert [w for w in workflows(ws) if w["workflow_id"] == wf["workflow_id"]][0]["state"] == "awaiting_authorization"
    assert not ws.session_state.service.get_ledger()


def test_failed_execution_event_marks_the_workflow_failed_and_starts_a_fresh_one(ws):
    payroll_to_plan(ws)
    press(ws, "ws_approve")
    press(ws, "ws_execute")
    first = workflows(ws)[0]["workflow_id"]
    submit_preset(ws, "payment_execution_failed")
    states = {w["workflow_id"]: w for w in workflows(ws)}
    assert states[first]["state"] == "failed" and states[first]["error"]["code"] == "payment_execution_failed"
    assert any(w["state"] == "awaiting_authorization" for w in states.values())
    go(ws, "Overview")
    assert "failed" in everything(ws).lower()


def test_proceed_excluding_with_nothing_left_to_plan_stays_in_review_and_says_so(ws, no_requirements_agent):
    submit_preset(ws, "obligation_detected", "Payroll run")
    wf = workflows(ws)[-1]
    go(ws, "Agent Activity")
    ws.radio(key=f"resolve_{wf['workflow_id']}").set_value("proceed_excluding").run()
    press(ws, f"ws_resolve_{wf['workflow_id']}")
    after = [w for w in workflows(ws) if w["workflow_id"] == wf["workflow_id"]][0]
    assert after["state"] == "needs_review" and len(after["history"]) > len(wf["history"])
    assert any("still needs review" in w.value for w in ws.warning)
    assert "workflow_review_resolved" in audit_types(ws)
    assert not ws.session_state.service.get_ledger()


def test_workflow_rejections_are_readable_messages():
    from helpers import friendly_workflow_error

    text = friendly_workflow_error("Execution", "plan_stale: financial state changed since the plan was created; retry to replan")
    assert text.startswith("Execution blocked (plan_stale)") and "Nothing was paid" in text
    text = friendly_workflow_error("Execution", "execution failed (reserve_breach): protected cash")
    assert "reserve" in text and "Nothing was paid" in text
    assert "approval" in friendly_workflow_error("Execution", "approval_required: no approval").lower()
    assert "Traceback" not in friendly_workflow_error("X", "something odd")


def test_trust_center_lists_what_the_agent_flagged_from_the_audit_trail(ws):
    payroll_to_plan(ws)
    recorded = [w for e in ws.session_state.service.audit_events() if e["event_type"] == "agent_completed"
                for w in e["outputs"]["warnings"] if w.startswith(("Quarantined", "Ignored instruction-like"))]
    assert recorded  # the seed data contains the unverified vendor notice with instruction-like text
    go(ws, "Trust Center")
    table = next(d.value for d in ws.dataframe if {"Audit seq", "Kind", "Message"} <= set(d.value.columns))
    assert set(table["Message"]) == set(recorded)
    assert {"Quarantined", "Ignored instruction-like"} <= set(table["Kind"])
    assert "vendor_notice.md" in " ".join(table["Message"])
    findings = next(d.value for d in ws.dataframe if {"code", "severity", "document_id"} <= set(d.value.columns))
    assert {f["code"] for f in ws.session_state.service.document_findings()} == set(findings["code"])
