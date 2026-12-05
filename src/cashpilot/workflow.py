"""Event-driven workflow orchestrator (AGENTS.md, 'Phase 6 contract' -> Workflow).

A business event (new invoice, customer payment, obligation, contract change, ...) is queued with
``submit_event`` and handled by ``process_pending``: the mutation is applied through the ``Treasury``
protocol, every earlier open workflow is superseded, and a new workflow walks the state machine

    received -> investigating -> validating_evidence -> optimizing -> validating_policy
             -> awaiting_authorization

automatically. **Nothing here ever pays by itself**: ``execute`` exists only for a workflow that is in
``awaiting_authorization`` *and* was approved through ``approve`` for its exact ``plan_id`` (workflow-level
approval plus ``Treasury.is_approval_valid``). Every state transition is persisted in the workflow history
and recorded as a ``workflow_transition`` audit event whose id is stored in that history entry.

The workflow keeps its own SQLite store (``events`` and ``workflows`` tables; in memory by default). It is
synchronous (no background threads) and thread-safe: one re-entrant lock serializes every public call, so a
slow agent blocks other callers on the same instance (acceptable for the MVP; instances are per session).
"""

from __future__ import annotations

from datetime import datetime, timezone
import copy
from dataclasses import asdict
import hashlib
import inspect
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Callable
import uuid

from .contracts import EVENT_TYPES, WORKFLOW_STATES
from .engine import Requirement, ValidationError

JsonDict = dict

TREASURY_METHODS = (
    "add_invoice", "add_document", "update_document", "receive_customer_payment", "add_obligation",
    "update_policy", "state_fingerprint", "is_approval_valid", "document_findings", "replay_decision",
    "record_audit_event", "begin_run", "tools_for_run", "record_agent_result", "approve", "plan", "execute",
    "list_outstanding_invoices", "list_documents", "get_ledger", "get_cash_position",
)

ACTIVE_STATES = ("received", "investigating", "validating_evidence", "optimizing", "validating_policy",
                 "awaiting_authorization", "needs_review")
PIPELINE_STATES = ("received", "investigating", "validating_evidence", "optimizing", "validating_policy")

_TRANSITIONS: dict[str, frozenset[str]] = {
    "received": frozenset({"investigating", "failed", "superseded"}),
    "investigating": frozenset({"investigating", "validating_evidence", "needs_review", "failed", "superseded"}),
    "validating_evidence": frozenset({"optimizing", "investigating", "needs_review", "failed", "superseded"}),
    "optimizing": frozenset({"validating_policy", "investigating", "needs_review", "failed", "superseded"}),
    "validating_policy": frozenset({"awaiting_authorization", "investigating", "needs_review", "failed", "superseded"}),
    "awaiting_authorization": frozenset({"executing", "rejected", "investigating", "failed", "superseded"}),
    "needs_review": frozenset({"optimizing", "investigating", "rejected", "failed", "superseded"}),
    "executing": frozenset({"reconciling", "failed"}),
    "reconciling": frozenset({"completed", "failed"}),
    "failed": frozenset({"investigating", "executing", "reconciling"}),
    "completed": frozenset({"failed"}),  # an external system later reports the payment failed
    "superseded": frozenset(),
    "rejected": frozenset(),
}
assert set(_TRANSITIONS) == set(WORKFLOW_STATES)

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DOCUMENT_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}\.md$")
_SECRET_KEY = re.compile(r"api[_-]?key|authorization|password|secret|token|bearer", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}")
REDACTED = "[REDACTED]"
MAX_TEXT = 200_000
LLM_UNAVAILABLE = "LLM unavailable"


class _Invalid(Exception):
    """Event payload failed structural validation."""


class _Rejected(Exception):
    """A valid event that cannot be applied to the current state."""

    def __init__(self, reason: str, mutated: bool = False):
        super().__init__(reason)
        self.reason, self.mutated = reason, mutated


# ----- helpers -----------------------------------------------------------------------------------------------

def _redact(value: Any, key: str | None = None) -> Any:
    """Recursively redact secret-looking keys/values. Unlike the audit store it never truncates."""
    if key is not None and _SECRET_KEY.search(key):
        return REDACTED
    if isinstance(value, str):
        return _SECRET_VALUE.sub(REDACTED, value)
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, dict):
        return {_redact(str(k)): _redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_redact(v) for v in value]
    return _redact(str(value))


def _text(value: Any, limit: int = 500) -> str:
    text = _SECRET_VALUE.sub(REDACTED, str(value))
    return text if len(text) <= limit else text[:limit] + "..."


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):  # e.g. mixed-type keys
        return repr(value)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _error_code(message: str, default: str) -> str:
    lowered = message.lower()
    for token in ("plan_stale", "approval_invalidated", "approval_required", "evidence_changed", "missing_evidence",
                  "reserve_breach"):
        if token in lowered:
            return token
    for needle, code in (("approval required", "approval_required"), ("approval", "approval_invalidated"),
                         ("stale", "plan_stale"), ("changed since planning", "evidence_changed"),
                         ("missing required evidence", "missing_evidence"), ("protected cash", "reserve_breach"),
                         ("unverified source", "unverified_source")):
        if needle in lowered:
            return code
    return default


def _req_str(payload: dict, key: str, limit: int = 200, *, optional: bool = False, default: str = "") -> str:
    value = payload.get(key)
    if value is None and optional:
        return default
    if not isinstance(value, str) or not value.strip():
        raise _Invalid(f"{key} must be a non-empty string")
    if len(value) > limit:
        raise _Invalid(f"{key} is too long")
    return value


def _req_int(payload: dict, key: str, minimum: int) -> int:
    value = payload.get(key)
    if type(value) is not int or value < minimum:
        raise _Invalid(f"{key} must be an integer number of cents >= {minimum}")
    return value


def _doc(payload: Any, name: str) -> dict:
    if not isinstance(payload, dict):
        raise _Invalid(f"{name} must be an object")
    document_id = _req_str(payload, "document_id", 120)
    if not _DOCUMENT_ID.fullmatch(document_id):
        raise _Invalid("document_id must be a safe *.md name")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise _Invalid("text must be a non-empty string")
    trust = payload.get("trust", "unverified")
    if trust is None:
        trust = "unverified"
    if trust not in ("unverified", "verified"):
        raise _Invalid("trust must be 'unverified' or 'verified'")
    return {"document_id": document_id, "text": text, "trust": trust}


