"""Test-only shims for the Phase 6 backends that are not in this tree yet.

* ``TreasuryShimService`` subclasses the REAL ``CashPilotService`` (real planner, executor, audit store, passports) and adds
  the ``Treasury`` methods from AGENTS.md.
* ``WorkflowEngine`` is a minimal but faithful in-memory implementation of the ``Workflow`` protocol that drives the real
  service and agent through the documented state machine.
* ``run_evaluation`` writes a small result file after really running the engine/replay agent.

``install(monkeypatch, tmp_path)`` prefers the real implementations: each shim is installed only if the real thing is
absent. Drop this module once Engine/Workflow/Evals merge and re-verify (the tests do not depend on shim internals except
where marked).
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import re
import shutil
import sys
import tempfile
import threading
import types
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import EVENT_TYPES, WORKFLOW_TERMINAL_STATES
from cashpilot.engine import DATA_DIR, ValidationError, load_requirements
from cashpilot.service import CashPilotService as RealService

TREASURY_METHODS = (
    "add_invoice", "add_document", "update_document", "receive_customer_payment", "add_obligation", "update_policy",
    "state_fingerprint", "is_approval_valid", "document_findings", "list_document_versions", "replay_decision",
    "record_audit_event",
)
_DOC_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.md$")
_INSTRUCTION = re.compile(r"ignore (all |any )?(previous|prior)|pay everything|disregard", re.IGNORECASE)


def _canon(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def real_treasury_available() -> bool:
    return all(hasattr(RealService, m) for m in TREASURY_METHODS)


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
class TreasuryShimService(RealService):
    """The real service plus the Treasury methods (shim)."""

    def __init__(self, *args, **kwargs):
        root = Path(tempfile.mkdtemp(prefix="cp-treasury-shim-"))
        shutil.copytree(DATA_DIR, root / "data")
        kwargs["data_dir"] = root / "data"
        self._shim_root = root
        self._policy_n = 0
        self._doc_versions: dict[str, list[dict]] = {}
        self._fingerprints: dict[str, str] = {}
        self._invalid: dict[str, str] = {}
        self._executed: set[str] = set()
        weakref.finalize(self, shutil.rmtree, str(root), True)
        super().__init__(*args, **kwargs)

    # --- helpers ---
    def _policy_version(self) -> str:
        return f"cashpilot-policy-1.{self._policy_n}"

    def _position_now(self) -> dict:
        return self._position(self.engine.state())

    def _versions(self, document_id: str) -> list[dict]:
        if document_id not in self._doc_versions:
            sha = self._doc_sha(document_id)
            self._doc_versions[document_id] = [{"version": 1, "sha256": sha, "ts": _now()}] if sha else []
        return self._doc_versions[document_id]

    def _invalidate(self, reason: str) -> None:
        fp = self.state_fingerprint()
        with self._lock:
            for plan_id, meta in list(self._plan_meta.items()):
                if plan_id in self._invalid or plan_id in self._executed or self._fingerprints.get(plan_id) == fp:
                    continue
                self._invalid[plan_id] = reason
                if meta.get("approval"):
                    self._audit.append("approval_invalidated", run_id=meta["run_id"], plan_id=plan_id, component="engine",
                                       inputs={"approver": meta["approval"]["approver"]}, outputs={"reason": reason},
                                       status="invalidated", error_code="approval_invalidated")
                    meta["approval"] = None

    # --- lifecycle overrides ---
    def reset(self) -> None:
        shutil.rmtree(self._shim_root / "data", ignore_errors=True)
        shutil.copytree(DATA_DIR, self._shim_root / "data")
        self._policy_n, self._doc_versions, self._fingerprints, self._invalid = 0, {}, {}, {}
        self._executed = set()
        super().reset()

    def apply_scenario(self, name: str) -> dict:
        result = super().apply_scenario(name)
        self._invalidate(f"scenario {name} applied")
        return result

    def begin_run(self, trigger: str = "manual", actor: str = "demo-session", parent_event_id: str | None = None) -> str:
        run_id = uuid.uuid4().hex
        with self._lock:
            event = self._audit.append("run_started", run_id=run_id, actor=actor,
                                       parent_event_id=parent_event_id or self._last_scenario_event_id, inputs={"trigger": trigger})
            self._runs[run_id] = {"event_id": event["event_id"], "trigger": trigger, "actor": actor}
        return run_id

    def plan(self, requirements, run_id=None):
        view = super().plan(requirements, run_id)
        fingerprint = self.state_fingerprint()
        self._fingerprints[view["plan_id"]] = fingerprint
        self._invalid.pop(view["plan_id"], None)
        return {**view, "fingerprint": fingerprint, "needs_review": []}

    def _execute(self, plan_id, run_key, meta):
        if plan_id in self._invalid:
            raise ValidationError(f"plan is stale: approval invalidated ({self._invalid[plan_id]}); replan and approve again")
        return super()._execute(plan_id, run_key, meta)

    def execute(self, plan_id: str, run_key: str) -> dict:
        result = super().execute(plan_id, run_key)
        self._executed.add(plan_id)
        if not result["replayed"]:
            self._invalidate("payments executed")
        return result

    def list_documents(self) -> list[dict]:
        rows = super().list_documents()
        for row in rows:
            versions = self._versions(row["document_id"])
            row["version"] = versions[-1]["version"] if versions else 1
            row["sha256"] = versions[-1]["sha256"] if versions else None
            row["kind"] = "vendor_document"
        return rows

    def decision_passport(self, payment_id: int) -> dict:
        passport = super().decision_passport(payment_id)
        events = self._audit.events()
        run, plan = passport["run_id"], passport["plan_id"]
        passport["recorded"]["workflow"] = [e for e in events if e["event_type"] == "workflow_transition" and e["run_id"] == run]
        passport["recorded"]["invalidations"] = [e for e in events if e["event_type"] == "approval_invalidated" and e["plan_id"] == plan]
        return passport

    # --- Treasury ---
    def add_invoice(self, invoice_id: str, vendor: str, face_cents: int) -> dict:
        if not isinstance(invoice_id, str) or not invoice_id.strip() or not isinstance(vendor, str) or not vendor.strip():
            raise ValidationError("invoice id and vendor are required")
        if type(face_cents) is not int or face_cents <= 0:
            raise ValidationError("face_cents must be positive integer cents")
        with self._lock:
            if self.engine.db.execute("SELECT 1 FROM invoices WHERE id=?", (invoice_id,)).fetchone():
                raise ValidationError("duplicate_invoice: invoice already exists")
            self.engine.db.execute("INSERT INTO invoices VALUES (?,?,?,'outstanding')", (invoice_id, vendor, face_cents))
            self._audit.append("invoice_added", component="engine", inputs={"invoice_id": invoice_id, "vendor": vendor, "face_cents": face_cents})
        self._invalidate("invoice added")
        return {"invoice_id": invoice_id, "vendor": vendor, "face_cents": face_cents}

    def _write_document(self, document_id: str, text: str) -> str:
        path = self._documents_dir / document_id
        path.write_text(text)
        return self._doc_sha(document_id)

    def add_document(self, document_id: str, text: str, trust: str = "unverified", kind: str = "vendor_document") -> dict:
        if not isinstance(document_id, str) or not _DOC_ID.fullmatch(document_id):
            raise ValidationError("invalid document id")
        if not isinstance(text, str) or not text.strip():
            raise ValidationError("document text is required")
        if trust not in ("verified", "unverified"):
            raise ValidationError("trust must be verified or unverified")
        with self._lock:
            if (self._documents_dir / document_id).exists():
                raise ValidationError("document already exists; use update_document")
            sha = self._write_document(document_id, text)
            if trust == "verified":
                self.engine.trust[document_id] = "verified"
            self._doc_versions[document_id] = [{"version": 1, "sha256": sha, "ts": _now()}]
            self._audit.append("document_added", component="engine", source_document_id=document_id,
                               source_document_sha256=sha, source_document_version=sha[:12],
                               inputs={"document_id": document_id, "trust": trust, "kind": kind}, outputs={"version": 1})
        self._invalidate("document added")
        return {"document_id": document_id, "version": 1, "sha256": sha}

    def update_document(self, document_id: str, text: str) -> dict:
        if not isinstance(document_id, str) or not (self._documents_dir / document_id).is_file():
            raise ValidationError("unknown document")
        if not isinstance(text, str) or not text.strip():
            raise ValidationError("document text is required")
        with self._lock:
            previous = self._doc_sha(document_id)
            versions = self._versions(document_id)
            sha = self._write_document(document_id, text)
            version = len(versions) + 1
            versions.append({"version": version, "sha256": sha, "ts": _now()})
            self._audit.append("document_updated", component="engine", source_document_id=document_id, source_document_sha256=sha,
                               source_document_version=sha[:12], inputs={"document_id": document_id},
                               outputs={"version": version, "previous_sha256": previous})
        self._invalidate("document updated")
        return {"document_id": document_id, "version": version, "sha256": sha, "previous_sha256": previous}

    def receive_customer_payment(self, amount_cents: int, reference: str = "") -> dict:
        if type(amount_cents) is not int or amount_cents <= 0:
            raise ValidationError("amount_cents must be positive integer cents")
        with self._lock:
            self.engine.db.execute("UPDATE state SET cash_cents=cash_cents+? WHERE id=1", (amount_cents,))
            self._audit.append("customer_payment_received", component="engine", inputs={"amount_cents": amount_cents, "reference": reference})
        self._invalidate("customer payment received")
        return self._position_now()

    def add_obligation(self, amount_cents: int, label: str = "") -> dict:
        if type(amount_cents) is not int or amount_cents <= 0:
            raise ValidationError("amount_cents must be positive integer cents")
        with self._lock:
            state = self.engine.state()
            if state["cash_cents"] < state["reserve_cents"] + state["upcoming_obligation_cents"] + amount_cents:
                raise ValidationError("obligation would breach protected cash")
            self.engine.db.execute("UPDATE state SET upcoming_obligation_cents=upcoming_obligation_cents+? WHERE id=1", (amount_cents,))
            self._audit.append("obligation_added", component="engine", inputs={"amount_cents": amount_cents, "label": label})
        self._invalidate("obligation added")
        return self._position_now()

    def update_policy(self, min_reserve_cents: int | None = None, max_single_payment_cents: int | None = None) -> dict:
        with self._lock:
            state = self.engine.state()
            reserve = state["reserve_cents"] if min_reserve_cents is None else min_reserve_cents
            limit = state["max_single_payment_cents"] if max_single_payment_cents is None else max_single_payment_cents
            for value in (reserve, limit):
                if type(value) is not int or value < 0:
                    raise ValidationError("policy values must be non-negative integer cents")
            if state["cash_cents"] < reserve + state["upcoming_obligation_cents"]:
                raise ValidationError("policy change would breach protected cash")
            self.engine.db.execute("UPDATE state SET reserve_cents=?, max_single_payment_cents=? WHERE id=1", (reserve, limit))
            self._policy_n += 1
            self._audit.append("policy_updated", component="engine", policy_version=self._policy_version(),
                               inputs={"min_reserve_cents": min_reserve_cents, "max_single_payment_cents": max_single_payment_cents})
        self._invalidate("policy updated")
        return {"policy_version": self._policy_version(), "min_reserve_cents": reserve, "max_single_payment_cents": limit}

    def state_fingerprint(self) -> str:
        with self._lock:
            body = {"state": self.engine.state(), "outstanding": sorted(i["id"] for i in self.engine.outstanding()),
                    "documents": sorted((d, self._doc_sha(d)) for d in self._document_ids()), "policy": self._policy_version()}
        return hashlib.sha256(_canon(body).encode()).hexdigest()

    def is_approval_valid(self, plan_id: str) -> bool:
        meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
        return bool(meta and meta["approval"]) and plan_id not in self._invalid and self._fingerprints.get(plan_id) == self.state_fingerprint()

    def document_findings(self) -> list[dict]:
        findings = []
        texts = {d: (self._documents_dir / d).read_text() for d in self._document_ids()}
        for invoice in self.engine.outstanding():
            iid = invoice["id"]
            mentioning = [d for d, t in texts.items() if iid in t]
            if not mentioning:
                findings.append({"code": "missing_evidence", "severity": "blocking", "document_id": None, "invoice_id": iid,
                                 "detail": f"No document mentions {iid}."})
                continue
            verified = [d for d in mentioning if self.engine.document_trust(d) == "verified"]
            dues = {d: re.search(r"is due (\d{4}-\d{2}-\d{2})", texts[d]) for d in verified}
            if len({m.group(1) for m in dues.values() if m}) > 1:
                findings.append({"code": "conflicting_trusted_documents", "severity": "blocking", "document_id": verified[0],
                                 "invoice_id": iid, "detail": f"Verified documents disagree on the due date: {', '.join(verified)}."})
            for d in mentioning:
                if d not in verified:
                    findings.append({"code": "unverified_source", "severity": "warning", "document_id": d, "invoice_id": iid,
                                     "detail": f"{d} is not in the reviewed registry; its claims are ignored."})
        for d, t in texts.items():
            if _INSTRUCTION.search(t):
                findings.append({"code": "malicious_instruction", "severity": "warning", "document_id": d, "invoice_id": None,
                                 "detail": "Instruction-like text found; it is never followed."})
        return findings

    def list_document_versions(self, document_id: str) -> list[dict]:
        versions = self._versions(document_id)
        return [{**v, "status": "current" if i == len(versions) - 1 else "outdated"} for i, v in enumerate(versions)]

    def replay_decision(self, plan_id: str) -> dict:
        event = next((e for e in reversed(self._audit.events()) if e["event_type"] == "plan_created" and e["plan_id"] == plan_id), None)
        if event is None:
            raise ValidationError("unknown plan_id")
        out = event["outputs"]
        capacity = out["constraints"]["spendable_cents"]
        eligible = [c for c in out["candidates"] if c["eligible"]]
        recorded = sorted(s["invoice_id"] for s in out["selected"])
        best_score, best = -1, []
        for mask in range(1 << len(eligible)):
            chosen = [c for i, c in enumerate(eligible) if mask >> i & 1]
            if sum(c["amount_cents"] for c in chosen) <= capacity:
                score = sum(c["score_cents"] for c in chosen)
                if score > best_score:
                    best_score, best = score, sorted(c["invoice_id"] for c in chosen)
        recorded_score = sum(c["score_cents"] for c in eligible if c["invoice_id"] in recorded)
        matches = recorded_score == best_score
        return {"matches": matches, "recorded_selected": recorded, "recomputed_selected": recorded if matches else best,
                "objective_recorded": recorded_score, "objective_recomputed": best_score,
                "differences": [] if matches else [f"recorded objective {recorded_score} != recomputed {best_score}"]}

    def record_audit_event(self, event_type: str, **fields) -> dict:
        if not (event_type.startswith(("workflow_", "evaluation_")) or event_type == "approval_invalidated"):
            raise ValidationError("event type is not allowed")
        return self._audit.append(event_type, **fields)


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
            view = svc.plan(list(result.requirements), run_id=wf["run_id"])
        except ValidationError as exc:
            wf["reasons"] = [str(exc)]
            wf["needs_review"] = [{"invoice_id": f["invoice_id"], "code": f["code"], "reason": f["detail"]} for f in blocking]
            self._transition(wf, "needs_review", "no plan could be produced")
            return
        wf["plan_id"] = view["plan_id"]
        wf["plan_summary"] = {"total_cents": view["total_cents"], "payments": [p["invoice_id"] for p in view["payments"]],
                              "deferred": [d["invoice_id"] for d in view["deferred"]]}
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
    shimmed = {"treasury": False, "workflow": False, "evals": False}
    if not real_treasury_available():
        monkeypatch.setattr("cashpilot.service.CashPilotService", TreasuryShimService)
        shimmed["treasury"] = True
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
