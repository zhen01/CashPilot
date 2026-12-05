"""Test-only shims for the Phase 6 backends that are not in this tree yet (Workflow and Evals).

The Treasury service is REAL (Engine merged); only these two are shimmed, each installed only if the real module is absent:

* ``WorkflowEngine``: a minimal in-memory implementation of the ``Workflow`` protocol that drives the real service and agent
  through the documented state machine (including ``plan(..., defer_invalid=True)``).
* ``run_evaluation``: writes a small result file after really running the engine/replay agent.

Drop this module's shims once ws/workflow and ws/evals merge and re-verify.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import sys
import threading
import types
import uuid
from datetime import datetime, timezone
from pathlib import Path

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import EVENT_TYPES, WORKFLOW_TERMINAL_STATES
from cashpilot.engine import ValidationError, load_requirements
from cashpilot.service import CashPilotService as RealService


def _canon(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _spec_present(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ValueError, ImportError):  # a shim module injected into sys.modules has no spec
        return False


# Decided once at import, before any shim is injected.
_REAL_WORKFLOW = _spec_present("cashpilot.workflow")
_REAL_EVALS = _spec_present("cashpilot.evals")


def real_workflow_available() -> bool:
    return _REAL_WORKFLOW


def real_evals_available() -> bool:
    return _REAL_EVALS


# --------------------------------------------------------------------------------------------
class WorkflowEngine:
    """Minimal faithful shim of cashpilot.workflow.WorkflowEngine (in-memory, synchronous)."""

    def __init__(self, service, agent, store_path=None, clock=None):
        self.svc, self.agent = service, agent
        self._clock = clock or _now
        self._lock = threading.RLock()
        self._events: list[dict] = []
        self._workflows: dict[str, dict] = {}

    def set_agent(self, agent) -> None:
        self.agent = agent

    # --- events ---
    def submit_event(self, event_type, payload, *, idempotency_key=None, source="demo-session") -> dict:
        key = idempotency_key or hashlib.sha256(_canon({"t": event_type, "p": payload}).encode()).hexdigest()
        with self._lock:
            existing = next((e for e in self._events if e["idempotency_key"] == key), None)
            if existing:
                self.svc.record_audit_event("workflow_event_duplicate", inputs={"event_id": existing["event_id"], "event_type": event_type},
                                            status="duplicate")
                return {"event_id": existing["event_id"], "duplicate": True, "status": existing["status"]}
            event = {"event_id": uuid.uuid4().hex, "event_type": event_type, "payload": payload, "idempotency_key": key,
                     "source": source, "status": "pending", "received_ts": self._clock(), "reason": None, "workflow_id": None}
            self._events.append(event)
            if event_type not in EVENT_TYPES or not isinstance(payload, dict):
                event["status"], event["reason"] = "rejected", "unknown event type or invalid payload"
                self.svc.record_audit_event("workflow_event_rejected", inputs={"event_id": event["event_id"], "event_type": str(event_type)},
                                            outputs={"reason": event["reason"]}, status="rejected")
            return {"event_id": event["event_id"], "duplicate": False, "status": event["status"]}

    def process_pending(self, max_events=None) -> list[dict]:
        done = []
        with self._lock:
            for event in [e for e in self._events if e["status"] == "pending"][:max_events]:
                done.append(self._handle(event))
        return [d for d in done if d]

    def list_events(self) -> list[dict]:
        return [dict(e) for e in self._events]

    def list_workflows(self) -> list[dict]:
        return [dict(w) for w in self._workflows.values()]

    def get_workflow(self, workflow_id: str) -> dict:
        if workflow_id not in self._workflows:
            raise ValidationError("unknown workflow")
        return dict(self._workflows[workflow_id])

    # --- internals ---
    def _transition(self, wf: dict, to: str, reason: str = "") -> None:
        record = self.svc.record_audit_event(
            "workflow_transition", run_id=wf["run_id"], plan_id=wf["plan_id"], parent_event_id=wf.get("_received"),
            inputs={"workflow_id": wf["workflow_id"], "from": wf["state"], "to": to, "reason": reason})
        wf["history"].append({"from": wf["state"], "to": to, "ts": self._clock(), "reason": reason, "audit_event_id": record["event_id"]})
        wf["state"], wf["updated_ts"] = to, self._clock()

    def _apply(self, event: dict) -> None:
        p, t, svc = event["payload"], event["event_type"], self.svc
        try:
            if t == "invoice_received":
                svc.add_invoice(p["invoice_id"], p["vendor"], p["face_cents"])
                doc = p.get("document")
                if doc:
                    svc.add_document(doc["document_id"], doc["text"], doc.get("trust", "unverified"))
            elif t == "customer_payment_received":
                svc.receive_customer_payment(p["amount_cents"], p.get("reference", ""))
            elif t == "obligation_detected":
                svc.add_obligation(p["amount_cents"], p.get("label", ""))
            elif t == "contract_updated":
                svc.update_document(p["document_id"], p["text"])
            elif t == "evidence_conflict_detected":
                try:
                    svc.add_document(p["document_id"], p["text"], p.get("trust", "unverified"))
                except ValidationError:
                    svc.update_document(p["document_id"], p["text"])
            elif t == "policy_changed":
                svc.update_policy(p.get("min_reserve_cents"), p.get("max_single_payment_cents"))
        except (ValidationError, KeyError, TypeError) as exc:
            raise ValidationError(str(exc) if isinstance(exc, ValidationError) else f"invalid payload: {exc}") from exc

    def _handle(self, event: dict):
        received = self.svc.record_audit_event("workflow_event_received", inputs={"event_id": event["event_id"], "event_type": event["event_type"]})
        if event["event_type"] == "payment_execution_failed":
            target = self._workflows.get(event["payload"].get("workflow_id"))
            if target is None:
                event["status"], event["reason"] = "rejected", "unknown workflow"
                return None
            target["error"] = {"code": "payment_execution_failed", "message": str(event["payload"].get("reason"))}
            self._transition(target, "failed", "payment execution failed")
        else:
            try:
                self._apply(event)
            except ValidationError as exc:
                event["status"], event["reason"] = "rejected", str(exc)
                self.svc.record_audit_event("workflow_event_rejected", parent_event_id=received["event_id"],
                                            inputs={"event_id": event["event_id"]}, outputs={"reason": str(exc)}, status="rejected")
                return None
        wf = {"workflow_id": uuid.uuid4().hex, "event_id": event["event_id"], "event_type": event["event_type"], "state": "received",
              "run_id": None, "plan_id": None, "agent_mode": None, "llm_requested": False, "fallback_reason": None, "history": [],
              "needs_review": [], "reasons": [], "approval": None, "plan_summary": None, "error": None, "superseded_by": None,
              "created_ts": self._clock(), "updated_ts": self._clock(), "_received": received["event_id"]}
        for old in self._workflows.values():
            if old["state"] not in WORKFLOW_TERMINAL_STATES and old["state"] != "superseded":
                self._transition(old, "superseded", f"superseded by event {event['event_type']}")
                old["superseded_by"] = wf["workflow_id"]
        self._workflows[wf["workflow_id"]] = wf
        event["status"], event["workflow_id"] = "processed", wf["workflow_id"]
        self._pipeline(wf, event)
        return dict(wf)

    def _pipeline(self, wf: dict, event: dict) -> None:
        svc = self.svc
        self._transition(wf, "investigating", "event received")
        wf["run_id"] = svc.begin_run(trigger=f"event:{event['event_type']}", actor=event["source"], parent_event_id=wf["_received"])
        wf["llm_requested"] = not isinstance(self.agent, ReplayAgent) and type(self.agent).__name__ != "StubAgent"
        try:
            tools = svc.tools_for_run(wf["run_id"])
            kwargs = {"context": {"event": {"event_type": event["event_type"]}, "focus_invoice_ids": None, "reuse": True}} \
                if "context" in inspect.signature(self.agent.run).parameters else {}
            result = self.agent.run(tools, None, **kwargs)
            svc.record_agent_result(wf["run_id"], result)
        except Exception as exc:  # noqa: BLE001
            wf["error"] = {"code": "agent_error", "message": str(exc)}
            self._transition(wf, "failed", "agent raised an exception")
            return
        wf["agent_mode"] = result.mode
        fallback = next((w for w in result.warnings if str(w).startswith("LLM unavailable")), None)
        wf["fallback_reason"] = fallback
        self._transition(wf, "validating_evidence", "agent finished")
        blocking = [f for f in svc.document_findings() if f["severity"] == "blocking" and f.get("invoice_id")]
        self._transition(wf, "optimizing", "evidence validated")
        try:
            try:
                view = svc.plan(list(result.requirements), run_id=wf["run_id"], defer_invalid=True)
            except TypeError:  # service without the defer_invalid keyword
                view = svc.plan(list(result.requirements), run_id=wf["run_id"])
        except ValidationError as exc:
            wf["reasons"] = [str(exc)]
            wf["needs_review"] = [{"invoice_id": f["invoice_id"], "code": f["code"], "reason": f["detail"]} for f in blocking]
            self._transition(wf, "needs_review", "no plan could be produced")
            return
        wf["plan_id"] = view["plan_id"]
        wf["needs_review"] = [dict(i) for i in view.get("needs_review") or []]
        wf["plan_summary"] = {"total_cents": view["total_cents"], "payments": [p["invoice_id"] for p in view["payments"]],
                              "deferred": [d["invoice_id"] for d in view["deferred"]]}
        if not view["payments"] and wf["needs_review"]:
            wf["reasons"] = ["blocking evidence findings leave no payable invoice"]
            self._transition(wf, "needs_review", "no payable invoice")
            return
        self._transition(wf, "validating_policy", "plan generated")
        replay = svc.replay_decision(view["plan_id"])
        if view.get("fingerprint") != svc.state_fingerprint() or not replay["matches"]:
            wf["reasons"] = ["plan fingerprint or decision replay mismatch"]
            self._transition(wf, "needs_review", "policy validation failed")
            return
        self._transition(wf, "awaiting_authorization", "plan validated; awaiting approval")

    # --- human actions ---
    def approve(self, workflow_id: str, approver: str) -> dict:
        wf = self._workflows.get(workflow_id)
        if wf is None or wf["state"] != "awaiting_authorization":
            raise ValidationError("approval requires a workflow awaiting authorization")
        record = self.svc.approve(wf["plan_id"], approver)
        wf["approval"] = {"approver": record["approver"], "ts": record["ts"]}
        return dict(wf)

    def reject(self, workflow_id: str, approver: str, reason: str = "") -> dict:
        wf = self._workflows.get(workflow_id)
        if wf is None or wf["state"] not in ("awaiting_authorization", "needs_review"):
            raise ValidationError("only a workflow awaiting authorization or review can be rejected")
        self._transition(wf, "rejected", reason or "rejected by approver")
        return dict(wf)

    def execute(self, workflow_id: str) -> dict:
        wf = self._workflows.get(workflow_id)
        if wf is None:
            raise ValidationError("unknown workflow")
        if wf["state"] == "completed":
            return dict(wf)
        if wf["state"] != "awaiting_authorization" or not wf["approval"] or not self.svc.is_approval_valid(wf["plan_id"]):
            raise ValidationError("approval required: this plan has no valid approval")
        self._transition(wf, "executing", "approved plan executing")
        try:
            self.svc.execute(wf["plan_id"], wf["workflow_id"])
        except ValidationError as exc:
            wf["error"] = {"code": "execution_rejected", "message": str(exc)}
            self._transition(wf, "failed", "execution rejected")
            return dict(wf)
        self._transition(wf, "reconciling", "payments recorded")
        self._transition(wf, "completed", "reconciliation passed")
        return dict(wf)

    def resolve_review(self, workflow_id: str, resolver: str, action: str) -> dict:
        wf = self._workflows.get(workflow_id)
        if wf is None or wf["state"] != "needs_review":
            raise ValidationError("only a workflow in review can be resolved")
        if action == "dismiss":
            self._transition(wf, "rejected", f"review dismissed by {resolver}")
            return dict(wf)
        if action == "proceed_excluding":
            raise ValidationError("shim limitation: proceeding excluding held invoices is not simulated")
        raise ValidationError("unknown resolution")

    def retry(self, workflow_id: str) -> dict:
        wf = self._workflows.get(workflow_id)
        if wf is None or wf["state"] != "failed":
            raise ValidationError("only failed workflows can be retried")
        event = next(e for e in self._events if e["event_id"] == wf["event_id"])
        wf["error"] = None
        self._pipeline(wf, event)
        return dict(wf)

    def recover(self) -> list[str]:
        return []


# --------------------------------------------------------------------------------------------
def shim_run_evaluation(mode, *, api_key=None, model=None, out_dir="eval_results", seed=20260101):
    """Writes a tiny result file after really planning the baseline books (shim for the Evals stream)."""
    if mode == "live" and not api_key:
        return {"status": "skipped", "reason": "no API key"}

    service = RealService()
    requirements = load_requirements()
    if mode == "replay":
        requirements = list(ReplayAgent().run(service).requirements)
    view = service.plan(requirements)
    observed = sorted(p["invoice_id"] for p in view["payments"])
    expected = ["CLOUD-001", "LOG-001", "SOFT-001"]
    result = {"mode": mode, "status": "completed", "generated_at": _now(), "git_commit": "test-shim", "python": sys.version.split()[0],
              "seed": seed, "methodology": "Test shim: plans the seed books and compares with the documented baseline plan.",
              "scenarios": [{"id": "baseline_plan", "title": "Baseline plan", "passed": observed == expected, "expected": expected,
                             "observed": observed, "metrics": {"total_cents": view["total_cents"]}}],
              "aggregate": {"scenarios": 1}, "limitations": ["Test shim, not the real evaluation harness."]}
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{mode}.json").write_text(json.dumps(result))
    return result


def install(monkeypatch, tmp_path) -> dict:
    """Install shims only where the real implementation is missing. Returns which parts are shimmed."""
    shimmed = {"workflow": False, "evals": False}
    if not real_workflow_available():
        module = types.ModuleType("cashpilot.workflow")
        module.WorkflowEngine = WorkflowEngine
        monkeypatch.setitem(sys.modules, "cashpilot.workflow", module)
        shimmed["workflow"] = True
    if not real_evals_available():
        module = types.ModuleType("cashpilot.evals")
        module.run_evaluation = shim_run_evaluation
        monkeypatch.setitem(sys.modules, "cashpilot.evals", module)
        shimmed["evals"] = True
    monkeypatch.setenv("CASHPILOT_EVAL_DIR", str(tmp_path / "eval_results"))
    return shimmed


# --------------------------------------------------------------------------------------------
# AppTest helpers for the treasury workspace (AppTest is an in-process harness, not a browser).
WS_FILE = str(Path(__file__).resolve().parents[1] / "app" / "treasury_workspace.py")
PAGES = ("Overview", "Payments", "Agent Activity", "Trust Center", "Documents", "Settings")


def open_workspace(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CASHPILOT_FORCE_STUBS", raising=False)
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    shimmed = install(monkeypatch, tmp_path)
    at = AppTest.from_file(WS_FILE, default_timeout=90).run()
    assert not at.exception, [e.value for e in at.exception]
    at.shimmed = shimmed
    return at


def go(at, page):
    at.sidebar.radio(key="workspace_page").set_value(page).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def press(at, key):
    at.button(key=key).click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def submit_preset(at, event_type, preset=None):
    """Open Agent Activity, load a sample for the event type and submit it through the form."""
    go(at, "Agent Activity")
    at.selectbox(key="event_type").select(event_type).run()
    if preset is not None:
        at.selectbox(key=f"preset_{event_type}").select(preset).run()
    press(at, "ws_load_preset")
    return press(at, "ws_submit_event")


def workflows(at):
    return at.session_state.workflow.list_workflows()
