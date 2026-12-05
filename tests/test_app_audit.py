"""Decision Passport UI against the REAL CashPilotService audit implementation.

The only test doubles are the ones the real service cannot produce on its own (a decision_passport that
reports a missing item, an agent that leaks a key). AppTest drives the script in-process; it is not a browser.
"""

from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from test_app_support import click, everything, frames, metrics, new_app, texts  # noqa: I001

import wiring  # noqa: E402
from cashpilot.contracts import AgentResult, Auditable, TraceEvent  # noqa: E402
from cashpilot.engine import DATA_DIR, ValidationError  # noqa: E402
from cashpilot.service import CashPilotService  # noqa: E402

KEY = "sk-test-SECRET123"


@pytest.fixture
def app(monkeypatch):
    a = new_app(monkeypatch, "real")
    assert a.session_state.service_backend == "engine" and isinstance(a.session_state.service, Auditable)
    return a


def svc_of(app):
    return app.session_state.service


def demo_path(app):
    click(app, "run_agent")
    click(app, "create_plan")
    click(app, "approve")
    click(app, "execute")
    return app


def passport_labels(app):
    return [e.label for e in app.expander if e.label.startswith("Decision passport")]


def tamper(service, seq: int = 3) -> None:
    """Edit one stored record directly in the audit SQLite store (what a malicious file editor would do)."""
    db = service._audit._db
    payload = db.execute("SELECT payload FROM audit WHERE seq=?", (seq,)).fetchone()[0]
    assert '"status":"ok"' in payload
    db.execute("UPDATE audit SET payload=? WHERE seq=?", (payload.replace('"status":"ok"', '"status":"hacked"', 1), seq))


# --- wiring ---------------------------------------------------------------------------------
def test_wiring_requests_approval_enforcement():
    svc, backend = wiring.make_service()
    assert backend == "engine" and svc._require_approval is True


def test_wiring_keeps_old_constructor_without_the_parameter(monkeypatch):
    class Old:
        def __init__(self):
            pass

    monkeypatch.setattr("cashpilot.service.CashPilotService", Old)
    svc, backend = wiring.make_service()
    assert backend == "engine" and isinstance(svc, Old)


# --- flow -----------------------------------------------------------------------------------
def test_run_uses_begin_run_recorded_tools_and_agent_result(app):
    click(app, "run_agent")
    events = svc_of(app).audit_events()
    kinds = [e["event_type"] for e in events]
    assert kinds[0] == "run_started" and events[0]["actor"] == app.session_state.identity
    assert "tool_call" in kinds and "tool_result" in kinds and "claim_decision" in kinds and kinds[-1] == "agent_completed"
    assert {e["run_id"] for e in events} == {app.session_state.run_id}
    click(app, "create_plan")
    last = svc_of(app).audit_events()[-1]
    assert last["event_type"] == "plan_created" and last["run_id"] == app.session_state.run_id
    assert not any(e["event_type"] == "thought" for e in svc_of(app).audit_events())


def test_approval_shows_who_and_when_and_is_recorded(app):
    click(app, "run_agent")
    click(app, "create_plan")
    click(app, "approve")
    identity = app.session_state.identity
    assert identity.startswith("demo-session:") and len(identity.split(":")[1]) == 8
    assert f"**Approved by** `{identity}` **at**" in texts(app) and "not authentication" in texts(app)
    approval = [e for e in svc_of(app).audit_events() if e["event_type"] == "plan_approved"][0]
    assert approval["approval"]["approver"] == identity
    assert approval["ts"] in texts(app)


def test_every_payment_has_a_complete_passport(app):
    demo_path(app)
    assert metrics(app)["Cash"] == "$11,650.00"
    labels = passport_labels(app)
    assert len(labels) == 3 and {"CLOUD-001", "LOG-001", "SOFT-001"} == {l.split(" · ")[1] for l in labels}
    svc = svc_of(app)
    for pid in (1, 2, 3):
        p = svc.decision_passport(pid)
        assert p["complete"] is True and p["missing"] == [] and p["integrity"]["ok"] is True
    body = texts(app) + everything(app)
    assert "complete" in body and "Missing from the record" not in body
    for title in ("1. Trigger", "2. Tool calls", "3. Documents and evidence", "4. Claims", "5. Optimizer",
                  "6. Why selected", "7. Policy checks", "8. Approval", "9. Sandbox execution", "10. Reconciliation"):
        assert title in body
    assert "Generated explanation (not a recorded event)" in body and "Recorded events" in body
    # hash prefixes of real events are shown (event id 8, record hash 12)
    execution = svc.decision_passport(1)["recorded"]["execution"]
    assert execution["record_hash"][:12] in body and execution["event_id"][:8] in body
    # document evidence with hash prefix and verbatim excerpt
    docs = svc.decision_passport(1)["recorded"]["documents"]
    assert docs[0]["sha256"][:12] in body and docs[0]["excerpt"] in body
    assert not app.exception