def _validate(event_type: str, payload: Any) -> dict:
    """Structural validation. Returns the cleaned payload (known keys only) or raises _Invalid."""
    if event_type not in EVENT_TYPES:
        raise _Invalid(f"unknown event type {event_type!r}")
    if not isinstance(payload, dict):
        raise _Invalid("payload must be an object")
    if event_type == "invoice_received":
        invoice_id = _req_str(payload, "invoice_id", 64)
        if not _ID.fullmatch(invoice_id):
            raise _Invalid("invoice_id has unsupported characters")
        document = payload.get("document")
        return {"invoice_id": invoice_id, "vendor": _req_str(payload, "vendor"),
                "face_cents": _req_int(payload, "face_cents", 1),
                "document": None if document is None else _doc(document, "document")}
    if event_type == "customer_payment_received":
        return {"amount_cents": _req_int(payload, "amount_cents", 1),
                "reference": _req_str(payload, "reference", optional=True)}
    if event_type == "obligation_detected":
        return {"amount_cents": _req_int(payload, "amount_cents", 1),
                "label": _req_str(payload, "label", optional=True)}
    if event_type == "contract_updated":
        doc = _doc(payload, "payload")
        return {"document_id": doc["document_id"], "text": doc["text"]}
    if event_type == "evidence_conflict_detected":
        return _doc(payload, "payload")
    if event_type == "policy_changed":
        cleaned = {k: _req_int(payload, k, 0) for k in ("min_reserve_cents", "max_single_payment_cents")
                   if payload.get(k) is not None}
        if not cleaned:
            raise _Invalid("min_reserve_cents or max_single_payment_cents is required")
        return cleaned
    return {"workflow_id": _req_str(payload, "workflow_id", 64), "reason": _req_str(payload, "reason", 500, optional=True)}


def _strip_text(payload: Any) -> Any:
    """Copy of a payload with document text replaced by its hash and length (documents are data, not context)."""
    if isinstance(payload, dict):
        return {k: ({"sha256": _sha(v), "length": len(v)} if k == "text" and isinstance(v, str) else _strip_text(v))
                for k, v in payload.items()}
    return payload


def _llm_requested(agent: Any) -> bool:
    return getattr(agent, "mode", None) == "llm" or type(agent).__name__ == "LLMAgent"


def _accepts_context(agent: Any) -> bool:
    try:
        params = inspect.signature(agent.run).parameters
    except (TypeError, ValueError):
        return True
    return "context" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


