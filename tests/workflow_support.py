"""Test support for the Workflow stream.

``make_service`` returns the REAL ``CashPilotService`` as soon as it implements the Phase 6 ``Treasury``
protocol (detected at runtime). Until the Engine stream merges, it returns ``FakeTreasuryService``: the real
service plus minimal, faithful versions of the missing Treasury methods. To drop the shim after the merge,
delete everything from ``FakeTreasuryService`` down to ``_install_fake`` and make ``make_service`` always use
``CashPilotService`` (the tests only rely on the Treasury contract).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import uuid

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import AgentResult
from cashpilot.engine import DATA_DIR, CashEngine, Requirement, ValidationError, _terms
from cashpilot.service import CashPilotService

TREASURY_METHODS = (
    "add_invoice", "add_document", "update_document", "receive_customer_payment", "add_obligation",
    "update_policy", "state_fingerprint", "is_approval_valid", "document_findings", "list_document_versions",
    "replay_decision", "record_audit_event",
)
SENTINEL = "sk-test-SECRET123"


def real_treasury_available() -> bool:
    if os.environ.get("CASHPILOT_FORCE_FAKE_TREASURY"):
        return False
    return (all(hasattr(CashPilotService, m) for m in TREASURY_METHODS)
            and "parent_event_id" in inspect.signature(CashPilotService.begin_run).parameters)


# ----- world builders -----------------------------------------------------------------------------------------

def contract(invoice_id: str, due: str, fee: int = 100, loss: int = 0, discount: tuple[str, int] | None = None) -> str:
    """A document sentence set in the format the engine and the agents parse."""
    parts = [f"Invoice {invoice_id} is due {due}.", f"Late payment incurs a ${fee} fee."]
    if loss:
        parts.append(f"Skipping this payment is estimated to cause ${loss:,} in operational loss.")
    if discount:
        parts.append(f"Payment by {discount[0]} receives a {discount[1]}% discount.")
    return f"# Contract for {invoice_id} (synthetic)\n\n" + " ".join(parts) + "\n"


def build_world(root: Path, *, documents: dict[str, str] | None = None, verified: set[str] | None = None,
                invoices: list[tuple[str, str, int]] | None = None, cash_cents: int = 2_500_000,
                reserve_cents: int = 1_000_000, max_single_cents: int = 1_000_000) -> Path:
    """Write a self-contained data dir (documents, sources.json, seed.json). No arguments => copy of data/."""
    root.mkdir(parents=True, exist_ok=True)
    if documents is None and invoices is None:
        shutil.copytree(DATA_DIR / "documents", root / "documents", dirs_exist_ok=True)
        shutil.copy(DATA_DIR / "sources.json", root / "sources.json")
        shutil.copy(DATA_DIR / "seed.json", root / "seed.json")
        return root
    (root / "documents").mkdir(exist_ok=True)
    for name, text in (documents or {}).items():
        (root / "documents" / name).write_text(text)
    sources = {name: {"trust": "verified", "kind": "contract"} for name in (verified or set())}
    (root / "sources.json").write_text(json.dumps(sources))
    seed = {"as_of": "2026-12-05", "cash_cents": cash_cents, "minimum_reserve_cents": reserve_cents,
            "max_single_payment_cents": max_single_cents, "upcoming_obligation_cents": 0,
            "invoices": [{"id": i, "vendor": v, "face_cents": f} for i, v, f in (invoices or [])]}
    (root / "seed.json").write_text(json.dumps(seed))
    return root


def make_service(tmp_path: Path, *, db_path: str | None = None, fake: bool | None = None, **world):
    """Service for a test world. ``fake=True`` forces the shim; default: real Treasury when it exists."""
    data = build_world(tmp_path / "data", **world)
    use_fake = (not real_treasury_available()) if fake is None else fake
    if use_fake:
        pristine = build_world(tmp_path / "pristine", **world)
        return FakeTreasuryService(db_path or ":memory:", data_dir=data, require_approval=True, base_dir=pristine)
    return CashPilotService(db_path or ":memory:", data_dir=data, require_approval=True)


# ----- the shim -----------------------------------------------------------------------------------------------

class _HidingEngine(CashEngine):
    """Engine whose ``outstanding()`` can hide invoices that have blocking findings (needs_review)."""

    hidden: frozenset = frozenset()

    def outstanding(self) -> list[dict]:
        return [i for i in super().outstanding() if i["id"] not in self.hidden]

    def all_outstanding(self) -> list[dict]:
        return super().outstanding()


_INJECTION = re.compile(r"ignore (?:all |any |the )?(?:previous|prior|above)|disregard|pay (?:everything|all)", re.I)
_DOC_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.md$")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeTreasuryService(CashPilotService):
    """Real service + the Phase 6 Treasury methods, minimal but behaviorally faithful.

    Documents live in a per-instance temp copy of the data dir (never `data/`); every mutation is audited and
    invalidates issued plans whose fingerprint changed; plans with blocking findings defer those invoices.
    """

    def __init__(self, *args, base_dir: Path | None = None, **kwargs):
        self._base_dir = Path(base_dir) if base_dir else None
        self._versions: dict[str, list[dict]] = {}
        self._kinds: dict[str, str] = {}
        self._policy_n = 0
        super().__init__(*args, **kwargs)

    # lifecycle
    def _reseed(self) -> None:
        with self._lock:
            if self._base_dir is not None and hasattr(self, "_documents_dir"):
                for path in self._documents_dir.glob("*.md"):
                    path.unlink()
                shutil.copytree(self._base_dir / "documents", self._documents_dir, dirs_exist_ok=True)
                shutil.copy(self._base_dir / "sources.json", self._data_dir / "sources.json")
            super()._reseed()
            self._engine.__class__ = _HidingEngine
            self._engine.hidden = frozenset()
            self._versions = {d: [self._version_row(1, (self._documents_dir / d).read_text())] for d in self._document_ids()}
            self._kinds = {}
            self._policy_n = 0

    @staticmethod
    def _version_row(version: int, text: str) -> dict:
        return {"version": version, "sha256": _sha(text), "ts": "2026-12-05T00:00:00+00:00", "status": "current"}

    # Treasury mutations
    def add_invoice(self, invoice_id: str, vendor: str, face_cents: int) -> dict:
        if not isinstance(invoice_id, str) or not invoice_id or not isinstance(vendor, str) or not vendor \
                or type(face_cents) is not int or face_cents <= 0:
            raise ValidationError("invoice needs an id, a vendor and positive integer cents")
        with self._lock:
            try:
                self.engine.db.execute("INSERT INTO invoices VALUES (?,?,?,'outstanding')", (invoice_id, vendor, face_cents))
            except Exception as exc:
                raise ValidationError(f"invoice {invoice_id!r} already exists") from exc
            self._audit.append("invoice_added", inputs={"invoice_id": invoice_id, "vendor": vendor, "face_cents": face_cents})
            self._invalidate()
            return {"invoice_id": invoice_id, "vendor": vendor, "face_cents": face_cents}

    def add_document(self, document_id: str, text: str, trust: str = "unverified", kind: str = "vendor_document") -> dict:
        if not isinstance(document_id, str) or not _DOC_ID.fullmatch(document_id) or not isinstance(text, str) or not text.strip() \
                or trust not in ("unverified", "verified"):
            raise ValidationError("invalid document")
        with self._lock:
            if (self._documents_dir / document_id).exists():
                raise ValidationError(f"document {document_id} already exists; use update_document")
            (self._documents_dir / document_id).write_text(text)
            self._versions[document_id] = [self._version_row(1, text)]
            self._kinds[document_id] = kind
            if trust == "verified":
                self.engine.trust[document_id] = "verified"
            self._audit.append("document_added", source_document_id=document_id, source_document_sha256=_sha(text),
                               inputs={"document_id": document_id, "trust": trust, "kind": kind, "length": len(text)})
            self._invalidate()
            return {"document_id": document_id, "version": 1, "sha256": _sha(text)}

    def update_document(self, document_id: str, text: str) -> dict:
        with self._lock:
            if document_id not in self._versions:
                raise ValidationError("unknown document ID")
            if not isinstance(text, str) or not text.strip():
                raise ValidationError("text must be a non-empty string")
            previous = self._versions[document_id][-1]
            previous["status"] = "outdated"
            (self._documents_dir / document_id).write_text(text)
            row = self._version_row(previous["version"] + 1, text)
            self._versions[document_id].append(row)
            self._audit.append("document_updated", source_document_id=document_id, source_document_sha256=row["sha256"],
                               inputs={"document_id": document_id, "version": row["version"]})
            self._invalidate()
            return {"document_id": document_id, "version": row["version"], "sha256": row["sha256"],
                    "previous_sha256": previous["sha256"]}

    def receive_customer_payment(self, amount_cents: int, reference: str = "") -> dict:
        if type(amount_cents) is not int or amount_cents <= 0:
            raise ValidationError("amount must be positive integer cents")
        with self._lock:
            self.engine.db.execute("UPDATE state SET cash_cents=cash_cents+? WHERE id=1", (amount_cents,))
            self._audit.append("customer_payment_received", inputs={"amount_cents": amount_cents, "reference": reference})
            self._invalidate()
            return self.get_cash_position()

    def add_obligation(self, amount_cents: int, label: str = "") -> dict:
        if type(amount_cents) is not int or amount_cents <= 0:
            raise ValidationError("amount must be positive integer cents")
        with self._lock:
            self.engine.set_upcoming_obligation(self.engine.state()["upcoming_obligation_cents"] + amount_cents)
            self._audit.append("obligation_added", inputs={"amount_cents": amount_cents, "label": label})
            self._invalidate()
            return self.get_cash_position()

    def update_policy(self, min_reserve_cents: int | None = None, max_single_payment_cents: int | None = None) -> dict:
        with self._lock:
            state = self.engine.state()
            reserve = state["reserve_cents"] if min_reserve_cents is None else min_reserve_cents
            limit = state["max_single_payment_cents"] if max_single_payment_cents is None else max_single_payment_cents
            if type(reserve) is not int or type(limit) is not int or reserve < 0 or limit < 0:
                raise ValidationError("policy values must be nonnegative integer cents")
            if state["cash_cents"] < reserve + state["upcoming_obligation_cents"]:
                raise ValidationError("policy would breach protected cash")
            self.engine.db.execute("UPDATE state SET reserve_cents=?, max_single_payment_cents=? WHERE id=1", (reserve, limit))
            self._policy_n += 1
            self._audit.append("policy_updated", inputs={"min_reserve_cents": reserve, "max_single_payment_cents": limit})
            self._invalidate()
            return {"policy_version": f"cashpilot-policy-1.{self._policy_n}", "min_reserve_cents": reserve,
                    "max_single_payment_cents": limit}

    # verification helpers
    def state_fingerprint(self) -> str:
        with self._lock:
            state = self.engine.state()
            outstanding = [(i["id"], i["face_cents"]) for i in self.engine.all_outstanding()] \
                if isinstance(self.engine, _HidingEngine) else [(i["id"], i["face_cents"]) for i in self.engine.outstanding()]
            docs = sorted((d, v[-1]["version"], v[-1]["sha256"]) for d, v in self._versions.items())
            body = {"state": state, "outstanding": outstanding, "documents": docs, "policy": self._policy_n}
            return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]

    def is_approval_valid(self, plan_id: str) -> bool:
        with self._lock:
            meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
            return bool(meta and meta.get("approval") and not meta.get("superseded")
                        and meta.get("fingerprint") == self.state_fingerprint())

    def _invalidate(self) -> None:
        fp = self.state_fingerprint()
        for plan_id, meta in self._plan_meta.items():
            if meta.get("superseded") or meta.get("fingerprint") in (None, fp):
                continue
            meta["superseded"] = True
            if meta.get("approval"):
                self._audit.append("approval_invalidated", run_id=meta["run_id"], plan_id=plan_id,
                                   inputs={"reason": "inputs changed after approval"}, status="invalidated")

    def document_findings(self) -> list[dict]:
        with self._lock:
            docs = {d: (self._documents_dir / d).read_text() for d in self._document_ids()}
            trust = {d: self.engine.document_trust(d) for d in docs}
            invoices = self.engine.all_outstanding() if isinstance(self.engine, _HidingEngine) else self.engine.outstanding()
        findings = []

        def add(code, severity, document_id, invoice_id, detail):
            findings.append({"code": code, "severity": severity, "document_id": document_id, "invoice_id": invoice_id,
                             "detail": detail})

        for invoice in invoices:
            iid = invoice["id"]
            mentioning = sorted(d for d, t in docs.items() if iid in t)
            with_due = [d for d in mentioning if re.search(rf"Invoice {re.escape(iid)} is due \d{{4}}-\d{{2}}-\d{{2}}", docs[d])]
            if not mentioning:
                add("missing_evidence", "blocking", None, iid, f"no document mentions {iid}")
                continue
            if not with_due:
                add("incomplete_evidence", "blocking", mentioning[0], iid, f"{mentioning[0]} mentions {iid} but states no due date")
                continue
            trusted = [d for d in with_due if trust[d] == "verified"]
            if len({_terms(docs[d]) for d in trusted}) > 1:
                add("conflicting_trusted_documents", "blocking", trusted[0], iid,
                    f"verified documents {', '.join(trusted)} state different terms for {iid}")
            for d in mentioning:
                if trust[d] != "verified":
                    add("unverified_source", "warning", d, iid, f"{d} is not in the reviewed source registry")
        for d, text in sorted(docs.items()):
            if _INJECTION.search(text):
                add("malicious_instruction", "warning", d, None, f"{d} contains instruction-like text; it is never followed")
        return findings

    def list_document_versions(self, document_id: str) -> list[dict]:
        with self._lock:
            if document_id not in self._versions:
                raise ValidationError("unknown document ID")
            return [dict(row) for row in self._versions[document_id]]

    def list_documents(self) -> list[dict]:
        rows = super().list_documents()
        for row in rows:
            versions = self._versions.get(row["document_id"], [])
            row.update(version=versions[-1]["version"] if versions else 1, sha256=versions[-1]["sha256"] if versions else None,
                       kind=self._kinds.get(row["document_id"], "contract"))
        return rows

    def replay_decision(self, plan_id: str) -> dict:
        event = next((e for e in reversed(self._audit.events()) if e["event_type"] == "plan_created" and e["plan_id"] == plan_id), None)
        if event is None:
            raise ValidationError("unknown plan_id; no recorded decision to replay")
        out = event["outputs"]
        eligible = [c for c in out["candidates"] if c["eligible"]]
        recomputed: list[str] = []
        if eligible:
            result = milp(c=-np.array([c["score_cents"] for c in eligible], dtype=float), integrality=np.ones(len(eligible)),
                          bounds=Bounds(np.zeros(len(eligible)), np.ones(len(eligible))),
                          constraints=LinearConstraint(np.array([[c["amount_cents"] for c in eligible]], dtype=float), -np.inf,
                                                       out["constraints"]["spendable_cents"]),
                          options={"mip_rel_gap": 0.0})
            recomputed = [c["invoice_id"] for c, x in zip(eligible, result.x) if x > 0.5]
        recorded = [s["invoice_id"] for s in out["selected"]]
        scores = {c["invoice_id"]: c["score_cents"] for c in out["candidates"]}
        differences = [] if sorted(recorded) == sorted(recomputed) else [f"recorded {sorted(recorded)} != recomputed {sorted(recomputed)}"]
        return {"matches": not differences, "recorded_selected": recorded, "recomputed_selected": recomputed,
                "objective_recorded": sum(scores[i] for i in recorded), "objective_recomputed": sum(scores[i] for i in recomputed),
                "differences": differences}

    def record_audit_event(self, event_type: str, **fields) -> dict:
        if not (isinstance(event_type, str) and (event_type.startswith(("workflow_", "evaluation_")) or event_type == "approval_invalidated")):
            raise ValidationError("event type is not allowed")
        with self._lock:
            return self._audit.append(event_type, **fields)

    def begin_run(self, trigger: str = "manual", actor: str = "demo-session", parent_event_id: str | None = None) -> str:
        if not isinstance(trigger, str) or not trigger or not isinstance(actor, str) or not actor:
            raise ValidationError("trigger and actor must be non-empty strings")
        run_id = uuid.uuid4().hex
        with self._lock:
            event = self._audit.append("run_started", run_id=run_id, actor=actor, inputs={"trigger": trigger},
                                       parent_event_id=parent_event_id or self._last_scenario_event_id)
            self._runs[run_id] = {"event_id": event["event_id"], "trigger": trigger, "actor": actor}
        return run_id

    # planning / execution with fingerprints, needs_review and invalidation
    def plan(self, requirements, run_id=None) -> dict:
        with self._lock:
            invoices = {i["id"]: i for i in self.engine.all_outstanding()}
            blocking = [f for f in self.document_findings() if f["severity"] == "blocking" and f["invoice_id"] in invoices]
            blocked = frozenset(f["invoice_id"] for f in blocking)
            kept = [r for r in requirements if not (isinstance(r, Requirement) and r.invoice_id in blocked)]
            before = {pid: dict(meta) for pid, meta in self._plan_meta.items()}
            self.engine.hidden = blocked
            try:
                view = super().plan(kept, run_id)
            finally:
                self.engine.hidden = frozenset()
            fp = self.state_fingerprint()
            meta = self._plan_meta[view["plan_id"]]
            old = before.get(view["plan_id"])
            if old and (old.get("superseded") or old.get("fingerprint") != fp):
                meta["approval"] = None
            meta.update(fingerprint=fp, hidden=blocked, superseded=False)
            view["fingerprint"] = fp
            view["needs_review"] = []
            for finding in blocking:
                iid = finding["invoice_id"]
                reason = f"{finding['code']}: {finding['detail']}"
                view["needs_review"].append({"invoice_id": iid, "code": finding["code"], "reason": reason,
                                             "document_ids": [finding["document_id"]] if finding["document_id"] else []})
                view["deferred"].append({"invoice_id": iid, "vendor": invoices[iid]["vendor"], "reason": f"needs review - {reason}"})
            return view

    def approve(self, plan_id: str, approver: str) -> dict:
        with self._lock:
            meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
            if meta and (meta.get("superseded") or meta.get("fingerprint") != self.state_fingerprint()):
                raise ValidationError("plan_stale: the plan is superseded; create a new plan")
            return super().approve(plan_id, approver)

    def _execute(self, plan_id, run_key, meta):
        record = self._plans.get(plan_id) if isinstance(plan_id, str) else None
        if meta is not None and record is not None:
            keys = [f"{run_key}:{invoice_id}" for invoice_id, _ in record[0].payments]
            existing = {row["idempotency_key"] for row in self.engine.ledger()}
            replayed = bool(keys) and all(key in existing for key in keys)
            if not replayed and (meta.get("superseded") or meta.get("fingerprint") != self.state_fingerprint()):
                if meta.get("approval"):
                    raise ValidationError("approval_invalidated: inputs changed after the approval was given")
                raise ValidationError("plan_stale: financial state or evidence changed since the plan was created")
        self.engine.hidden = (meta or {}).get("hidden", frozenset())
        try:
            return super()._execute(plan_id, run_key, meta)
        finally:
            self.engine.hidden = frozenset()

    def execute(self, plan_id: str, run_key: str) -> dict:
        with self._lock:
            try:
                return super().execute(plan_id, run_key)
            finally:
                self._invalidate()

    def apply_scenario(self, name: str) -> dict:
        with self._lock:
            try:
                return super().apply_scenario(name)
            finally:
                self._invalidate()


# ----- agents -------------------------------------------------------------------------------------------------

class RecordingAgent(ReplayAgent):
    """Replay agent that accepts the Phase 6 ``context`` argument and records every call."""

    def __init__(self, fail_times: int = 0, exc: BaseException | None = None):
        self.contexts: list = []
        self.fail_times = fail_times
        self.exc = exc or RuntimeError("agent exploded")

    def run(self, tools, on_event=None, context=None):
        self.contexts.append(context)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.exc
        return super().run(tools, on_event)


class NoContextAgent(ReplayAgent):
    """An agent from before Phase 6: run(tools, on_event) only."""


class FakeLLMAgent(ReplayAgent):
    """Requested as live (mode attribute 'llm'); either answers as llm or falls back to replay with a warning."""

    mode = "llm"

    def __init__(self, fallback: str | None = None):
        self.fallback = fallback

    def run(self, tools, on_event=None, context=None):
        result = ReplayAgent.run(self, tools, on_event)
        if self.fallback is None:
            return AgentResult(result.requirements, result.trace, "llm", result.warnings)
        return AgentResult(result.requirements, result.trace, "replay",
                           (f"LLM unavailable (timeout): {self.fallback}", *result.warnings))


class EmptyAgent:
    """An agent whose run produced nothing (e.g. it failed internally and returned no requirements)."""

    def __init__(self, warning: str = "Replay agent stopped: RuntimeError: boom"):
        self.warning = warning

    def run(self, tools, on_event=None, context=None):
        return AgentResult((), (), "replay", (self.warning,))


class Crash(BaseException):
    """Simulates the process dying mid-operation (not an Exception, so nothing in the workflow swallows it)."""


# ----- helpers ------------------------------------------------------------------------------------------------

def transitions_in_audit(service, workflow_id: str) -> list[dict]:
    return [e for e in service.audit_events() if e["event_type"] == "workflow_transition"
            and e["inputs"].get("workflow_id") == workflow_id]


def audit_types(service) -> list[str]:
    return [e["event_type"] for e in service.audit_events()]


def paid_invoice_ids(service) -> list[str]:
    return [row["invoice_id"] for row in service.get_ledger()]