def test_generated_text_is_distinct_from_recorded_events(app):
    demo_path(app)
    generated = svc_of(app).decision_passport(1)["generated"]["explanation"]
    assert generated in everything(app)
    assert any(t.value == generated for t in app.text)  # plain text element, never HTML
    assert any("not a recorded event" in t.value for t in app.markdown)


def test_passport_error_is_a_readable_message(app, monkeypatch):
    demo_path(app)

    def boom(payment_id):
        raise ValidationError("unknown payment_id")

    monkeypatch.setattr(svc_of(app), "decision_passport", boom)
    app.run()
    assert not app.exception
    assert any("decision passport was rejected by the engine: unknown payment_id" in e.value.lower() for e in app.error)


def test_missing_items_are_shown(app, monkeypatch):
    demo_path(app)
    svc = svc_of(app)
    real = svc.decision_passport

    def without_approval(pid):
        p = real(pid)
        p["recorded"] = {**p["recorded"], "approval": None}
        return {**p, "complete": False, "missing": ["approval"]}

    monkeypatch.setattr(svc, "decision_passport", without_approval)
    app.run()
    body = texts(app) + everything(app)
    assert "incomplete" in body and "Not recorded." in body
    assert any("Missing from the record: approval" in w.value for w in app.warning)


def test_tampered_store_shows_in_passport_and_verify(app):
    demo_path(app)
    tamper(svc_of(app), 3)
    app.run()
    p = svc_of(app).decision_passport(1)
    assert p["complete"] is False and "integrity" in p["missing"]
    assert "Audit chain integrity: FAILED" in texts(app) and "incomplete" in everything(app)
    click(app, "verify_audit")
    errors = " ".join(e.value for e in app.error)
    assert "Audit verification FAILED at record #3" in errors and "may have been altered" in errors
    assert not app.exception


def test_verify_ok(app):
    demo_path(app)
    click(app, "verify_audit")
    ok = [s.value for s in app.success if "Audit chain verified" in s.value]
    assert ok and "Tamper-evident, not tamper-proof" in ok[0]
    n = len(svc_of(app).audit_events())
    assert f"{n} records" in ok[0]


def test_export_button_and_content(app):
    demo_path(app)
    assert "Export audit (JSON)" in everything(app)
    assert any("tamper-evident, not tamper-proof" in c.value for c in app.caption)
    data = json.loads(svc_of(app).export_audit())
    assert data["verification"]["ok"] is True and len(data["records"]) == len(svc_of(app).audit_events())


def test_approval_required_is_blocked_recorded_and_listed(app):
    click(app, "run_agent")
    click(app, "create_plan")
    # UI state out of sync with the service: the UI thinks it is approved, the service has no approval.
    app.session_state.approved_plan_id = app.session_state.plan["plan_id"]
    app.run()
    click(app, "execute")
    assert any("no recorded approval" in e.value for e in app.error)
    assert svc_of(app).get_ledger() == [] and metrics(app)["Cash"] == "$25,000.00"
    rejected = [e for e in svc_of(app).audit_events() if e["event_type"] == "execution_rejected"]
    assert len(rejected) == 1 and rejected[0]["error_code"] == "approval_required"
    assert "Rejected attempts (1)" in texts(app)
    table = [f for f in frames(app) if "Code" in f.columns][0]
    assert list(table["Code"]) == ["approval_required"] and "approval required" in table["Reason"][0]


def test_changed_evidence_blocks_execution_and_is_listed(monkeypatch, tmp_path):
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR, data)

    class CopiedData(CashPilotService):
        def __init__(self, *args, **kwargs):
            kwargs["data_dir"] = data
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("cashpilot.service.CashPilotService", CopiedData)
    app = new_app(monkeypatch, "real")
    click(app, "run_agent")
    click(app, "create_plan")
    click(app, "approve")
    doc = data / "documents" / "cloud_contract.md"
    doc.write_text(doc.read_text() + "\nAddendum: terms were edited after planning.\n")
    click(app, "execute")
    assert any("changed or went missing" in e.value for e in app.error)
    assert metrics(app)["Cash"] == "$25,000.00" and svc_of(app).get_ledger() == []
    rejected = [e for e in svc_of(app).audit_events() if e["event_type"] == "execution_rejected"]
    assert [e["error_code"] for e in rejected] == ["evidence_changed"]
    table = [f for f in frames(app) if "Code" in f.columns][0]
    assert list(table["Code"]) == ["evidence_changed"]
    # a missing document is also refused and recorded
    doc.unlink()
    app.session_state.approved_plan_id = app.session_state.plan["plan_id"]
    app.run()
    click(app, "execute")
    assert [e["error_code"] for e in svc_of(app).audit_events() if e["event_type"] == "execution_rejected"][-1] == "missing_evidence"
    assert not app.exception


