"""Decision Passport UI, tested against a fake Auditable (spec-shaped canned data) over the real service.

AppTest drives the script in-process; it is not a browser. Re-verify against the real Engine audit
implementation once it merges.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone

import pytest

from test_app_support import banner_text, click, everything, frames, metrics, new_app, texts  # noqa: I001

import wiring  # noqa: E402
from cashpilot.contracts import Auditable, AgentResult, TraceEvent  # noqa: E402
from cashpilot.engine import ValidationError  # noqa: E402
from cashpilot.service import CashPilotService  # noqa: E402

KEY = "sk-test-SECRET123"
GENESIS = "0" * 64


def _canon(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


class _Recorder:
    """Read-only tool wrapper that records calls (exactly the seven tools)."""

    def __init__(self, service, run_id):
        self._s, self._run = service, run_id

    def _call(self, tool, args, fn):
        call_id = uuid.uuid4().hex[:8]
        self._s._append("tool_call", run_id=self._run, tool=tool, inputs=args, call_id=call_id)
        out = fn()
        self._s._append("tool_result", run_id=self._run, tool=tool, call_id=call_id, outputs={"count": len(out) if hasattr(out, "__len__") else 1})
        return out

    def get_cash_position(self): return self._call("get_cash_position", {}, self._s.get_cash_position)
    def list_outstanding_invoices(self): return self._call("list_outstanding_invoices", {}, self._s.list_outstanding_invoices)
    def get_payment_policy(self): return self._call("get_payment_policy", {}, self._s.get_payment_policy)
    def list_documents(self): return self._call("list_documents", {}, self._s.list_documents)
    def read_document(self, document_id): return self._call("read_document", {"document_id": document_id}, lambda: self._s.read_document(document_id))
    def search_documents(self, query): return self._call("search_documents", {"query": query}, lambda: self._s.search_documents(query))
    def get_ledger(self): return self._call("get_ledger", {}, self._s.get_ledger)


class FakeAuditService(CashPilotService):
    """Real service plus canned, spec-shaped audit behaviour. Test hooks: hide, change_evidence, leak_warning."""

    def __init__(self, *args, require_approval: bool = False, **kwargs):
        self.require_approval = require_approval
        self._events: list[dict] = []
        self._approved: set[str] = set()
        self._plan_run: dict[str, str] = {}
        self._plan_view: dict[str, dict] = {}
        self._plan_summary: dict[str, str] = {}
        self.hide: set[str] = set()
        self.change_evidence = False
        self.leak_warning: str | None = None
        super().__init__(*args, **kwargs)

    # --- chain ---
    def _append(self, event_type, run_id=None, **fields) -> dict:
        prev = self._events[-1]["record_hash"] if self._events else GENESIS
        record = {"seq": len(self._events) + 1, "event_id": str(uuid.uuid4()), "run_id": run_id, "parent_event_id": None,
                  "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event_type": event_type,
                  "actor": "demo-session", "component": "fake", "epoch": 0, "call_id": None, "tool": None,
                  "inputs": {}, "outputs": {}, "source_document_id": None, "source_document_version": None,
                  "source_document_sha256": None, "evidence_refs": [], "plan_id": None, "transaction_id": None,
                  "policy_version": "v1", "validation": None, "approval": None, "status": "ok", "error_code": None,
                  "prev_hash": prev}
        record.update(fields)
        record["record_hash"] = hashlib.sha256(_canon(record).encode()).hexdigest()
        self._events.append(record)
        return record

    def verify_audit(self) -> dict:
        prev = GENESIS
        for e in self._events:
            body = {k: v for k, v in e.items() if k != "record_hash"}
            if e["prev_hash"] != prev or hashlib.sha256(_canon(body).encode()).hexdigest() != e["record_hash"]:
                return {"ok": False, "checked": e["seq"] - 1, "head_hash": prev, "first_bad_seq": e["seq"],
                        "reason": "record hash mismatch"}
            prev = e["record_hash"]
        return {"ok": True, "checked": len(self._events), "head_hash": prev, "first_bad_seq": None, "reason": None}

    # --- Auditable ---
    def begin_run(self, trigger="manual", actor="demo-session"):
        run_id = uuid.uuid4().hex
        self._append("run_started", run_id=run_id, actor=actor, inputs={"trigger": trigger})
        return run_id

    def tools_for_run(self, run_id):
        return _Recorder(self, run_id)

    def record_agent_result(self, run_id, result):
        warnings = list(result.warnings) + ([self.leak_warning] if self.leak_warning else [])
        self._append("agent_completed", run_id=run_id, outputs={"mode": result.mode, "requirements": len(result.requirements),
                                                                "warnings": warnings})
        for r in result.requirements:
            self._append("claim_decision", run_id=run_id, source_document_id=r.document_id,
                         source_document_sha256="ab" * 32, source_document_version="abababababab",
                         evidence_refs=[{"document_id": r.document_id, "sha256": "ab" * 32, "excerpt": r.evidence}],
                         outputs={"invoice_id": r.invoice_id, "decision": "accepted", "trust": "verified",
                                  "reason": self.leak_warning or "verified source"})

    def plan(self, requirements, run_id=None):
        view = super().plan(requirements)
        pid = view["plan_id"]
        self._plan_run[pid], self._plan_view[pid] = run_id or self.begin_run("implicit"), view
        self._plan_summary[pid] = super().explain_plan(pid)["summary"]
        self._append("plan_created", run_id=self._plan_run[pid], plan_id=pid,
                     outputs={"objective": "maximize avoided cost", "constraints": ["reserve", "obligations"],
                              "candidates": [{"invoice_id": p["invoice_id"], "amount_cents": p["amount_cents"]} for p in view["payments"]],
                              "selected": [p["invoice_id"] for p in view["payments"]],
                              "deferred": view["deferred"]},
                     validation={"checks": [{"name": "reserve_protected", "passed": True, "detail": "ok"}], "passed": True})
        return view

    def approve(self, plan_id, approver):
        if not isinstance(approver, str) or not approver:
            raise ValidationError("approver required")
        e = self._append("plan_approved", run_id=self._plan_run.get(plan_id), plan_id=plan_id, actor=approver,
                         approval={"approver": approver, "method": "ui-button", "plan_id": plan_id, "ts": "now"})
        self._approved.add(plan_id)
        return {"plan_id": plan_id, "approver": approver, "ts": e["ts"], "event_id": e["event_id"]}

    def execute(self, plan_id, run_key):
        run = self._plan_run.get(plan_id)
        if self.require_approval and plan_id not in self._approved:
            self._append("execution_rejected", run_id=run, plan_id=plan_id, status="rejected", error_code="approval_required",
                         outputs={"reason": "approval required"})
            raise ValidationError("approval required")
        if self.change_evidence:
            self._append("execution_rejected", run_id=run, plan_id=plan_id, status="rejected", error_code="evidence_changed",
                         outputs={"reason": "source document changed since planning"})
            raise ValidationError("source document evidence changed since planning")
        before = len(self.get_ledger())
        result = super().execute(plan_id, run_key)
        if result["replayed"]:
            self._append("execution_replayed", run_id=run, plan_id=plan_id)
            return result
        for n, row in enumerate(result["payments"], start=before + 1):
            self._append("payment_executed", run_id=run, plan_id=plan_id, transaction_id=n,
                         outputs={"invoice_id": row["invoice_id"], "amount_cents": row["amount_cents"],
                                  "balance_after_cents": row["balance_after_cents"], "sandbox": row["sandbox"]})
        self._append("reconciliation", run_id=run, plan_id=plan_id, outputs={"passed": True},
                     validation={"checks": [{"name": "ledger_sum_equals_cash_delta", "passed": True, "detail": "ok"}], "passed": True})
        return result

    def audit_events(self, run_id=None):
        return [dict(e) for e in self._events if run_id is None or e["run_id"] == run_id]

    def export_audit(self):
        return json.dumps({"records": self._events, "verification": self.verify_audit()}, sort_keys=True)

    def decision_passport(self, payment_id):
        pay = next((e for e in self._events if e["event_type"] == "payment_executed" and e["transaction_id"] == payment_id), None)
        if pay is None:
            raise ValidationError("unknown payment")
        run, pid = pay["run_id"], pay["plan_id"]
        by = lambda *types: [e for e in self._events if e["event_type"] in types and (e["run_id"] == run or e["plan_id"] == pid)]  # noqa: E731
        plan_event = next(iter(by("plan_created")), None)
        recorded = {
            "trigger": next(iter(by("run_started")), None),
            "tool_calls": by("tool_call", "tool_result", "tool_error"),
            "documents": [e for e in by("claim_decision")],
            "claims": by("claim_decision"),
            "optimizer": plan_event,
            "policy_checks": plan_event and plan_event["validation"],
            "approval": next(iter(by("plan_approved")), None),
            "execution": pay,
            "reconciliation": next(iter(by("reconciliation")), None),
        }
        missing = [k for k in self.hide if k in recorded] + [k for k, v in recorded.items() if not v and k not in self.hide]
        for k in self.hide:
            recorded[k] = None
        return {"payment_id": payment_id, "invoice_id": pay["outputs"]["invoice_id"], "run_id": run, "plan_id": pid,
                "recorded": recorded,
                "generated": {"explanation": self._plan_summary.get(pid, ""),
                              "note": "Generated explanation, not a recorded event."},
                "integrity": self.verify_audit(), "complete": not missing, "missing": sorted(set(missing))}


@pytest.fixture
def audited(monkeypatch):
    monkeypatch.setattr("cashpilot.service.CashPilotService", FakeAuditService)
    app = new_app(monkeypatch, "real")
    assert isinstance(app.session_state.service, Auditable)
    return app


def demo_path(app):
    click(app, "run_agent")
    click(app, "create_plan")
    click(app, "approve")
    click(app, "execute")
    return app


def expander_labels(app):
    return [e.label for e in app.expander]


def test_wiring_requests_approval_when_supported(monkeypatch):
    monkeypatch.setattr("cashpilot.service.CashPilotService", FakeAuditService)
    svc, backend = wiring.make_service()
    assert backend == "engine" and svc.require_approval is True


def test_wiring_keeps_old_constructor_without_the_parameter(monkeypatch):
    svc, backend = wiring.make_service()  # the in-tree service may or may not accept require_approval
    assert backend == "engine" and isinstance(svc, CashPilotService)


def test_run_uses_begin_run_recorded_tools_and_agent_result(audited):
    click(audited, "run_agent")
    kinds = [e["event_type"] for e in audited.session_state.service.audit_events()]
    assert kinds[0] == "run_started" and "tool_call" in kinds and "agent_completed" in kinds and "claim_decision" in kinds
    assert audited.session_state.run_id
    click(audited, "create_plan")
    events = audited.session_state.service.audit_events()
    assert events[-1]["event_type"] == "plan_created" and events[-1]["run_id"] == audited.session_state.run_id


def test_full_demo_path_has_passport_per_payment(audited):
    app = demo_path(audited)
    assert metrics(app)["Cash"] == "$11,650.00"
    passports = [l for l in expander_labels(app) if l.startswith("Decision passport")]
    assert len(passports) == 3
    body = texts(app) + everything(app)
    assert "complete" in body
    assert "Generated explanation (not a recorded event)" in body
    assert "Recorded events" in body
    for title in ("1. Trigger", "2. Tool calls", "3. Documents and evidence", "4. Claims", "5. Optimizer",
                  "7. Policy checks", "8. Approval", "9. Sandbox execution", "10. Reconciliation"):
        assert title in body
    assert "event " in body and "hash " in body and "seq " in body
    assert "Approved by" not in texts(app)  # the plan was executed, so the approval banner is gone


def test_approval_shows_who_and_when(audited):
    click(audited, "run_agent")
    click(audited, "create_plan")
    click(audited, "approve")
    identity = audited.session_state.identity
    assert identity.startswith("demo-session:") and len(identity.split(":")[1]) == 8
    assert f"**Approved by** `{identity}` **at**" in texts(audited)
    assert "not authentication" in texts(audited)
    approvals = [e for e in audited.session_state.service.audit_events() if e["event_type"] == "plan_approved"]
    assert approvals[0]["approval"]["approver"] == identity


def test_missing_items_are_shown(audited):
    audited.session_state.service.hide = {"approval", "reconciliation"}
    demo_path(audited)
    body = texts(audited) + everything(audited)
    assert "incomplete" in body
    assert any("Missing from the record: approval, reconciliation" in w.value for w in audited.warning)
    assert "Not recorded." in body


def test_verify_ok_and_fail(audited):
    demo_path(audited)
    click(audited, "verify_audit")
    assert any("Audit chain verified" in s.value and "not tamper-proof" in s.value for s in audited.success)
    audited.session_state.service._events[2]["inputs"] = {"tampered": True}
    click(audited, "verify_audit")
    errors = " ".join(e.value for e in audited.error)
    assert "Audit verification FAILED at record #3" in errors
    assert not audited.exception


def test_export_button_and_wording(audited):
    demo_path(audited)
    assert any("tamper-evident, not tamper-proof" in c.value for c in audited.caption)
    assert "export_audit" in everything(audited) or "Export audit (JSON)" in everything(audited)


def test_approval_required_message_and_rejected_list(audited):
    click(audited, "run_agent")
    click(audited, "create_plan")
    # UI state out of sync with the service: the UI thinks it is approved, the service has no approval.
    audited.session_state.approved_plan_id = audited.session_state.plan["plan_id"]
    audited.run()
    click(audited, "execute")
    assert any("no recorded approval" in e.value for e in audited.error)
    assert not audited.exception
    assert audited.session_state.service.get_ledger() == []
    assert "Rejected attempts (1)" in texts(audited)
    rejected = [f for f in frames(audited) if "Code" in f.columns][0]
    assert list(rejected["Code"]) == ["approval_required"]


def test_changed_evidence_message(audited):
    click(audited, "run_agent")
    click(audited, "create_plan")
    click(audited, "approve")
    audited.session_state.service.change_evidence = True
    click(audited, "execute")
    assert any("changed or went missing" in e.value for e in audited.error)
    assert metrics(audited)["Cash"] == "$25,000.00"
    assert "evidence_changed" in str([f.to_dict() for f in frames(audited) if "Code" in f.columns])


def test_key_never_appears_in_any_audit_view(monkeypatch, audited):
    import wiring as w

    svc = audited.session_state.service
    svc.leak_warning = f"provider rejected key {KEY}"  # a leaky store; the UI must still redact

    class LeakyAgent:
        mode = "llm"

        def run(self, tools, on_event=None):
            from cashpilot.agent import ReplayAgent

            r = ReplayAgent().run(tools, on_event)
            warn = TraceEvent(0, "warning", f"bad key {KEY}")
            if on_event:
                on_event(warn)
            return AgentResult(r.requirements, r.trace + (warn,), "llm", (f"bad key {KEY}",))

    monkeypatch.setattr(w, "byok_available", lambda: True)
    monkeypatch.setattr(w, "supported_models", lambda: ("gpt-4o-mini",))
    monkeypatch.setattr(w, "make_agent", lambda api_key=None, model=None: (LeakyAgent(), "agent"))
    audited.run()
    audited.text_input(key="api_key_0").input(KEY).run()
    audited.checkbox(key="ai_consent").check().run()
    demo_path(audited)
    click(audited, "verify_audit")
    blob = everything(audited) + texts(audited)
    assert KEY not in blob
    assert "[redacted]" in blob
    assert KEY in repr(svc.audit_events())  # control: the fake store really is leaky, so the UI did the redaction


def test_two_sessions_have_distinct_identities_and_audit_data(monkeypatch):
    monkeypatch.setattr("cashpilot.service.CashPilotService", FakeAuditService)
    a, b = new_app(monkeypatch, "real"), new_app(monkeypatch, "real")
    assert a.session_state.identity != b.session_state.identity
    demo_path(a)
    assert len(b.session_state.service.audit_events()) == 0
    assert len(a.session_state.service.audit_events()) > 5
    click(b, "verify_audit")
    assert any("0 records" in s.value for s in b.success)
    assert not [l for l in expander_labels(b) if l.startswith("Decision passport")]


def test_stub_backend_hides_audit_ui(monkeypatch):
    app = new_app(monkeypatch, "stub")
    demo_path(app)
    assert not [l for l in expander_labels(app) if l.startswith("Decision passport")]
    assert any("Audit trail unavailable" in c.value for c in app.caption)
    assert any("Decision passports are unavailable" in c.value for c in app.caption)
    keys = [b.key for b in app.button]
    assert "verify_audit" not in keys


def test_reset_keeps_audit_and_identity(audited):
    demo_path(audited)
    before = len(audited.session_state.service.audit_events())
    identity = audited.session_state.identity
    click(audited, "reset")
    assert audited.session_state.identity == identity
    assert len(audited.session_state.service.audit_events()) >= before