class WorkflowEngine:
    """Implements ``contracts.Workflow`` on top of a ``Treasury`` service and an ``Agent``."""

    def __init__(self, service: Any, agent: Any, store_path: str | Path | None = None,
                 clock: Callable[[], Any] | None = None):
        missing = [name for name in TREASURY_METHODS if not callable(getattr(service, name, None))]
        if missing:
            raise TypeError(f"service does not implement the Treasury protocol (missing: {', '.join(missing)})")
        self._svc = service
        self._agent = agent
        self._clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(store_path) if store_path is not None else ":memory:",
                                   isolation_level=None, check_same_thread=False)
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, event_type TEXT NOT NULL,
                payload TEXT NOT NULL, idempotency_key TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT, applied INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 0, workflow_id TEXT, received_audit_id TEXT,
                result TEXT, received_ts TEXT NOT NULL, processed_ts TEXT);
            CREATE TABLE IF NOT EXISTS workflows (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT UNIQUE NOT NULL, event_id TEXT NOT NULL,
                state TEXT NOT NULL, data TEXT NOT NULL, created_ts TEXT NOT NULL, updated_ts TEXT NOT NULL);
        """)
        self.recovered: list[str] = []
        if store_path is not None:
            self.recovered = self.recover()

    # ----- plumbing -------------------------------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def set_agent(self, agent: Any) -> None:
        """Swap the agent (BYOK). History and existing workflows are untouched."""
        if not callable(getattr(agent, "run", None)):
            raise ValidationError("agent must provide run(tools, on_event, context)")
        with self._lock:
            self._agent = agent

    def _now(self) -> str:
        value = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        return value.isoformat(timespec="milliseconds") if isinstance(value, datetime) else str(value)

    def _audit(self, event_type: str, **fields: Any) -> str | None:
        fields.setdefault("actor", "workflow")
        fields.setdefault("component", "workflow")
        record = self._svc.record_audit_event(event_type, **fields)
        return record.get("event_id") if isinstance(record, dict) else None

    # ----- store ----------------------------------------------------------------------------------------------

    def _event_from_row(self, row: sqlite3.Row | tuple) -> JsonDict:
        (seq, event_id, event_type, payload, key, source, status, reason, applied, dups, workflow_id,
         received_audit_id, result, received_ts, processed_ts) = row
        return {"seq": seq, "event_id": event_id, "event_type": event_type, "payload": json.loads(payload),
                "idempotency_key": key, "source": source, "status": status, "reason": reason,
                "applied": bool(applied), "duplicate_count": dups, "workflow_id": workflow_id,
                "audit_event_id": received_audit_id, "result": json.loads(result) if result else None,
                "received_ts": received_ts, "processed_ts": processed_ts}

    _EVENT_COLUMNS = ("seq, event_id, event_type, payload, idempotency_key, source, status, reason, applied, "
                      "duplicate_count, workflow_id, received_audit_id, result, received_ts, processed_ts")

    def _event(self, event_id: str) -> JsonDict | None:
        row = self._db.execute(f"SELECT {self._EVENT_COLUMNS} FROM events WHERE event_id=?", (event_id,)).fetchone()
        return self._event_from_row(row) if row else None

    def _set_event(self, event_id: str, **columns: Any) -> None:
        for name, value in list(columns.items()):
            if name == "result":
                columns[name] = json.dumps(_redact(_jsonable(value)))
        sets = ", ".join(f"{name}=?" for name in columns)
        self._db.execute(f"UPDATE events SET {sets} WHERE event_id=?", (*columns.values(), event_id))

    def _load(self, workflow_id: Any) -> JsonDict:
        row = self._db.execute("SELECT data FROM workflows WHERE workflow_id=?",
                               (workflow_id if isinstance(workflow_id, str) else "",)).fetchone()
        if row is None:
            raise ValidationError("unknown workflow_id")
        return json.loads(row[0])

    def _save(self, wf: JsonDict) -> None:
        self._db.execute("UPDATE workflows SET state=?, data=?, updated_ts=? WHERE workflow_id=?",
                         (wf["state"], json.dumps(wf), wf["updated_ts"], wf["workflow_id"]))

    def _workflows_in(self, states: tuple[str, ...]) -> list[JsonDict]:
        marks = ",".join("?" * len(states))
        rows = self._db.execute(f"SELECT data FROM workflows WHERE state IN ({marks}) ORDER BY seq", states).fetchall()
        return [json.loads(r[0]) for r in rows]

    @staticmethod
    def _view(wf: JsonDict) -> JsonDict:
        keys = ("workflow_id", "event_id", "event_type", "state", "run_id", "plan_id", "agent_mode", "llm_requested",
                "fallback_reason", "history", "needs_review", "reasons", "approval", "plan_summary", "error",
                "superseded_by", "created_ts", "updated_ts")
        return copy.deepcopy({key: wf[key] for key in keys})

    # ----- public: events -------------------------------------------------------------------------------------

    def submit_event(self, event_type: str, payload: JsonDict, *, idempotency_key: str | None = None,
                     source: str = "demo-session") -> JsonDict:
        """Queue one business event. Invalid events are stored as ``rejected`` (never raised)."""
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key.strip()
                                            or len(idempotency_key) > 200):
            raise ValidationError("idempotency_key must be a non-empty string of at most 200 characters")
        etype = event_type if isinstance(event_type, str) else str(event_type)
        source_text = _text(source, 100) if isinstance(source, str) and source.strip() else "demo-session"
        try:
            cleaned, invalid = _validate(etype, payload), None
        except _Invalid as exc:
            cleaned, invalid = None, str(exc)
        key = _text(idempotency_key, 200) if idempotency_key else _sha(
            _canonical({"event_type": etype, "payload": cleaned if cleaned is not None else payload}))
        with self._lock:
            row = self._db.execute("SELECT event_id FROM events WHERE idempotency_key=?", (key,)).fetchone()
            if row is not None:
                return self._record_duplicate(row[0], key)
            event_id, now = uuid.uuid4().hex, self._now()
            stored = _redact(cleaned) if cleaned is not None else {"_invalid_payload": _text(_canonical(payload), 500)}
            status, reason = ("rejected", _text(f"invalid_payload: {invalid}")) if invalid else ("pending", None)
            self._db.execute(
                "INSERT INTO events(event_id, event_type, payload, idempotency_key, source, status, reason, received_ts) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (event_id, _text(etype, 100), json.dumps(stored), key, source_text, status, reason, now))
            if invalid:
                audit_id = self._audit("workflow_event_rejected", actor=source_text, status="rejected",
                                       error_code="invalid_payload", inputs={"event_id": event_id, "event_type": _text(etype, 100),
                                                                              "idempotency_key": key},
                                       outputs={"reason": reason})
                self._set_event(event_id, received_audit_id=audit_id, processed_ts=now)
            return {"event_id": event_id, "duplicate": False, "status": status, "reason": reason,
                    "idempotency_key": key, "workflow_id": None}

    def _record_duplicate(self, event_id: str, key: str) -> JsonDict:
        event = self._event(event_id)
        self._db.execute("UPDATE events SET duplicate_count=duplicate_count+1 WHERE event_id=?", (event_id,))
        self._audit("workflow_event_duplicate", parent_event_id=event["audit_event_id"], status="duplicate",
                    inputs={"event_id": event_id, "event_type": event["event_type"], "idempotency_key": key},
                    outputs={"existing_status": event["status"], "workflow_id": event["workflow_id"]})
        return {"event_id": event_id, "duplicate": True, "status": event["status"], "reason": event["reason"],
                "idempotency_key": key, "workflow_id": event["workflow_id"]}

    def list_events(self) -> list[JsonDict]:
        with self._lock:
            rows = self._db.execute(f"SELECT {self._EVENT_COLUMNS} FROM events ORDER BY seq").fetchall()
            return [self._event_from_row(r) for r in rows]

    def get_event(self, event_id: str) -> JsonDict:
        with self._lock:
            event = self._event(event_id) if isinstance(event_id, str) else None
            if event is None:
                raise ValidationError("unknown event_id")
            return event

    def list_workflows(self) -> list[JsonDict]:
        """Every workflow in creation order (oldest first)."""
        with self._lock:
            rows = self._db.execute("SELECT data FROM workflows ORDER BY seq").fetchall()
            return [self._view(json.loads(r[0])) for r in rows]

    def get_workflow(self, workflow_id: str) -> JsonDict:
        with self._lock:
            return self._view(self._load(workflow_id))

    def process_pending(self, max_events: int | None = None) -> list[JsonDict]:
        """Handle queued events FIFO. Returns one event view per handled event, plus ``workflow`` (view or None)."""
        with self._lock:
            handled: list[JsonDict] = []
            while max_events is None or len(handled) < max_events:
                row = self._db.execute("SELECT event_id FROM events WHERE status='pending' ORDER BY seq LIMIT 1").fetchone()
                if row is None:
                    break
                handled.append(self._handle_event(row[0]))
            return handled

    # ----- event handling -------------------------------------------------------------------------------------

    def _handle_event(self, event_id: str) -> JsonDict:
        event = self._event(event_id)
        self._set_event(event_id, status="processing")
        received_id = self._audit(
            "workflow_event_received", actor=event["source"],
            inputs={"event_id": event_id, "event_type": event["event_type"], "idempotency_key": event["idempotency_key"],
                    "source": event["source"], "payload": _strip_text(event["payload"])})
        self._set_event(event_id, received_audit_id=received_id)
        try:
            result = self._apply(event["event_type"], event["payload"])
        except _Rejected as exc:
            return self._reject_event(event_id, exc.reason, exc.mutated)
        except ValidationError as exc:
            return self._reject_event(event_id, f"engine_rejected: {_text(exc)}", False)
        except Exception as exc:  # a bug must not take the queue down
            return self._reject_event(event_id, f"internal_error: {type(exc).__name__}: {_text(exc)}", False)
        self._set_event(event_id, applied=1, result=result)
        return self._continue_event(event_id)

    def _reject_event(self, event_id: str, reason: str, mutated: bool) -> JsonDict:
        reason = _text(reason)
        event = self._event(event_id)
        self._audit("workflow_event_rejected", parent_event_id=event["audit_event_id"], status="rejected",
                    error_code=reason.split(":")[0].strip() or "rejected",
                    inputs={"event_id": event_id, "event_type": event["event_type"]}, outputs={"reason": reason})
        self._set_event(event_id, status="rejected", reason=reason, processed_ts=self._now())
        if mutated:  # state changed before the failure: open workflows are stale
            self._supersede_open(None, event_id)
        return {**self._event(event_id), "workflow": None}

    def _continue_event(self, event_id: str) -> JsonDict:
        """After the mutation: create the workflow, supersede older ones and walk the pipeline."""
        event = self._event(event_id)
        wf = self._create_workflow(event)
        self._set_event(event_id, status="processed", workflow_id=wf["workflow_id"], processed_ts=self._now())
        self._supersede_open(wf["workflow_id"], event_id)
        wf = self._load(wf["workflow_id"])
        if wf["state"] == "received":
            self._walk(wf, "investigating", f"event {event['event_type']} received")
        return {**self._event(event_id), "workflow": self._view(self._load(wf["workflow_id"]))}

    def _create_workflow(self, event: JsonDict) -> JsonDict:
        now = self._now()
        wf = {
            "workflow_id": uuid.uuid4().hex, "event_id": event["event_id"], "event_type": event["event_type"],
            "state": "received", "run_id": None, "plan_id": None, "agent_mode": None,
            "llm_requested": _llm_requested(self._agent), "fallback_reason": None, "history": [],
            "needs_review": [], "reasons": [], "approval": None, "plan_summary": None, "error": None,
            "superseded_by": None, "created_ts": now, "updated_ts": now,
            "_x": {"requirements": [], "fingerprint": None, "plan": None, "failed_phase": None, "attempts": 0,
                   "execution": None, "approval_event_id": None, "received_audit_id": event["audit_event_id"]},
        }
        self._db.execute("INSERT INTO workflows(workflow_id, event_id, state, data, created_ts, updated_ts) VALUES (?,?,?,?,?,?)",
                         (wf["workflow_id"], event["event_id"], wf["state"], json.dumps(wf), now, now))
        return wf

    def _supersede_open(self, new_workflow_id: str | None, event_id: str) -> None:
        for old in self._workflows_in(ACTIVE_STATES):
            if old["workflow_id"] == new_workflow_id:
                continue
            plan_id = old["plan_id"]
            approved = old["approval"] is not None
            still_valid = None
            if plan_id and approved:
                self._revoke(old, "workflow superseded")
                try:
                    still_valid = bool(self._svc.is_approval_valid(plan_id))
                except Exception:
                    still_valid = None
            self._audit("workflow_superseded", run_id=old["run_id"], plan_id=plan_id,
                        parent_event_id=(old["history"][-1]["audit_event_id"] if old["history"] else None),
                        inputs={"workflow_id": old["workflow_id"], "superseded_by": new_workflow_id, "event_id": event_id,
                                "previous_state": old["state"], "was_approved": approved},
                        outputs={"approval_valid_after": still_valid})
            old["superseded_by"] = new_workflow_id
            self._transition(old, "superseded", f"superseded by event {event_id}"
                             + (" (approval invalidated)" if approved else ""))

    # ----- applying business events through Treasury --------------------------------------------------------

    def _known_invoice_ids(self) -> set[str]:
        ids = {row["id"] for row in self._svc.list_outstanding_invoices()}
        ids.update(row["invoice_id"] for row in self._svc.get_ledger())
        return ids

    def _document_ids(self) -> set[str]:
        return {row["document_id"] for row in self._svc.list_documents()}

    def _apply(self, etype: str, p: dict) -> JsonDict:
        svc = self._svc
        if etype == "invoice_received":
            if p["invoice_id"] in self._known_invoice_ids():
                raise _Rejected("duplicate_invoice")
            doc = p["document"]
            if doc and doc["document_id"] in self._document_ids():
                raise _Rejected("duplicate_document")
            mutated, result = False, {}
            try:
                if doc:
                    result["document"] = svc.add_document(doc["document_id"], doc["text"], trust=doc["trust"],
                                                          kind="vendor_document")
                    mutated = True
                result["invoice"] = svc.add_invoice(p["invoice_id"], p["vendor"], p["face_cents"])
            except ValidationError as exc:
                raise _Rejected(f"engine_rejected: {_text(exc)}", mutated) from exc
            return result
        if etype == "customer_payment_received":
            return svc.receive_customer_payment(p["amount_cents"], p["reference"])
        if etype == "obligation_detected":
            return svc.add_obligation(p["amount_cents"], p["label"])
        if etype == "contract_updated":
            if p["document_id"] not in self._document_ids():
                raise _Rejected("unknown_document")
            return svc.update_document(p["document_id"], p["text"])
        if etype == "evidence_conflict_detected":
            if p["document_id"] in self._document_ids():
                raise _Rejected("duplicate_document")
            return svc.add_document(p["document_id"], p["text"], trust=p["trust"], kind="vendor_document")
        if etype == "policy_changed":
            return svc.update_policy(**p)
        return self._apply_execution_failure(p)

    def _apply_execution_failure(self, p: dict) -> JsonDict:
        try:
            wf = self._load(p["workflow_id"])
        except ValidationError as exc:
            raise _Rejected("unknown_workflow") from exc
        if wf["state"] in ("failed", "superseded", "rejected"):
            raise _Rejected(f"workflow_not_failable: workflow is already {wf['state']}")
        message = _text(p["reason"] or "payment execution failed")
        wf["error"] = {"code": "payment_execution_failed", "message": message}
        wf["_x"]["failed_phase"] = "external"
        self._transition(wf, "failed", f"payment execution failed (reported): {message}",
                         error_code="payment_execution_failed", status="error")
        return {"workflow_id": wf["workflow_id"], "state": "failed"}

    # ----- state machine --------------------------------------------------------------------------------------

    def _transition(self, wf: JsonDict, to: str, reason: str, *, error_code: str | None = None,
                    status: str = "ok", extra: JsonDict | None = None) -> None:
        frm = wf["state"]
        if to not in _TRANSITIONS[frm]:
            raise RuntimeError(f"illegal workflow transition {frm} -> {to}")
        if to in ("failed", "rejected", "superseded") or (to == "needs_review" and wf["approval"]):
            note = self._revoke(wf, f"workflow {to}")
            reason = f"{reason} ({note})" if note else reason
        reason = _text(reason)
        history = wf["history"]
        parent = history[-1]["audit_event_id"] if history else wf["_x"].get("received_audit_id")
        audit_id = self._audit(
            "workflow_transition", run_id=wf["run_id"], parent_event_id=parent, plan_id=wf["plan_id"], status=status,
            error_code=error_code,
            inputs={"workflow_id": wf["workflow_id"], "event_id": wf["event_id"], "from": frm, "to": to, "reason": reason},
            outputs={"state": to, **(extra or {})})
        ts = self._now()
        history.append({"from": frm, "to": to, "ts": ts, "reason": reason, "audit_event_id": audit_id})
        wf["state"], wf["updated_ts"] = to, ts
        self._save(wf)

    def _fail(self, wf: JsonDict, code: str, error: Any, phase: str = "pipeline") -> bool:
        message = _text(error if isinstance(error, str) else f"{type(error).__name__}: {error}")
        wf["error"] = {"code": code, "message": message}
        wf["_x"]["failed_phase"] = phase
        if "failed" in _TRANSITIONS[wf["state"]]:
            try:
                self._transition(wf, "failed", f"{code}: {message}", error_code=code, status="error",
                                 extra={"error": wf["error"]})
                return False
            except Exception:  # audit unavailable: still persist the failure, never leave it silent
                self._revoke(wf, "workflow failed")
                ts = self._now()
                wf["history"].append({"from": wf["state"], "to": "failed", "ts": ts, "reason": f"{code}: {message}",
                                      "audit_event_id": None})
                wf["state"], wf["updated_ts"] = "failed", ts
        self._save(wf)
        return False

    def _to_review(self, wf: JsonDict, reasons: list[str], entries: list[JsonDict]) -> bool:
        wf["reasons"] = [_text(r) for r in reasons]
        wf["needs_review"] = entries
        wf["_x"]["fingerprint"] = wf["_x"]["fingerprint"] or self._svc.state_fingerprint()
        self._transition(wf, "needs_review", "; ".join(wf["reasons"]), status="needs_review",
                         extra={"reasons": wf["reasons"], "needs_review": entries})
        return False

    def _walk(self, wf: JsonDict, start: str, reason: str, excluding: frozenset[str] = frozenset()) -> None:
        """Run pipeline stages from ``start`` (investigating | optimizing) to a resting state. Never raises."""
        try:
            if start == "investigating":
                wf["reasons"], wf["needs_review"], wf["error"] = [], [], None
                if not self._investigate(wf, reason) or not self._validate_evidence(wf):
                    return
            if not self._optimize(wf, excluding, reason if start == "optimizing" else "evidence validated"):
                return
            self._validate_policy(wf)
        except Exception as exc:  # unexpected bug: surface as a failed (retryable) workflow
            self._fail(wf, "workflow_error", exc)

    # -- stage 1: investigate ------------------------------------------------------------------------------------

    def _focus(self, event: JsonDict) -> list[str] | None:
        """Invoices the event can change the evidence of (None = everything)."""
        payload = event["payload"]
        if event["event_type"] == "invoice_received":
            return [payload["invoice_id"]]
        if isinstance(payload.get("text"), str):
            text = payload["text"]
            return [i["id"] for i in self._svc.list_outstanding_invoices() if i["id"] in text] or None
        return None

    def _context(self, event: JsonDict, focus: list[str] | None) -> JsonDict:
        return {"event": {"event_id": event["event_id"], "type": event["event_type"], "event_type": event["event_type"],
                          "payload": _strip_text(event["payload"])}, "focus_invoice_ids": focus, "reuse": True}

    def _carried_requirements(self, focus: list[str] | None, current_id: str) -> list[JsonDict]:
        """Requirements from earlier workflows for invoices outside the agent's focus (newest wins).

        A focused agent run only proposes requirements for the focus invoices. The rest are carried over; the
        engine still re-verifies every excerpt verbatim at plan time, so a stale carry-over is deferred, not paid.
        """
        if not focus:
            return []
        carried: dict[str, JsonDict] = {}
        rows = self._db.execute("SELECT data FROM workflows WHERE workflow_id != ? ORDER BY seq DESC LIMIT 25",
                                (current_id,)).fetchall()
        for (data,) in rows:
            for req in json.loads(data)["_x"]["requirements"]:
                if req["invoice_id"] not in focus:
                    carried.setdefault(req["invoice_id"], req)
        return list(carried.values())

    def _call_agent(self, tools: Any, context: JsonDict) -> Any:
        if _accepts_context(self._agent):
            return self._agent.run(tools, context=context)
        return self._agent.run(tools)

    def _investigate(self, wf: JsonDict, reason: str) -> bool:
        x = wf["_x"]
        event = self._event(wf["event_id"])
        wf["llm_requested"] = _llm_requested(self._agent)
        try:
            run_id = self._svc.begin_run(trigger=f"event:{wf['event_type']}", actor="workflow",
                                         parent_event_id=event["audit_event_id"])
        except Exception as exc:
            return self._fail(wf, "run_error", exc)
        self._revoke(wf, "workflow re-investigated")  # the old plan (if any) must not stay executable
        wf["run_id"], wf["plan_id"], wf["plan_summary"], wf["approval"] = run_id, None, None, None
        x.update(plan=None, fingerprint=None, execution=None, approval_event_id=None, requirements=[])
        self._transition(wf, "investigating", reason)
        try:
            focus = self._focus(event)
            carried = self._carried_requirements(focus, wf["workflow_id"])
            outstanding = {i["id"] for i in self._svc.list_outstanding_invoices()}
            if focus and not outstanding <= set(focus) | {r["invoice_id"] for r in carried}:
                focus, carried = None, []  # nothing to carry over for some invoice: investigate everything
            result = self._call_agent(self._svc.tools_for_run(run_id), self._context(event, focus))
            self._svc.record_agent_result(run_id, result)
        except Exception as exc:
            return self._fail(wf, "agent_error", exc)
        wf["agent_mode"] = getattr(result, "mode", None)
        wf["fallback_reason"] = None
        if wf["llm_requested"] and wf["agent_mode"] != "llm":
            warning = next((str(w) for w in getattr(result, "warnings", ()) if str(w).startswith(LLM_UNAVAILABLE)), None)
            wf["fallback_reason"] = _text(warning or "LLM requested but replay ran (no reason reported)")
        proposed = [asdict(r) for r in getattr(result, "requirements", ()) if isinstance(r, Requirement)]
        x["requirements"] = proposed + [r for r in carried if r["invoice_id"] not in {p["invoice_id"] for p in proposed}]
        x["agent_warnings"] = [_text(w, 300) for w in getattr(result, "warnings", ())][:20]
        self._save(wf)
        return True

    # -- stage 2: validate evidence ------------------------------------------------------------------------------

    def _blocking(self) -> tuple[list[JsonDict], set[str]]:
        outstanding = {i["id"] for i in self._svc.list_outstanding_invoices()}
        blocking = [f for f in self._svc.document_findings() if f.get("severity") == "blocking"]
        return blocking, {f["invoice_id"] for f in blocking if f.get("invoice_id") in outstanding}

    @staticmethod
    def _entries(blocking: list[JsonDict]) -> list[JsonDict]:
        seen: dict[tuple, JsonDict] = {}
        for f in blocking:  # one entry per (invoice, code), even when several documents are involved
            seen.setdefault((f.get("invoice_id"), f.get("code")),
                            {"invoice_id": f.get("invoice_id"), "code": f.get("code"), "reason": _text(f.get("detail", ""), 300)})
        return list(seen.values())

    def _validate_evidence(self, wf: JsonDict) -> bool:
        x = wf["_x"]
        self._transition(wf, "validating_evidence", f"agent proposed {len(x['requirements'])} requirement(s) "
                         f"({wf['agent_mode']} mode)")
        outstanding = [i["id"] for i in self._svc.list_outstanding_invoices()]
        blocking, blocked = self._blocking()
        proposed = {r["invoice_id"] for r in x["requirements"]}
        entries = self._entries(blocking)
        reasons: list[str] = []
        if outstanding and not proposed:
            warned = "; ".join(x.get("agent_warnings", [])[:3])
            reasons.append("the agent produced no requirements" + (f" ({warned})" if warned else ""))
            entries += [{"invoice_id": i, "code": "no_requirements", "reason": "no requirement was proposed"}
                        for i in outstanding if i not in blocked]
        elif blocked and not [i for i in outstanding if i not in blocked and i in proposed]:
            reasons.append("blocking evidence findings leave no payable invoice")
        if not reasons:
            return True
        reasons += [f"{e['code']}: {e['reason']}" for e in entries if e["code"] != "no_requirements"][:10]
        return self._to_review(wf, reasons, entries)

    # -- stage 3: optimize ---------------------------------------------------------------------------------------

    def _plan_kwargs(self) -> JsonDict:
        try:
            return {"defer_invalid": True} if "defer_invalid" in inspect.signature(self._svc.plan).parameters else {}
        except (TypeError, ValueError):
            return {}

    def _optimize(self, wf: JsonDict, excluding: frozenset[str], reason: str) -> bool:
        x = wf["_x"]
        self._transition(wf, "optimizing", reason)
        outstanding = {i["id"] for i in self._svc.list_outstanding_invoices()}
        reqs = [Requirement(**d) for d in x["requirements"] if d["invoice_id"] in outstanding and d["invoice_id"] not in excluding]
        try:
            view = self._svc.plan(reqs, run_id=wf["run_id"], **self._plan_kwargs())
        except ValidationError as exc:
            return self._to_review(wf, [f"plan rejected by the engine: {_text(exc)}"], self._entries(self._blocking()[0]))
        except Exception as exc:
            return self._fail(wf, "optimize_error", exc)
        wf["plan_id"] = view["plan_id"]
        x["plan"] = _jsonable(view)
        x["fingerprint"] = view.get("fingerprint") or self._svc.state_fingerprint()
        wf["plan_summary"] = {"total_cents": view["total_cents"],
                              "payments": [p["invoice_id"] for p in view["payments"]],
                              "deferred": [d["invoice_id"] for d in view["deferred"]]}
        if "needs_review" in view:
            wf["needs_review"] = [{"invoice_id": n.get("invoice_id"), "code": n.get("code"),
                                   "reason": _text(n.get("reason", ""), 300)} for n in view["needs_review"] or []]
        else:  # engine without PlanView.needs_review: derive from blocking findings of unpaid invoices
            paid = set(wf["plan_summary"]["payments"])
            wf["needs_review"] = [e for e in self._entries(self._blocking()[0]) if e["invoice_id"] not in paid]
        self._save(wf)
        return True

    # -- stage 4: validate policy --------------------------------------------------------------------------------

    def _validate_policy(self, wf: JsonDict) -> bool:
        x = wf["_x"]
        self._transition(wf, "validating_policy", f"plan {wf['plan_id']} created; checking fingerprint, decision "
                         "replay and blocking findings")
        if self._svc.state_fingerprint() != x["fingerprint"]:
            return self._fail(wf, "plan_stale", "financial state changed between planning and policy validation")
        replay = self._svc.replay_decision(wf["plan_id"])
        if not replay.get("matches"):
            return self._to_review(wf, ["the recomputed optimizer decision does not match the recorded one: "
                                        + _text("; ".join(map(str, replay.get("differences", []))) or "no detail")],
                                   wf["needs_review"])
        _, blocked = self._blocking()
        unhandled = sorted(blocked & set(wf["plan_summary"]["payments"]))
        if unhandled:
            return self._to_review(wf, [f"blocking evidence finding not handled for: {', '.join(unhandled)}"],
                                   wf["needs_review"])
        self._transition(wf, "awaiting_authorization",
                         "policy checks passed; waiting for explicit approval (nothing is executed automatically)")
        return True

    # ----- public: human actions ------------------------------------------------------------------------------

    def approve(self, workflow_id: str, approver: str) -> JsonDict:
        """Record approval of this workflow's exact plan. Does not execute."""
        with self._lock:
            wf = self._load(workflow_id)
            if wf["state"] != "awaiting_authorization":
                raise ValidationError(f"only a workflow in awaiting_authorization can be approved (state: {wf['state']})")
            if not isinstance(approver, str) or not approver.strip():
                raise ValidationError("approver must be a non-empty string")
            approver = _text(approver, 200)
            plan_id = wf["plan_id"]
            if wf["approval"] and self._svc.is_approval_valid(plan_id):
                return self._view(wf)
            if self._svc.state_fingerprint() != wf["_x"]["fingerprint"]:
                raise ValidationError("plan_stale: financial state changed since the plan was created; retry to replan")
            receipt = self._svc.approve(plan_id, approver)
            if not self._svc.is_approval_valid(plan_id):
                raise ValidationError("approval_invalidated: the approval was not recorded for the current plan")
            wf["approval"] = {"approver": _text(receipt.get("approver", approver), 200),
                              "ts": receipt.get("ts") or self._now()}
            wf["_x"]["approval_event_id"] = receipt.get("event_id")
            wf["updated_ts"] = self._now()
            self._save(wf)
            self._audit("workflow_approved", run_id=wf["run_id"], plan_id=plan_id, actor=approver,
                        parent_event_id=receipt.get("event_id"),
                        inputs={"workflow_id": wf["workflow_id"], "plan_id": plan_id, "approver": approver})
            return self._view(wf)

    def reject(self, workflow_id: str, approver: str, reason: str = "") -> JsonDict:
        with self._lock:
            wf = self._load(workflow_id)
            if wf["state"] != "awaiting_authorization":
                raise ValidationError(f"only a workflow in awaiting_authorization can be rejected (state: {wf['state']})")
            if not isinstance(approver, str) or not approver.strip():
                raise ValidationError("approver must be a non-empty string")
            self._transition(wf, "rejected", f"rejected by {_text(approver, 200)}" + (f": {_text(reason)}" if reason else ""))
            return self._view(wf)

    def _revoke(self, wf: JsonDict, why: str) -> str | None:
        """Withdraw any live service approval for this workflow's plan. Never raises (cleanup path).

        Returns a short note for the history reason, or None when there was nothing to revoke. A plan the service
        does not know (e.g. after a service restart) simply has no approval left to revoke.
        """
        plan_id = wf["plan_id"]
        revoke = getattr(self._svc, "revoke_approval", None)
        if not plan_id or not callable(revoke):
            return None
        try:
            others = self._workflows_in(("awaiting_authorization", "executing", "reconciling"))
            if any(o["plan_id"] == plan_id and o["workflow_id"] != wf["workflow_id"] for o in others):
                return None  # another live workflow holds the same plan; its approval is not ours to withdraw
            result = revoke(plan_id, why)
        except ValidationError:
            return "no approval to revoke: the service does not know this plan"
        except Exception as exc:
            return f"approval revocation failed ({type(exc).__name__})"
        return "approval revoked" if isinstance(result, dict) and result.get("revoked") else None

    def resolve_review(self, workflow_id: str, resolver: str, action: str) -> JsonDict:
        """``proceed_excluding``: plan again without the flagged invoices; ``dismiss``: close the workflow."""
        with self._lock:
            wf = self._load(workflow_id)
            if wf["state"] != "needs_review":
                raise ValidationError(f"only a workflow in needs_review can be resolved (state: {wf['state']})")
            if action not in ("proceed_excluding", "dismiss"):
                raise ValidationError("action must be 'proceed_excluding' or 'dismiss'")
            if not isinstance(resolver, str) or not resolver.strip():
                raise ValidationError("resolver must be a non-empty string")
            resolver = _text(resolver, 200)
            excluded = sorted({n["invoice_id"] for n in wf["needs_review"] if n.get("invoice_id")})
            self._audit("workflow_review_resolved", run_id=wf["run_id"], actor=resolver, plan_id=wf["plan_id"],
                        inputs={"workflow_id": wf["workflow_id"], "action": action, "resolver": resolver,
                                "excluded_invoice_ids": excluded})
            if action == "dismiss":
                self._transition(wf, "rejected", f"review dismissed by {resolver}")
            elif wf["_x"]["fingerprint"] != self._svc.state_fingerprint():
                self._walk(wf, "investigating", f"review resolved by {resolver}, but the state changed: re-investigating")
            else:
                wf["reasons"], wf["error"] = [], None
                self._walk(wf, "optimizing", f"review resolved by {resolver}: proceed excluding "
                           f"{', '.join(excluded) or 'nothing'}", frozenset(excluded))
            return self._view(self._load(workflow_id))

    # ----- execution ------------------------------------------------------------------------------------------

    def execute(self, workflow_id: str) -> JsonDict:
        """Execute an approved workflow: ``run_key`` is the workflow id, so repeating it never pays twice.

        Returns ``{workflow_id, state, payments, cash_after_cents, replayed, workflow}``. Refusals and failures
        raise ``ValidationError`` after the workflow has been moved to ``failed`` where applicable.
        """
        with self._lock:
            wf = self._load(workflow_id)
            if wf["state"] == "completed" and wf["_x"].get("execution"):
                return self._execution_result(wf, replayed=True)
            if wf["state"] != "awaiting_authorization":
                raise ValidationError(f"only an approved workflow in awaiting_authorization can be executed (state: {wf['state']})")
            self._guard_execution(wf)
            return self._perform_execution(wf)

    def _guard_execution(self, wf: JsonDict) -> None:
        """Raise unless this workflow was approved, the approval is still valid and the plan is current."""
        problem = None
        if not wf["approval"]:
            problem = ("approval_required", "approve this workflow's plan before executing")
        elif not self._svc.is_approval_valid(wf["plan_id"]):
            problem = ("approval_invalidated", "the approval is no longer valid because inputs changed after it was given")
        elif self._svc.state_fingerprint() != wf["_x"]["fingerprint"]:
            problem = ("plan_stale", "financial state changed since the plan was created")
        if problem:
            code, message = problem
            self._audit("workflow_execution_refused", run_id=wf["run_id"], plan_id=wf["plan_id"], status="rejected",
                        error_code=code, inputs={"workflow_id": wf["workflow_id"]}, outputs={"reason": message})
            if code == "approval_required":
                raise ValidationError(f"{code}: {message}")
            wf["error"] = {"code": code, "message": message}
            wf["_x"]["failed_phase"] = "execution"
            self._transition(wf, "failed", f"{code}: {message}", error_code=code, status="error",
                             extra={"error": wf["error"]})
            raise ValidationError(f"{code}: {message}; retry the workflow to replan")

    def _perform_execution(self, wf: JsonDict) -> JsonDict:
        self._transition(wf, "executing", f"approved by {wf['approval']['approver']}; run_key={wf['workflow_id']}")
        try:
            result = self._svc.execute(wf["plan_id"], wf["workflow_id"])
        except Exception as exc:
            message = _text(exc)
            code = _error_code(message, "execution_error")
            wf["error"] = {"code": code, "message": message}
            wf["_x"]["failed_phase"] = "execution"
            self._transition(wf, "failed", f"{code}: {message}", error_code=code, status="error", extra={"error": wf["error"]})
            raise ValidationError(f"execution failed ({code}): {message}") from exc
        return self._reconcile(wf, result)

    def _run_rows(self, wf: JsonDict) -> list[JsonDict]:
        prefix = f"{wf['workflow_id']}:"
        return [r for r in self._svc.get_ledger() if str(r.get("idempotency_key", "")).startswith(prefix)]

    def _ledger_problem(self, wf: JsonDict, rows: list[JsonDict]) -> str | None:
        planned = {p["invoice_id"]: p["amount_cents"] for p in (wf["_x"]["plan"] or {}).get("payments", [])}
        got = {r["invoice_id"]: r for r in rows}
        if set(got) != set(planned) or len(got) != len(rows):
            return f"ledger invoices {sorted(got)} differ from planned {sorted(planned)}"
        for invoice_id, row in got.items():
            if row["amount_cents"] != planned[invoice_id] or row["sandbox"] is not True \
                    or row["idempotency_key"] != f"{wf['workflow_id']}:{invoice_id}":
                return f"ledger row for {invoice_id} does not match the plan"
        for before, after in zip(rows, rows[1:]):
            if before["balance_after_cents"] - after["amount_cents"] != after["balance_after_cents"]:
                return "ledger balance chain is inconsistent"
        return None

    def _reconcile(self, wf: JsonDict, result: JsonDict) -> JsonDict:
        self._transition(wf, "reconciling", "service executed the plan; reconciling against the ledger")
        rows = self._run_rows(wf)
        problem = self._ledger_problem(wf, rows)
        if not problem and rows and result.get("cash_after_cents") != rows[-1]["balance_after_cents"]:
            problem = "cash after execution does not equal the last ledger balance"
        if problem:
            wf["error"] = {"code": "reconciliation_failed", "message": problem}
            wf["_x"]["failed_phase"] = "execution"
            self._transition(wf, "failed", f"reconciliation_failed: {problem}", error_code="reconciliation_failed",
                             status="error", extra={"error": wf["error"]})
            raise ValidationError(f"reconciliation_failed: {problem}")
        wf["error"] = None
        wf["_x"]["execution"] = {"payments": rows, "cash_after_cents": result["cash_after_cents"],
                                 "replayed": bool(result.get("replayed"))}
        self._transition(wf, "completed", f"{len(rows)} payment(s) reconciled with the ledger")
        return self._execution_result(wf, replayed=bool(result.get("replayed")))

    def _execution_result(self, wf: JsonDict, replayed: bool) -> JsonDict:
        done = wf["_x"]["execution"]
        return {"workflow_id": wf["workflow_id"], "state": wf["state"], "payments": copy.deepcopy(done["payments"]),
                "cash_after_cents": done["cash_after_cents"], "replayed": replayed, "workflow": self._view(wf)}

    # ----- retry and recovery ---------------------------------------------------------------------------------

    def _newer_workflow(self, wf: JsonDict) -> str | None:
        row = self._db.execute(
            "SELECT workflow_id FROM workflows WHERE seq > (SELECT seq FROM workflows WHERE workflow_id=?) "
            "AND state NOT IN ('rejected','superseded') ORDER BY seq LIMIT 1", (wf["workflow_id"],)).fetchone()
        return row[0] if row else None

    def retry(self, workflow_id: str) -> JsonDict:
        """Re-run a failed / needs_review / stale workflow.

        A failure after the plan was approved is retried by re-executing idempotently (``run_key`` = workflow id)
        while the approval and plan are still valid, or by reconciling payments the ledger already holds;
        otherwise (and for every pre-approval failure) the workflow is re-investigated and re-planned.
        """
        with self._lock:
            wf = self._load(workflow_id)
            x = wf["_x"]
            state = wf["state"]
            stale = state == "awaiting_authorization" and self._svc.state_fingerprint() != x["fingerprint"]
            if state not in ("failed", "needs_review") and not stale:
                raise ValidationError(f"retry applies to failed or needs_review workflows (state: {state})")
            x["attempts"] += 1
            self._audit("workflow_retry", run_id=wf["run_id"], plan_id=wf["plan_id"],
                        inputs={"workflow_id": wf["workflow_id"], "state": state, "attempt": x["attempts"],
                                "failed_phase": x["failed_phase"]})
            if state == "failed" and x["failed_phase"] == "execution" and wf["plan_id"]:
                planned = (x["plan"] or {}).get("payments", [])
                rows = self._run_rows(wf)
                if rows and len(rows) == len(planned):
                    self._transition(wf, "reconciling", f"retry #{x['attempts']}: the ledger already holds the payments")
                    self._finish_from_ledger(wf, rows)
                    return self._view(self._load(workflow_id))
                if rows:
                    raise ValidationError("partial_execution: the ledger holds only some of the planned payments; manual review needed")
                if wf["approval"] and self._svc.is_approval_valid(wf["plan_id"]) \
                        and self._svc.state_fingerprint() == x["fingerprint"]:
                    self._transition(wf, "executing", f"retry #{x['attempts']}: re-executing idempotently, run_key={wf['workflow_id']}")
                    try:
                        result = self._svc.execute(wf["plan_id"], wf["workflow_id"])
                    except Exception as exc:
                        message = _text(exc)
                        code = _error_code(message, "execution_error")
                        wf["error"] = {"code": code, "message": message}
                        self._transition(wf, "failed", f"{code}: {message}", error_code=code, status="error", extra={"error": wf["error"]})
                        raise ValidationError(f"execution failed ({code}): {message}") from exc
                    self._reconcile(wf, result)
                    return self._view(self._load(workflow_id))
            newer = self._newer_workflow(wf)
            if newer:
                raise ValidationError(f"workflow {newer} has replaced this one; retry or act on that workflow instead")
            self._walk(wf, "investigating", f"retry #{x['attempts']}: re-investigating and replanning")
            return self._view(self._load(workflow_id))

    def _finish_from_ledger(self, wf: JsonDict, rows: list[JsonDict]) -> None:
        """reconciling -> completed using only what the ledger holds (no service.execute call)."""
        problem = self._ledger_problem(wf, rows)
        if problem:
            wf["error"] = {"code": "reconciliation_failed", "message": problem}
            self._transition(wf, "failed", f"reconciliation_failed: {problem}", error_code="reconciliation_failed",
                             status="error", extra={"error": wf["error"]})
            return
        wf["error"] = None
        cash = rows[-1]["balance_after_cents"] if rows else self._svc.get_cash_position()["cash_cents"]
        wf["_x"]["execution"] = {"payments": rows, "cash_after_cents": cash, "replayed": True}
        self._transition(wf, "completed", f"{len(rows)} payment(s) reconciled with the ledger")

    def recover(self) -> list[str]:
        """Resolve work left behind by a crash/restart. Returns the recovered workflow ids.

        Events caught between claim and mutation are marked rejected (the outcome is unknown, so they are never
        re-applied); workflows stuck before ``awaiting_authorization`` are re-run from ``investigating`` (only the
        newest one; older ones are superseded); ``executing``/``reconciling`` are resolved from the service ledger
        and never re-pay.
        """
        with self._lock:
            recovered: list[str] = []
            for row in self._db.execute("SELECT event_id, applied FROM events WHERE status='processing' ORDER BY seq").fetchall():
                if row[1]:
                    self._audit("workflow_recovered", inputs={"event_id": row[0], "action": "resume event after mutation"})
                    result = self._continue_event(row[0])
                    if result["workflow"]:
                        recovered.append(result["workflow"]["workflow_id"])
                else:
                    self._reject_event(row[0], "interrupted: the outcome of applying this event is unknown; "
                                       "it was not re-applied, resubmit with a new idempotency_key", False)
            stuck = self._workflows_in(PIPELINE_STATES)
            for wf in stuck[-1:]:
                self._supersede_open(wf["workflow_id"], wf["event_id"])  # every older open workflow is stale
                wf = self._load(wf["workflow_id"])
                self._audit("workflow_recovered", run_id=wf["run_id"],
                            inputs={"workflow_id": wf["workflow_id"], "state_at_recovery": wf["state"],
                                    "action": "re-run from investigating"})
                self._walk(wf, "investigating", f"recovered after restart (was {wf['state']}): re-running from investigating")
                recovered.append(wf["workflow_id"])
            for wf in self._workflows_in(("executing", "reconciling")):
                self._recover_execution(wf)
                recovered.append(wf["workflow_id"])
            return recovered

    def _recover_execution(self, wf: JsonDict) -> None:
        planned = (wf["_x"]["plan"] or {}).get("payments", [])
        rows = self._run_rows(wf)
        self._audit("workflow_recovered", run_id=wf["run_id"], plan_id=wf["plan_id"],
                    inputs={"workflow_id": wf["workflow_id"], "state_at_recovery": wf["state"],
                            "ledger_rows": len(rows), "planned_payments": len(planned),
                            "action": "resolve from ledger, never re-pay"})
        wf["_x"]["failed_phase"] = "execution"
        if rows and len(rows) != len(planned):
            wf["error"] = {"code": "partial_execution", "message": "the ledger holds only some planned payments"}
            self._transition(wf, "failed", "recovery: partial_execution", error_code="partial_execution", status="error",
                             extra={"error": wf["error"]})
        elif planned and not rows:
            wf["error"] = {"code": "execution_interrupted",
                           "message": "no payments were found in the ledger; nothing was paid and nothing is re-executed automatically"}
            self._transition(wf, "failed", "recovery: execution_interrupted (no payments in the ledger)",
                             error_code="execution_interrupted", status="error", extra={"error": wf["error"]})
        else:
            if wf["state"] == "executing":
                self._transition(wf, "reconciling", "recovery: reconciling against the ledger")
            self._finish_from_ledger(wf, rows)