def test_replan_and_scenario_flow_keeps_old_records(app):
    from test_app_support import apply_scenario

    apply_scenario(app, "payroll_run")
    demo_path(app)
    apply_scenario(app, "customer_receipt")
    click(app, "create_plan")
    click(app, "approve")
    click(app, "execute")
    assert metrics(app)["Cash"] == "$13,650.00"
    assert len(passport_labels(app)) == 4
    for pid in (1, 2, 3, 4):
        assert svc_of(app).decision_passport(pid)["complete"] is True
    plans = {e["plan_id"] for e in svc_of(app).audit_events() if e["event_type"] == "plan_created"}
    assert len(plans) == 2


def test_key_never_appears_in_any_audit_view(app, monkeypatch):
    class LeakyAgent:
        mode = "llm"

        def run(self, tools, on_event=None):
            from cashpilot.agent import ReplayAgent

            r = ReplayAgent().run(tools, on_event)
            warn = TraceEvent(0, "warning", f"provider said bad key {KEY}")
            if on_event:
                on_event(warn)
            return AgentResult(r.requirements, r.trace + (warn,), "llm", (f"provider said bad key {KEY}",))

    monkeypatch.setattr(wiring, "make_agent", lambda api_key=None, model=None: (LeakyAgent(), "agent"))
    monkeypatch.setattr(wiring, "byok_available", lambda: True)
    monkeypatch.setattr(wiring, "supported_models", lambda: ("gpt-4o-mini",))
    app.run()
    app.text_input(key="api_key_0").input(KEY).run()
    app.checkbox(key="ai_consent").check().run()
    demo_path(app)
    click(app, "verify_audit")
    blob = everything(app) + texts(app)
    assert KEY not in blob and "SECRET123" not in blob
    svc = svc_of(app)
    assert KEY not in svc.export_audit() and KEY not in repr(svc.audit_events())
    assert "[REDACTED]" in svc.export_audit()  # the store redacted it; the agent warning was recorded
    assert svc.decision_passport(1)["complete"] is True


def test_two_sessions_have_distinct_identities_and_audit_data(monkeypatch):
    a, b = new_app(monkeypatch, "real"), new_app(monkeypatch, "real")
    assert a.session_state.identity != b.session_state.identity
    demo_path(a)
    assert svc_of(b).audit_events() == [] and len(svc_of(a).audit_events()) > 10
    assert svc_of(a) is not svc_of(b)
    click(b, "verify_audit")
    assert any("0 records" in s.value for s in b.success)
    assert passport_labels(b) == [] and len(passport_labels(a)) == 3
    assert a.session_state.identity not in everything(b)


def test_reset_preserves_audit_and_new_epoch_passports_are_unavailable(app):
    demo_path(app)
    svc = svc_of(app)
    before = len(svc.audit_events())
    identity = app.session_state.identity
    click(app, "reset")
    assert app.session_state.identity == identity
    events = svc.audit_events()
    assert len(events) == before + 1 and events[-1]["event_type"] == "reset"
    assert metrics(app)["Cash"] == "$25,000.00" and passport_labels(app) == []
    with pytest.raises(ValidationError, match="unknown payment_id"):
        svc.decision_passport(1)  # an earlier epoch's payment: refused by the engine, not shown by the UI
    click(app, "verify_audit")
    assert any("Audit chain verified" in s.value for s in app.success)
    # the next epoch works from payment 1 again
    demo_path(app)
    assert svc.decision_passport(1)["complete"] is True and len(passport_labels(app)) == 3


def test_stub_backend_hides_audit_ui(monkeypatch):
    app = new_app(monkeypatch, "stub")
    demo_path(app)
    assert passport_labels(app) == []
    assert any("Audit trail unavailable" in c.value for c in app.caption)
    assert any("Decision passports are unavailable" in c.value for c in app.caption)
    assert "verify_audit" not in [b.key for b in app.button]
    assert "approve" in [b.key for b in app.button]
