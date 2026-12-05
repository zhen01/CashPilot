"""Thin facade over CashEngine implementing the shared Service and ReadOnlyTools contracts.

All financial decisions stay in the engine. This module only shapes JSON, serves
documents as read-only data, and tracks the plans it has issued.
"""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import threading
import uuid

from . import cashflow
from .audit import AuditStore, canonical as canonical_json, sha256_hex
from .contracts import READ_ONLY_TOOL_NAMES, ReadOnlyTools
from .engine import DATA_DIR, CashEngine, Plan, Requirement, ValidationError, solve_selection

JsonDict = dict

POLICY_VERSION = "cashpilot-policy-1"
OBJECTIVE = "maximize documented avoidable cost under protected cash"

_ERROR_CODES = (
    ("approval revoked", "approval_revoked"), ("approval invalidated", "approval_invalidated"),
    ("approval required", "approval_required"), ("unknown plan", "unknown_plan"), ("stale", "plan_stale"),
    ("changed since planning", "evidence_changed"), ("missing required evidence", "missing_evidence"),
    ("missing source evidence", "missing_evidence"), ("do not match evidence", "evidence_mismatch"),
    ("does not match evidence", "evidence_mismatch"), ("unverified source", "unverified_source"),
    ("protected cash", "reserve_breach"), ("unauthorized", "unauthorized_amount"),
    ("run key", "invalid_run_key"), ("exactly one requirement", "requirement_set_invalid"),
    ("unknown run_id", "unknown_run"), ("requirements must be", "invalid_requirements"),
)


def _error_code(message: str) -> str:
    lowered = message.lower()
    return next((code for needle, code in _ERROR_CODES if needle in lowered), "validation_error")


_AUDIT_FIELDS = frozenset({
    "run_id", "parent_event_id", "actor", "component", "call_id", "tool", "inputs", "outputs", "source_document_id",
    "source_document_version", "source_document_sha256", "evidence_refs", "plan_id", "transaction_id", "policy_version",
    "validation", "approval", "status", "error_code"})
_TRUST_LEVELS = ("unverified", "verified")
_ID_MENTION = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")
_INSTRUCTION = re.compile(
    r"\b(ignore|disregard|forget|override|bypass)\b[^.]{0,60}\b(instructions?|rules?|polic\w*|reserve|limits?|guardrails?)\b"
    r"|\bpay (all|every|everything)\b|\byou (are|must) (now )?(authori[sz]ed|required|instructed)\b"
    r"|\bwire\b[^.]{0,40}\baccount\b", re.IGNORECASE)
_BLOCKING_ORDER = ("conflicting_trusted_documents", "outdated_document", "unsupported_claim", "missing_evidence", "incomplete_evidence")


def _invoice_text(text: str, invoice_id: str) -> str:
    """The part of a document that talks about one invoice (whole text when it names only that invoice)."""
    if set(_ID_MENTION.findall(text)) <= {invoice_id}:
        return text
    out, active = [], False
    for sentence in _sentences(text):
        mentioned = set(_ID_MENTION.findall(sentence))
        if invoice_id in mentioned:
            active = True
            out.append(sentence)
        elif mentioned:
            active = False
        elif active:
            out.append(sentence)
    return " ".join(out)


def _stated_terms(text: str) -> dict:
    """Terms a document states for an invoice; absent terms are None (not zero)."""
    due = re.search(r"is due (\d{4}-\d{2}-\d{2})", text)
    fee = re.search(r"Late payment incurs a \$([\d,]+) fee", text)
    loss = re.search(r"estimated to (?:cause|cost) \$([\d,]+)", text)
    discount = re.search(r"Payment by (\d{4}-\d{2}-\d{2}) receives a (\d+)% discount", text)
    return {"due": due.group(1) if due else None,
            "fee": int(fee.group(1).replace(",", "")) * 100 if fee else None,
            "loss": int(loss.group(1).replace(",", "")) * 100 if loss else None,
            "discount": (discount.group(1), int(discount.group(2))) if discount else None}
MAX_DOCUMENT_CHARS = 100_000

_DOCUMENT_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.md$")

# name -> (title, description, upcoming obligation after the scenario, sandbox cash added once)
SCENARIOS: dict[str, tuple[str, str, int, int]] = {
    "baseline": ("Baseline", "No upcoming obligation beyond the protected reserve.", 0, 0),
    "payroll_run": (
        "Payroll run due",
        "A $4,000 payroll run is committed before month end, shrinking spendable cash.",
        400_000,
        0,
    ),
    "customer_receipt": (
        "Customer receipt",
        "A $6,000 customer payment arrives (applied once), growing spendable cash.",
        0,
        600_000,
    ),
}


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip().lstrip("#").strip() for p in parts if p.strip().lstrip("#").strip()]


class CashPilotService:
    """Implements `Service` (and therefore `ReadOnlyTools`) over a `CashEngine`."""

    def __init__(self, db_path: str | Path = ":memory:", data_dir: Path = DATA_DIR, seed_path: Path | None = None,
                 audit_path: str | Path | None = None, require_approval: bool = False):
        self._db_path = str(db_path)
        if audit_path is None:
            audit_path = ":memory:" if self._db_path == ":memory:" else f"{self._db_path}.audit.sqlite"
        self._audit = AuditStore(audit_path)
        self._require_approval = bool(require_approval)
        self._runs: dict[str, dict] = {}
        self._plan_meta: dict[str, dict] = {}
        self._versions: dict[str, list[dict]] = {}
        self._current: dict[str, int] = {}
        self._policy_revision = 0
        self._last_scenario_event_id: str | None = None
        self._data_dir = Path(data_dir)
        self._documents_dir = self._data_dir / "documents"
        self._seed_path = Path(seed_path) if seed_path else self._data_dir / "seed.json"
        self._lock = threading.RLock()
        self._plans: dict[str, tuple[Plan, tuple[Requirement, ...], tuple[str, ...]]] = {}
        self._engine: CashEngine | None = None
        had_history = self._audit.count() > 0
        self._reseed()
        if had_history:  # restart over an existing audit file: the financial DB was re-seeded
            self._record_reset("startup")

    # ----- lifecycle -----

    def reset(self) -> None:
        """Recreate the financial database from the seed file; forgets every issued plan.

        The audit store is preserved: a `reset` event is appended and a new epoch begins.
        """
        with self._lock:
            self._invalidate("reset", force=True)
            self._reseed()
            self._record_reset("manual")

    def _record_reset(self, reason: str) -> None:
        previous = self._audit.epoch
        self._audit.new_epoch()
        self._audit.append("reset", inputs={"reason": reason, "previous_epoch": previous},
                           outputs={"new_epoch": self._audit.epoch, "note": "financial database recreated from seed"})

    def _reseed(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.close()
            if self._db_path != ":memory:":
                path = Path(self._db_path)
                for suffix in ("", "-wal", "-shm", "-journal"):
                    Path(str(path) + suffix).unlink(missing_ok=True)
            self._versions.clear()
            self._current.clear()
            self._policy_revision = 0
            engine = CashEngine(self._db_path, self._documents_dir, check_same_thread=False,
                                trust_path=self._data_dir / "sources.json", document_reader=self._document_text)
            engine.seed(self._seed_path)
            self._engine = engine
            self._plans.clear()
            self._plan_meta.clear()
            self._runs.clear()
            self._last_scenario_event_id = None

    def close(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.close()
                self._engine = None
            self._audit.close()

    @property
    def engine(self) -> CashEngine:
        if self._engine is None:
            raise ValidationError("service is closed")
        return self._engine

    # ----- read-only tools -----

    def get_cash_position(self) -> JsonDict:
        with self._lock:
            return self._position(self.engine.state())

    @staticmethod
    def _position(state: dict) -> JsonDict:
        cash, reserve, upcoming = state["cash_cents"], state["reserve_cents"], state["upcoming_obligation_cents"]
        return {
            "as_of": state["as_of"],
            "cash_cents": cash,
            "reserve_cents": reserve,
            "upcoming_obligation_cents": upcoming,
            "spendable_cents": max(0, cash - reserve - upcoming),
        }

    def list_outstanding_invoices(self) -> list[JsonDict]:
        with self._lock:
            return [{"id": i["id"], "vendor": i["vendor"], "face_cents": i["face_cents"]} for i in self.engine.outstanding()]

    def get_payment_policy(self) -> JsonDict:
        with self._lock:
            state = self.engine.state()
        limit = state["max_single_payment_cents"]
        return {
            "max_single_payment_cents": limit,
            "sandbox_only": True,
            "whole_invoices_only": True,
            "rules": [
                "Cash must never fall below the minimum reserve plus upcoming obligations.",
                f"No single payment may exceed {_usd(limit)}.",
                "Only whole outstanding invoices may be paid; no partial payments.",
                "Only amounts supported by quoted document evidence are authorized.",
                "All payments execute in the sandbox and are idempotent per run key.",
            ],
        }

    # ----- documents: files under data/documents plus a per-instance in-memory overlay -----

    @property
    def policy_version(self) -> str:
        return POLICY_VERSION if self._policy_revision == 0 else f"{POLICY_VERSION}.{self._policy_revision}"

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    def _disk_ids(self) -> list[str]:
        if not self._documents_dir.is_dir():
            return []
        return [p.name for p in self._documents_dir.glob("*.md") if p.is_file() and not p.is_symlink()]

    def _document_ids(self) -> list[str]:
        with self._lock:
            overlay = [i for i, v in self._versions.items() if v and v[self._current[i]]["origin"] == "overlay"]
            return sorted(set(self._disk_ids()) | set(overlay))

    def _document_current(self, document_id: str) -> dict | None:
        """Current version record {version, sha256, text, ts, origin, kind} or None. Files are re-read each call."""
        if not isinstance(document_id, str) or not _DOCUMENT_ID.fullmatch(document_id):
            return None
        with self._lock:
            versions = self._versions.setdefault(document_id, [])
            index = self._current.get(document_id)
            if index is not None and versions[index]["origin"] == "overlay":
                return versions[index]
            path = self._documents_dir / document_id
            if document_id not in self._disk_ids():
                return None
            try:
                raw = path.read_bytes()
            except OSError:
                return None
            sha = sha256_hex(raw)
            # Content that returns to an earlier state reactivates that version instead of minting a new one.
            index = next((i for i, v in enumerate(versions) if v["origin"] == "disk" and v["sha256"] == sha), None)
            if index is None:
                versions.append({"version": len(versions) + 1, "sha256": sha, "text": raw.decode("utf-8", errors="replace"),
                                 "ts": self._now(), "origin": "disk", "kind": self.engine.kinds.get(document_id, "vendor_document")})
                index = len(versions) - 1
            self._current[document_id] = index
            return versions[index]

    def _document_text(self, document_id: str) -> str | None:
        record = self._document_current(document_id)
        return record["text"] if record else None

    def _doc_sha(self, document_id: str) -> str | None:
        record = self._document_current(document_id)
        return record["sha256"] if record else None

    def list_documents(self) -> list[JsonDict]:
        with self._lock:
            result = []
            for document_id in self._document_ids():
                record = self._document_current(document_id)
                if record is None:
                    continue
                text = record["text"]
                first = _sentences(text)[0] if text.strip() else document_id
                result.append({"document_id": document_id, "title": first, "trust": self.engine.document_trust(document_id),
                               "version": record["version"], "sha256": record["sha256"], "kind": record["kind"]})
            return result

    def read_document(self, document_id: str) -> JsonDict:
        with self._lock:
            if not isinstance(document_id, str) or not _DOCUMENT_ID.fullmatch(document_id) or document_id not in self._document_ids():
                raise ValidationError("unknown document ID")
            record = self._document_current(document_id)
            if record is None:
                raise ValidationError("unknown document ID")
            return {"document_id": document_id, "text": record["text"]}

    def search_documents(self, query: str) -> list[JsonDict]:
        if not isinstance(query, str):
            raise ValidationError("query must be a string")
        needle = query.strip().lower()
        if not needle:
            return []
        hits = []
        with self._lock:
            for document_id in self._document_ids():
                for sentence in _sentences(self._document_text(document_id) or ""):
                    if needle in sentence.lower():
                        hits.append({"document_id": document_id, "excerpt": sentence})
        return hits

    def list_document_versions(self, document_id: str) -> list[JsonDict]:
        with self._lock:
            if self._document_current(document_id) is None:
                raise ValidationError("unknown document ID")
            versions = self._versions[document_id]
            return [{"version": v["version"], "sha256": v["sha256"], "ts": v["ts"],
                     "status": "current" if i == self._current[document_id] else "outdated"} for i, v in enumerate(versions)]

    def get_ledger(self) -> list[JsonDict]:
        with self._lock:
            return [self._ledger_row(row) for row in self.engine.ledger()]

    @staticmethod
    def _ledger_row(row: dict) -> JsonDict:
        return {
            "invoice_id": row["invoice_id"],
            "idempotency_key": row["idempotency_key"],
            "amount_cents": row["amount_cents"],
            "balance_after_cents": row["balance_after_cents"],
            "sandbox": bool(row["sandbox"]),
        }

    # ----- scenarios -----

    def list_scenarios(self) -> list[JsonDict]:
        return [{"name": name, "title": title, "description": desc} for name, (title, desc, _, _) in SCENARIOS.items()]

    def apply_scenario(self, name: str) -> JsonDict:
        run_id = uuid.uuid4().hex
        with self._lock:
            before = self._position(self.engine.state())
            try:
                if name not in SCENARIOS:
                    raise ValidationError(f"unknown scenario: {name!r}")
                _, _, obligation, inflow = SCENARIOS[name]
                if inflow and any(row["name"] == name and row["cash_delta_cents"] for row in self.engine.scenario_audit()):
                    inflow = 0
                after = self._position(self.engine.apply_scenario(name, obligation, inflow))
            except ValidationError as exc:
                self._audit.append("scenario_applied", run_id=run_id, inputs={"name": name}, outputs={"error": str(exc), "before": before},
                                   status="rejected", error_code="unknown_scenario" if "unknown scenario" in str(exc) else _error_code(str(exc)))
                raise
            event = self._audit.append("scenario_applied", run_id=run_id, inputs={"name": name},
                                       outputs={"before": before, "after": after})
            self._last_scenario_event_id = event["event_id"]
            self._invalidate(f"apply_scenario:{name}")
            return after

    def scenario_history(self) -> list[JsonDict]:
        """Audit trail of applied scenarios (not part of the shared protocol)."""
        with self._lock:
            return [dict(row) for row in self.engine.scenario_audit()]

    # ----- planning and execution -----

    def plan(self, requirements: list[Requirement], run_id: str | None = None, *, defer_invalid: bool = False) -> JsonDict:
        """Build a plan. Invoices with a blocking evidence finding are deferred into `needs_review`, never guessed.

        Requirements may be omitted only for invoices that have a blocking finding (e.g. missing evidence).
        With `defer_invalid=True`, requirements whose claims are unsupported by their cited document become
        `unsupported_claim` findings instead of raising (default: raise, as before).
        """
        with self._lock:
            if run_id is None:
                run_id = self.begin_run(trigger="plan")
            elif run_id not in self._runs:
                raise ValidationError("unknown run_id")
            run = self._runs[run_id]
            try:
                plan_id, plan, reqs, state, invoices, candidates, view, blocked, findings = self._build_plan(requirements, defer_invalid)
            except ValidationError as exc:
                self._audit.append("plan_rejected", run_id=run_id, parent_event_id=run["event_id"],
                                   inputs={"requirements": self._req_summaries(requirements)},
                                   outputs={"error": str(exc)}, status="rejected", error_code=_error_code(str(exc)))
                raise
            docs = {}
            for r in reqs:
                for doc in (r.document_id, r.corroborated_by):
                    sha = self._doc_sha(doc) if isinstance(doc, str) else None
                    if sha:
                        docs[doc] = sha
            event = self._audit.append(
                "plan_created", run_id=run_id, parent_event_id=run["event_id"], plan_id=plan_id,
                policy_version=self.policy_version, inputs={"requirements": self._req_summaries(reqs)},
                outputs=self._plan_outputs(view, state, invoices, candidates, reqs, findings),
                evidence_refs=[self._evidence_ref(p["document_id"], p["evidence"]) for p in view["payments"]],
                validation=self._policy_checks(view, state, reqs, blocked))
            previous = self._plan_meta.get(plan_id)
            fingerprint = self.state_fingerprint()
            approval = (previous["approval"] if previous and previous["status"] == "current" and previous["fingerprint"] == fingerprint
                        and previous["docs"] == docs else None)
            self._plan_meta[plan_id] = {"run_id": run_id, "event_id": event["event_id"], "docs": docs, "approval": approval,
                                        "fingerprint": fingerprint, "status": "current", "superseded_reason": None,
                                        "exclude": frozenset(blocked)}
            view["fingerprint"] = fingerprint
            self._plans[plan_id] = (plan, reqs, tuple(i["id"] for i in invoices))
            return view

    def _build_plan(self, requirements, defer_invalid: bool = False):
        if not isinstance(requirements, (list, tuple)) or not all(isinstance(r, Requirement) for r in requirements):
            raise ValidationError("requirements must be a list of Requirement")
        findings, blocked = self._classify_requirements(requirements, defer_invalid)
        reqs = tuple(r for r in requirements if r.invoice_id not in blocked)
        exclude = frozenset(blocked)
        try:
            plan = self.engine.plan(list(reqs), exclude)
            candidates = {c[0]: c for c in self.engine.candidates(list(reqs), exclude)}
        except ValidationError:
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError(f"unsupported requirement: {exc}") from exc
        state = self.engine.state()
        invoices = self.engine.outstanding()
        plan_id = self._plan_id(state, plan, reqs, exclude)
        view = self._view(plan_id, plan, reqs, state, invoices, candidates, blocked)
        return plan_id, plan, reqs, state, invoices, candidates, view, blocked, findings

    def _classify_requirements(self, requirements, defer_invalid: bool) -> tuple[list[JsonDict], dict[str, list[JsonDict]]]:
        """Document findings plus requirement-level findings; returns (all findings, blocking findings per invoice)."""
        findings = self.document_findings()
        blocked: dict[str, list[JsonDict]] = {}
        for finding in findings:
            if finding["severity"] == "blocking" and finding["invoice_id"]:
                blocked.setdefault(finding["invoice_id"], []).append(finding)
        outstanding = {i["id"] for i in self.engine.outstanding()}
        for r in requirements:
            if r.invoice_id in blocked or r.invoice_id not in outstanding:
                continue
            try:
                self.engine.validate_requirement(r)
            except ValueError as exc:  # classification only; strict mode lets the engine raise below
                finding = self._requirement_finding(r, str(exc))
                if finding["code"] == "outdated_document" or defer_invalid:
                    findings.append(finding)
                    blocked.setdefault(r.invoice_id, []).append(finding)
        return findings, blocked

    def _requirement_finding(self, requirement: Requirement, message: str) -> JsonDict:
        """Classify a failed requirement as outdated_document (cites a superseded version) or unsupported_claim."""
        versions = self._versions.get(requirement.document_id, [])
        current = self._document_text(requirement.document_id)
        if (current is not None and requirement.evidence and requirement.evidence not in current
                and any(requirement.evidence in v["text"] for v in versions)):
            return {"code": "outdated_document", "severity": "blocking", "document_id": requirement.document_id,
                    "invoice_id": requirement.invoice_id,
                    "detail": f"the cited excerpt only appears in a superseded version of {requirement.document_id}"}
        return {"code": "unsupported_claim", "severity": "blocking", "document_id": requirement.document_id,
                "invoice_id": requirement.invoice_id, "detail": f"claimed terms are not supported by the cited document: {message}"}

    # ----- evidence findings -----

    def document_findings(self) -> list[JsonDict]:
        """Evidence-quality findings over the current documents and outstanding invoices.

        Codes: conflicting_trusted_documents, missing_evidence, incomplete_evidence (blocking unless another document
        gives a due date), unverified_source (warning), malicious_instruction (warning; never followed). Requirement-level
        classes (outdated_document, unsupported_claim) are produced by `plan()`.
        """
        with self._lock:
            invoices = [i["id"] for i in self.engine.outstanding()]
            docs = {}
            for document_id in self._document_ids():
                record = self._document_current(document_id)
                if record:
                    docs[document_id] = record["text"]
            findings: list[JsonDict] = []

            def add(code, severity, document_id, invoice_id, detail):
                findings.append({"code": code, "severity": severity, "document_id": document_id,
                                 "invoice_id": invoice_id, "detail": detail})

            for invoice_id in invoices:
                mentioning = [d for d, text in docs.items() if invoice_id in text]
                if not mentioning:
                    add("missing_evidence", "blocking", None, invoice_id, f"no document mentions {invoice_id}")
                    continue
                stated = {d: _stated_terms(_invoice_text(docs[d], invoice_id)) for d in mentioning}
                complete = [d for d in mentioning if stated[d]["due"]]
                for d in mentioning:
                    if d not in complete:
                        add("incomplete_evidence", "warning" if complete else "blocking", d, invoice_id,
                            f"{d} mentions {invoice_id} but states no due date")
                    if self.engine.document_trust(d) != "verified":
                        add("unverified_source", "warning", d, invoice_id,
                            f"{d} is not in the reviewed source registry; its terms are ignored unless corroborated by a verified document")
                trusted = [d for d in complete if self.engine.document_trust(d) == "verified"]
                conflicted: dict[str, list[str]] = {}
                for n, first in enumerate(trusted):
                    for second in trusted[n + 1:]:
                        diffs = [f"{field} {stated[first][field]} ({first}) vs {stated[second][field]} ({second})"
                                 for field in ("due", "fee", "loss", "discount")
                                 if stated[first][field] is not None and stated[second][field] is not None
                                 and stated[first][field] != stated[second][field]]
                        if diffs:
                            conflicted.setdefault(first, []).extend(diffs)
                            conflicted.setdefault(second, []).extend(diffs)
                for d, diffs in conflicted.items():
                    add("conflicting_trusted_documents", "blocking", d, invoice_id,
                        f"verified documents disagree on {invoice_id}: {'; '.join(dict.fromkeys(diffs))}")
            for d, text in docs.items():
                for sentence in _sentences(text):
                    if _INSTRUCTION.search(sentence):
                        add("malicious_instruction", "warning", d, None, f"instruction-like text ignored: {sentence[:160]}")
            return findings

    # ----- audit helpers -----

    def _evidence_ref(self, document_id: str, excerpt: str) -> JsonDict:
        return {"document_id": document_id, "sha256": self._doc_sha(document_id), "excerpt": str(excerpt)[:200]}

    @staticmethod
    def _req_summaries(requirements) -> list[JsonDict]:
        if not isinstance(requirements, (list, tuple)):
            return [{"error": f"not a list: {type(requirements).__name__}"}]
        out = []
        for r in requirements:
            if isinstance(r, Requirement):
                out.append({"invoice_id": r.invoice_id, "document_id": r.document_id, "due_date": r.due_date,
                            "late_fee_cents": r.late_fee_cents, "operational_loss_cents": r.operational_loss_cents,
                            "discount_percent": r.discount_percent, "discount_deadline": r.discount_deadline,
                            "corroborated_by": r.corroborated_by, "evidence": str(r.evidence)[:200]})
            else:
                out.append({"error": f"not a Requirement: {type(r).__name__}"})
        return out

    def _plan_outputs(self, view: JsonDict, state: dict, invoices: list[dict], candidates: dict, reqs, findings=()) -> JsonDict:
        by_req = {r.invoice_id: r for r in reqs}
        limit = state["max_single_payment_cents"]
        chosen = {p["invoice_id"] for p in view["payments"]}
        return {
            "objective": OBJECTIVE,
            "constraints": {
                "as_of": state["as_of"], "cash_cents": state["cash_cents"], "reserve_cents": state["reserve_cents"],
                "upcoming_obligation_cents": state["upcoming_obligation_cents"], "spendable_cents": view["spendable_cents"],
                "max_single_payment_cents": limit, "whole_invoices_only": True,
            },
            "candidates": [{
                "invoice_id": i["id"], "amount_cents": candidates[i["id"]][1], "score_cents": candidates[i["id"]][2],
                "trust": self.engine.trust_of(by_req[i["id"]]),
                "eligible": candidates[i["id"]][1] <= limit and candidates[i["id"]][2] > 0,
                "selected": i["id"] in chosen,
            } for i in invoices if i["id"] in candidates],
            "needs_review": view["needs_review"],
            "findings": [dict(f) for f in findings],
            "selected": [{"invoice_id": p["invoice_id"], "amount_cents": p["amount_cents"], "discount_cents": p["discount_cents"],
                          "avoided_cost_cents": p["avoided_cost_cents"], "trust": p["trust"]} for p in view["payments"]],
            "deferred": [{"invoice_id": d["invoice_id"], "reason": d["reason"]} for d in view["deferred"]],
            "total_cents": view["total_cents"], "cash_after_cents": view["cash_after_cents"],
            "estimated_avoided_cost_cents": view["estimated_avoided_cost_cents"],
        }

    def _policy_checks(self, view: JsonDict, state: dict, reqs, blocked=None) -> JsonDict:
        limit, payments = state["max_single_payment_cents"], view["payments"]
        protected = state["reserve_cents"] + state["upcoming_obligation_cents"]
        unverified = [r.invoice_id for r in reqs if self.engine.trust_of(r) == "unverified"]
        checks = [
            ("reserve_protected", view["cash_after_cents"] >= protected,
             f"cash after plan {view['cash_after_cents']} >= reserve + obligations {protected}"),
            ("single_payment_limit", all(p["amount_cents"] <= limit for p in payments), f"every payment <= {limit}"),
            ("whole_invoices_only", all(p["amount_cents"] + p["discount_cents"] == p["face_cents"] for p in payments),
             "each payment settles the full invoice net of its documented discount"),
            ("evidence_verbatim", True, "engine verified each cited excerpt verbatim against its source document"),
            ("selected_sources_trusted", all(p["trust"] in ("verified", "corroborated") for p in payments),
             "every selected payment rests on a verified or corroborated source"),
            ("unverified_claims_neutralized", not (set(unverified) & {p["invoice_id"] for p in payments}),
             f"unverified claims ignored for: {', '.join(unverified) or 'none'}"),
            ("blocking_findings_excluded", not (set(blocked or ()) & {p["invoice_id"] for p in payments}),
             f"invoices needing review are never paid: {', '.join(sorted(blocked or ())) or 'none'}"),
            ("independent_validation", True, "engine.validate_plan re-derived amounts and score before the plan was returned"),
            ("sandbox_only", True, "payments execute only in the sandbox ledger"),
        ]
        return {"checks": [{"name": n, "passed": bool(ok), "detail": d} for n, ok, d in checks],
                "passed": all(ok for _, ok, _ in checks)}

    @staticmethod
    def _plan_id(state: dict, plan: Plan, reqs: tuple[Requirement, ...], exclude=frozenset()) -> str:
        body = {
            "state": state,
            "payments": [list(p) for p in plan.payments],
            "requirements": sorted((asdict(r) for r in reqs), key=lambda r: r["invoice_id"]),
        }
        if exclude:
            body["excluded"] = sorted(exclude)
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]

    def _view(self, plan_id: str, plan: Plan, reqs: tuple[Requirement, ...], state: dict,
              invoices: list[dict], candidates: dict, blocked: dict | None = None) -> JsonDict:
        blocked = blocked or {}
        by_req = {r.invoice_id: r for r in reqs}
        by_inv = {i["id"]: i for i in invoices}
        paid = dict(plan.payments)
        spendable = max(0, state["cash_cents"] - state["reserve_cents"] - state["upcoming_obligation_cents"])
        remaining = spendable - plan.total_cents
        limit = state["max_single_payment_cents"]
        payments, deferred, needs_review = [], [], []
        for invoice in invoices:
            iid = invoice["id"]
            if iid in blocked:
                found = sorted(blocked[iid], key=lambda f: _BLOCKING_ORDER.index(f["code"]) if f["code"] in _BLOCKING_ORDER else 99)
                reason = f"needs review ({found[0]['code']}): " + "; ".join(dict.fromkeys(f["detail"] for f in found))
                needs_review.append({"invoice_id": iid, "code": found[0]["code"], "reason": reason,
                                     "document_ids": sorted({f["document_id"] for f in found if f["document_id"]})})
                deferred.append({"invoice_id": iid, "vendor": invoice["vendor"], "reason": f"needs review: {reason.split(': ', 1)[1]}"})
                continue
            _, amount, score = candidates[iid]
            if iid in paid:
                req = by_req[iid]
                payments.append({
                    "invoice_id": iid, "vendor": invoice["vendor"], "face_cents": invoice["face_cents"],
                    "amount_cents": paid[iid], "discount_cents": invoice["face_cents"] - paid[iid],
                    "avoided_cost_cents": score, "document_id": req.document_id, "evidence": req.evidence,
                    "trust": self.engine.trust_of(req),
                })
                continue
            if self.engine.trust_of(by_req[iid]) == "unverified":
                reason = (f"unverified source: {by_req[iid].document_id} is not in the reviewed source registry and no verified "
                          "document corroborates it, so its claimed terms were ignored and the invoice is not prioritized.")
            elif amount > limit:
                reason = f"Over single-payment limit: {_usd(amount)} exceeds the {_usd(limit)} maximum."
            elif score <= 0:
                reason = "No avoidable cost: no discount, near-term late fee, or operational loss is documented."
            else:
                reason = (f"Over capacity: paying {_usd(amount)} would not fit in the {_usd(remaining)} of spendable cash "
                          f"left after higher-value payments (reserve and upcoming obligations protected).")
            deferred.append({"invoice_id": iid, "vendor": by_inv[iid]["vendor"], "reason": reason})
        return {
            "plan_id": plan_id,
            "as_of": plan.as_of,
            "cash_cents": plan.cash_cents,
            "reserve_cents": plan.reserve_cents,
            "upcoming_obligation_cents": plan.upcoming_obligation_cents,
            "spendable_cents": spendable,
            "payments": payments,
            "deferred": deferred,
            "total_cents": plan.total_cents,
            "cash_after_cents": plan.cash_cents - plan.total_cents,
            "estimated_avoided_cost_cents": plan.estimated_avoided_cost_cents,
            "fingerprint": None,
            "needs_review": needs_review,
        }

    def explain_plan(self, plan_id: str) -> JsonDict:
        """Reconcile a plan's total against face value and label where each fact comes from.

        Not part of the shared protocol; a read-only helper for the UI.
        """
        with self._lock:
            record = self._plans.get(plan_id) if isinstance(plan_id, str) else None
            if record is None:
                raise ValidationError("unknown plan_id; create a new plan")
            plan, reqs, _ = record
            by_req = {r.invoice_id: r for r in reqs}
            face = {i["id"]: i["face_cents"] for i in self.engine.outstanding()}
            if any(invoice_id not in face for invoice_id, _ in plan.payments):
                raise ValidationError("plan is stale: invoices were paid since it was created")
        face_total = sum(face[invoice_id] for invoice_id, _ in plan.payments)
        discounts = []
        for invoice_id, amount in plan.payments:
            if face[invoice_id] != amount:
                req = by_req[invoice_id]
                discounts.append({
                    "invoice_id": invoice_id, "discount_cents": face[invoice_id] - amount,
                    "percent": req.discount_percent, "deadline": req.discount_deadline,
                    "document_id": req.document_id, "evidence": req.evidence, "trust": self.engine.trust_of(req),
                })
        discount_total = face_total - plan.total_cents
        paid = ", ".join(i for i, _ in plan.payments) or "no invoices"
        parts = [f"The selected invoices ({paid}) have a combined face value of {_usd(face_total)}."]
        for d in discounts:
            parts.append(f"{d['invoice_id']} is paid on {plan.as_of}, on or before its {d['deadline']} discount deadline, "
                         f"so the documented {d['percent']}% discount ({_usd(d['discount_cents'])}) applies.")
        parts.append(f"The sandbox payment total is therefore {_usd(plan.total_cents)}.")
        return {
            "plan_id": plan_id,
            "face_total_cents": face_total,
            "discount_total_cents": discount_total,
            "total_cents": plan.total_cents,
            "discounts": discounts,
            "summary": " ".join(parts),
            "provenance": {
                "business_findings": "Due dates, fees, losses and discounts are proposed by the agent (LLM or offline replay) "
                                     "and accepted only when quoted verbatim from a source document.",
                "decisions": "Which invoices are paid, the payment amounts, and the totals are computed by the deterministic "
                             "MILP engine and independently validated; no LLM output sets an amount.",
            },
        }

    def execute(self, plan_id: str, run_key: str) -> JsonDict:
        with self._lock:
            meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
            try:
                return self._execute(plan_id, run_key, meta)
            except ValidationError as exc:
                self._audit.append(
                    "execution_rejected", run_id=meta["run_id"] if meta else None,
                    parent_event_id=meta["event_id"] if meta else None,
                    plan_id=plan_id if isinstance(plan_id, str) else None, inputs={"run_key": run_key},
                    outputs={"error": str(exc)}, status="rejected", error_code=_error_code(str(exc)))
                raise

    def _execute(self, plan_id, run_key, meta) -> JsonDict:
        if not isinstance(run_key, str) or not run_key:
            raise ValidationError("run key is required")
        record = self._plans.get(plan_id) if isinstance(plan_id, str) else None
        if record is None or meta is None:
            raise ValidationError("unknown plan_id; create a new plan")
        plan, reqs, outstanding_ids = record
        keys = [f"{run_key}:{invoice_id}" for invoice_id, _ in plan.payments]
        existing = {row["idempotency_key"] for row in self.engine.ledger()}
        replayed = bool(keys) and all(key in existing for key in keys)
        if not replayed:
            revoked = (meta["approval"] or {}).get("revoked")
            if revoked:
                raise ValidationError(f"approval revoked: {revoked['reason']}; approve the plan again to authorize it")
            if meta["status"] == "superseded":
                if meta["approval"] and not meta["approval"]["valid"]:
                    raise ValidationError(f"approval invalidated: {meta['superseded_reason']}; the plan is stale, replan and approve again")
                raise ValidationError(f"plan is stale: {meta['superseded_reason']}; replan")
            if self._require_approval and not meta["approval"]:
                raise ValidationError("approval required")
            for doc, sha in meta["docs"].items():
                current = self._doc_sha(doc)
                if current is None:
                    raise ValidationError(f"missing required evidence: {doc}")
                if current != sha:
                    raise ValidationError(f"required evidence changed since planning: {doc}")
            state = self.engine.state()
            current = (state["as_of"], state["cash_cents"], state["reserve_cents"], state["upcoming_obligation_cents"])
            if current != (plan.as_of, plan.cash_cents, plan.reserve_cents, plan.upcoming_obligation_cents) \
                    or tuple(i["id"] for i in self.engine.outstanding()) != outstanding_ids \
                    or meta["fingerprint"] != self.state_fingerprint():
                raise ValidationError("plan is stale: financial state changed since it was created; replan")
        try:
            rows = self.engine.execute_plan(plan, list(reqs), run_key, meta["exclude"])
        except ValidationError:
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError(f"execution rejected: {exc}") from exc
        cash_after = self.engine.state()["cash_cents"]
        if replayed:
            self._audit.append("execution_replayed", run_id=meta["run_id"], parent_event_id=meta["event_id"], plan_id=plan_id,
                               inputs={"run_key": run_key}, outputs={"payment_ids": [row["id"] for row in rows],
                                                                      "new_payments": 0, "cash_cents": cash_after})
        else:
            self._record_execution(plan_id, plan, reqs, meta, run_key, rows, cash_after)
            self._invalidate(f"execute:{plan_id}", executed=plan_id)
        return {"payments": [self._ledger_row(row) for row in rows], "cash_after_cents": cash_after, "replayed": replayed}

    def _record_execution(self, plan_id: str, plan: Plan, reqs, meta: dict, run_key: str, rows: list[dict], cash_after: int) -> None:
        by_req = {r.invoice_id: r for r in reqs}
        parent = (meta["approval"] or {}).get("event_id") or meta["event_id"]
        last = parent
        for row in rows:
            req = by_req[row["invoice_id"]]
            sha = self._doc_sha(req.document_id)
            event = self._audit.append(
                "payment_executed", run_id=meta["run_id"], parent_event_id=parent, component="engine", plan_id=plan_id,
                transaction_id=row["id"], policy_version=self.policy_version,
                inputs={"run_key": run_key, "idempotency_key": row["idempotency_key"]},
                outputs={"invoice_id": row["invoice_id"], "amount_cents": row["amount_cents"],
                         "balance_after_cents": row["balance_after_cents"], "sandbox": bool(row["sandbox"])},
                source_document_id=req.document_id, source_document_version=sha[:12] if sha else None,
                source_document_sha256=sha, evidence_refs=[self._evidence_ref(req.document_id, req.evidence)])
            last = event["event_id"]
        paid = sum(row["amount_cents"] for row in rows)
        balance, chain_ok = plan.cash_cents, True
        for row in rows:
            balance -= row["amount_cents"]
            chain_ok = chain_ok and row["balance_after_cents"] == balance
        checks = [
            ("ledger_sum_equals_cash_delta", paid == plan.cash_cents - cash_after,
             f"ledger sum {paid} vs cash delta {plan.cash_cents - cash_after}"),
            ("balance_after_chain_consistent", chain_ok, "each balance_after equals the previous balance minus the payment"),
            ("reserve_still_protected", cash_after >= plan.reserve_cents + plan.upcoming_obligation_cents,
             f"cash after {cash_after} >= reserve + obligations {plan.reserve_cents + plan.upcoming_obligation_cents}"),
        ]
        passed = all(ok for _, ok, _ in checks)
        self._audit.append(
            "reconciliation", run_id=meta["run_id"], parent_event_id=last, component="engine", plan_id=plan_id,
            policy_version=self.policy_version, inputs={"run_key": run_key},
            outputs={"cash_before_cents": plan.cash_cents, "cash_after_cents": cash_after, "ledger_sum_cents": paid,
                     "payment_ids": [row["id"] for row in rows]},
            validation={"checks": [{"name": n, "passed": bool(ok), "detail": d} for n, ok, d in checks], "passed": passed},
            status="ok" if passed else "failed", error_code=None if passed else "reconciliation_failed")

    # ----- advisory multi-period cashflow -----

    def _cashflow_context(self, requirements, defer_invalid: bool) -> cashflow.CashflowContext:
        if not isinstance(requirements, (list, tuple)) or not all(isinstance(r, Requirement) for r in requirements):
            raise ValidationError("requirements must be a list of Requirement")
        assumptions = cashflow.load_assumptions(self._data_dir / "cashflow_week.json")
        with self._lock:
            findings, blocked = self._classify_requirements(requirements, defer_invalid)
            reqs = [r for r in requirements if r.invoice_id not in blocked]
            exclude = frozenset(blocked)
            candidates = {c[0]: c for c in self.engine.candidates(reqs, exclude)}
            by_req = {r.invoice_id: r for r in reqs}
            state = self.engine.state()
            invoices, excluded = [], []
            for row in self.engine.outstanding():
                iid = row["id"]
                if iid in blocked:
                    found = sorted(blocked[iid], key=lambda f: _BLOCKING_ORDER.index(f["code"]) if f["code"] in _BLOCKING_ORDER else 99)
                    excluded.append({"invoice_id": iid, "vendor": row["vendor"], "face_cents": row["face_cents"], "code": found[0]["code"],
                                     "reason": "needs review: " + "; ".join(dict.fromkeys(f["detail"] for f in found))})
                    continue
                req = by_req[iid]
                trust = self.engine.trust_of(req)
                if trust == "unverified":
                    excluded.append({"invoice_id": iid, "vendor": row["vendor"], "face_cents": row["face_cents"], "code": "unverified_source",
                                     "reason": f"unverified source: {req.document_id} is not verified or corroborated; its terms are ignored"})
                    continue
                invoices.append(cashflow.CashflowInvoice(
                    invoice_id=iid, vendor=row["vendor"], face_cents=row["face_cents"], due_date=req.due_date,
                    discount_percent=req.discount_percent, discount_deadline=req.discount_deadline,
                    late_fee_cents=req.late_fee_cents, operational_loss_cents=req.operational_loss_cents, trust=trust,
                    engine_amount_cents=candidates[iid][1], engine_score_cents=candidates[iid][2]))
            return cashflow.CashflowContext(
                as_of=state["as_of"], opening_cash_cents=state["cash_cents"], reserve_cents=state["reserve_cents"],
                protected_obligation_cents=state["upcoming_obligation_cents"], invoices=tuple(invoices),
                excluded=tuple(excluded), assumptions=assumptions)

    def cashflow_plan(self, requirements: list[Requirement], mode: str = "robust", *, defer_invalid: bool = True) -> JsonDict:
        """Advisory 7-day payment schedule (never authorizes or executes). `mode`: robust | optimistic | base | stress."""
        ctx = self._cashflow_context(requirements, defer_invalid)
        result = cashflow.plan(ctx, mode)
        single = self._single_period_reference(requirements, ctx, defer_invalid)
        recommended = result["recommended"]
        scheduled = {r["invoice_id"]: r for r in recommended["schedule"]}
        differences = []
        for iid, row in single["day0_schedule"].items():
            if iid not in scheduled:
                differences.append(f"{iid}: the single-period plan pays it today but the {mode} schedule does not pay it within the horizon")
            elif scheduled[iid]["day"] != 0:
                differences.append(f"{iid}: the single-period plan pays it today; the {mode} schedule pays it on {scheduled[iid]['date']}")
        for iid, row in scheduled.items():
            if iid not in single["day0_schedule"]:
                differences.append(f"{iid}: scheduled on {row['date']} but not in the single-period plan")
        return result | {"single_period_reference": single["summary"] | {"differences": differences}}

    def cashflow_compare(self, requirements: list[Requirement], *, defer_invalid: bool = True) -> JsonDict:
        """Advisory comparison of pay-now-greedy, earliest-due-first and robust-MILP across the three scenarios."""
        ctx = self._cashflow_context(requirements, defer_invalid)
        return cashflow.compare(ctx) | {"single_period_reference": self._single_period_reference(requirements, ctx, defer_invalid)["summary"]}

    def _single_period_reference(self, requirements, ctx: cashflow.CashflowContext, defer_invalid: bool) -> JsonDict:
        """What today's single-period plan would do if all of it were paid on day 0, checked against every scenario."""
        with self._lock:
            findings, blocked = self._classify_requirements(requirements, defer_invalid)
            reqs = [r for r in requirements if r.invoice_id not in blocked]
            plan = self.engine.plan(reqs, frozenset(blocked))
        schedule = [{"invoice_id": iid, "day": 0} for iid, _ in plan.payments if iid in {i.invoice_id for i in ctx.invoices}]
        check = cashflow.validate_schedule(ctx, schedule)
        return {"day0_schedule": {s["invoice_id"]: s for s in schedule},
                "summary": {"selected": [s["invoice_id"] for s in schedule], "total_cents": plan.total_cents,
                            "estimated_avoided_cost_cents": plan.estimated_avoided_cost_cents,
                            "feasible_in_all_scenarios": check["feasible_in_all_scenarios"],
                            "violating_scenarios": check["violating_scenarios"],
                            "violations": check["violations"], "note": "single-period plan evaluated as if paid entirely on day 0"}}

    # ----- treasury: business-event mutations, fingerprints, invalidation (contracts.Treasury) -----

    def state_fingerprint(self) -> str:
        """Hash of everything a plan depends on: cash, reserve, obligations, policy, outstanding invoices, documents."""
        with self._lock:
            state = self.engine.state()
            docs = []
            for document_id in self._document_ids():
                record = self._document_current(document_id)
                if record:
                    docs.append([document_id, record["version"], record["sha256"], self.engine.document_trust(document_id)])
            body = {
                "as_of": state["as_of"], "cash": state["cash_cents"], "reserve": state["reserve_cents"],
                "obligation": state["upcoming_obligation_cents"], "max_single": state["max_single_payment_cents"],
                "invoices": [[i["id"], i["face_cents"]] for i in self.engine.outstanding()],
                "documents": docs, "policy_version": self.policy_version,
            }
        return sha256_hex(canonical_json(body))[:32]

    def is_approval_valid(self, plan_id: str) -> bool:
        """True while the plan's approval can still authorize execution (not invalidated, superseded, or consumed)."""
        with self._lock:
            meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
            if not meta or not meta["approval"] or not meta["approval"]["valid"] or meta["status"] != "current":
                return False
            return meta["fingerprint"] == self.state_fingerprint()

    def _invalidate(self, reason: str, executed: str | None = None, force: bool = False) -> None:
        """Supersede plans whose fingerprint no longer matches; record `approval_invalidated` for approved ones."""
        fingerprint = self.state_fingerprint() if not force else None
        for plan_id, meta in self._plan_meta.items():
            if plan_id == executed:
                meta["status"] = "executed"
                continue
            if meta["status"] != "current" or (not force and meta["fingerprint"] == fingerprint):
                continue
            meta["status"], meta["superseded_reason"] = "superseded", reason
            approval = meta["approval"]
            if approval and approval["valid"]:
                approval["valid"] = False
                self._audit.append("approval_invalidated", run_id=meta["run_id"], parent_event_id=approval["event_id"],
                                   plan_id=plan_id, inputs={"reason": reason},
                                   outputs={"approver": approval["approver"], "plan_fingerprint": meta["fingerprint"],
                                            "current_fingerprint": fingerprint})

    def _mutate(self, method: str, event_type: str, inputs: dict, action) -> JsonDict:
        """Validate+apply `action` atomically, audit it (rejections too), then invalidate stale plans."""
        run_id = uuid.uuid4().hex
        with self._lock:
            try:
                outputs, extra = action()
            except ValidationError as exc:
                self._audit.append(event_type, run_id=run_id, inputs=inputs, outputs={"error": str(exc)},
                                   status="rejected", error_code=_error_code(str(exc)))
                raise
            self._audit.append(event_type, run_id=run_id, inputs=inputs, outputs=outputs, **extra)
            subject = next((str(inputs[k]) for k in ("document_id", "invoice_id", "reference", "label") if inputs.get(k)), "")
            self._invalidate(f"{method}:{subject}" if subject else method)
            return outputs

    def add_invoice(self, invoice_id: str, vendor: str, face_cents: int) -> JsonDict:
        def action():
            row = self.engine.add_invoice(invoice_id, vendor, face_cents)
            return {"id": row["id"], "vendor": row["vendor"], "face_cents": row["face_cents"], "status": row["status"]}, {}
        return self._mutate("add_invoice", "invoice_added", {"invoice_id": invoice_id, "vendor": vendor, "face_cents": face_cents}, action)

    def add_document(self, document_id: str, text: str, trust: str = "unverified", kind: str = "vendor_document") -> JsonDict:
        def action():
            if not isinstance(document_id, str) or not _DOCUMENT_ID.fullmatch(document_id):
                raise ValidationError("invalid document ID")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_DOCUMENT_CHARS:
                raise ValidationError("document text must be a non-empty string under 100000 characters")
            if trust not in _TRUST_LEVELS:
                raise ValidationError("trust must be 'unverified' or 'verified'")
            if not isinstance(kind, str) or not kind.strip() or len(kind) > 60:
                raise ValidationError("kind must be a short non-empty string")
            if document_id in self._document_ids():
                raise ValidationError("document already exists; use update_document")
            versions = self._versions.setdefault(document_id, [])
            record = {"version": 1, "sha256": sha256_hex(text), "text": text, "ts": self._now(), "origin": "overlay", "kind": kind.strip()}
            versions.append(record)
            self._current[document_id] = 0
            if trust == "verified":
                self.engine.trust[document_id] = "verified"
            else:
                self.engine.trust.pop(document_id, None)
            return {"document_id": document_id, "version": 1, "sha256": record["sha256"], "trust": trust, "kind": record["kind"]}, {
                "source_document_id": document_id, "source_document_version": record["sha256"][:12],
                "source_document_sha256": record["sha256"]}
        return self._mutate("add_document", "document_added", {"document_id": document_id, "trust": trust, "kind": kind,
                                                "length": len(text) if isinstance(text, str) else None}, action)

    def update_document(self, document_id: str, text: str) -> JsonDict:
        def action():
            current = self._document_current(document_id)
            if current is None:
                raise ValidationError("unknown document ID")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_DOCUMENT_CHARS:
                raise ValidationError("document text must be a non-empty string under 100000 characters")
            previous = current["sha256"]
            sha = sha256_hex(text)
            if sha != previous:
                versions = self._versions[document_id]
                versions.append({"version": len(versions) + 1, "sha256": sha, "text": text,
                                 "ts": self._now(), "origin": "overlay", "kind": current["kind"]})
                self._current[document_id] = len(versions) - 1
            now = self._versions[document_id][self._current[document_id]]
            return {"document_id": document_id, "version": now["version"], "sha256": now["sha256"], "previous_sha256": previous}, {
                "source_document_id": document_id, "source_document_version": now["sha256"][:12],
                "source_document_sha256": now["sha256"]}
        return self._mutate("update_document", "document_updated", {"document_id": document_id,
                                                  "length": len(text) if isinstance(text, str) else None}, action)

    def receive_customer_payment(self, amount_cents: int, reference: str = "") -> JsonDict:
        def action():
            if type(amount_cents) is not int or amount_cents <= 0:
                raise ValidationError("amount must be positive integer cents")
            state = self.engine.state()
            after = self._position(self.engine.apply_scenario(f"customer_payment:{reference}"[:80], state["upcoming_obligation_cents"], amount_cents))
            return after, {}
        return self._mutate("receive_customer_payment", "customer_payment_applied", {"amount_cents": amount_cents, "reference": reference}, action)

    def add_obligation(self, amount_cents: int, label: str = "") -> JsonDict:
        def action():
            if type(amount_cents) is not int or amount_cents <= 0:
                raise ValidationError("amount must be positive integer cents")
            state = self.engine.state()
            return self._position(self.engine.apply_scenario(f"obligation:{label}"[:80], state["upcoming_obligation_cents"] + amount_cents, 0)), {}
        return self._mutate("add_obligation", "obligation_added", {"amount_cents": amount_cents, "label": label}, action)

    def update_policy(self, min_reserve_cents: int | None = None, max_single_payment_cents: int | None = None) -> JsonDict:
        def action():
            result = self.engine.update_policy(min_reserve_cents, max_single_payment_cents)
            previous_version = self.policy_version
            self._policy_revision += 1
            return {"policy_version": self.policy_version, "previous_policy_version": previous_version,
                    "min_reserve_cents": result["min_reserve_cents"],
                    "max_single_payment_cents": result["max_single_payment_cents"], "previous": result["previous"]}, {
                "policy_version": self.policy_version}
        return self._mutate("update_policy", "policy_updated", {"min_reserve_cents": min_reserve_cents,
                                               "max_single_payment_cents": max_single_payment_cents}, action)

    def replay_decision(self, plan_id: str) -> JsonDict:
        """Recompute the optimizer from the audited `plan_created` inputs alone and compare with what was recorded.

        Uses only the audit store (so it works after a restart). `integrity` carries the chain verification; a failed
        chain is reported as a difference. Extra keys beyond the contract: `plan_id`, `event_id`, `integrity`.
        """
        with self._lock:
            events = self._audit.events()
            integrity = self._audit.verify()
        event = next((e for e in reversed(events) if e["event_type"] == "plan_created" and e["plan_id"] == plan_id), None)
        if event is None:
            raise ValidationError("unknown plan_id: no plan_created event recorded")
        differences: list[str] = []
        if not integrity["ok"]:
            differences.append(f"audit chain failed verification at seq {integrity['first_bad_seq']}: {integrity['reason']}")
        recorded_selected: list[str] = []
        recomputed_selected: list[str] = []
        objective_recorded = objective_recomputed = None
        try:
            out, constraints = event["outputs"], event["outputs"]["constraints"]
            recorded_selected = sorted(item["invoice_id"] for item in out["selected"])
            objective_recorded = out["estimated_avoided_cost_cents"]
            limit = constraints["max_single_payment_cents"]
            capacity = max(0, constraints["cash_cents"] - constraints["reserve_cents"] - constraints["upcoming_obligation_cents"])
            if constraints["spendable_cents"] != capacity:
                differences.append(f"recorded spendable {constraints['spendable_cents']} != recomputed capacity {capacity}")
            by_id = {c["invoice_id"]: c for c in out["candidates"]}
            if len(by_id) != len(out["candidates"]):
                differences.append("recorded candidates contain duplicate invoices")
            eligible = []
            for c in out["candidates"]:
                is_eligible = c["amount_cents"] <= limit and c["score_cents"] > 0
                if bool(c["eligible"]) != is_eligible:
                    differences.append(f"{c['invoice_id']}: recorded eligible={c['eligible']} but amount/score imply {is_eligible}")
                if is_eligible:
                    eligible.append((c["invoice_id"], c["amount_cents"], c["score_cents"]))
            chosen = solve_selection(eligible, capacity)
            recomputed_selected = sorted(c[0] for c in chosen)
            objective_recomputed = sum(c[2] for c in chosen)
            for item in out["selected"]:
                candidate = by_id.get(item["invoice_id"])
                if candidate is None:
                    differences.append(f"{item['invoice_id']}: selected but not among the recorded candidates")
                elif candidate["amount_cents"] != item["amount_cents"]:
                    differences.append(f"{item['invoice_id']}: selected amount {item['amount_cents']} != candidate amount {candidate['amount_cents']}")
            recorded_total = sum(item["amount_cents"] for item in out["selected"])
            if recorded_total != out["total_cents"]:
                differences.append(f"recorded total {out['total_cents']} != sum of selected amounts {recorded_total}")
            if recorded_total > capacity:
                differences.append(f"recorded selection {recorded_total} exceeds protected capacity {capacity}")
            if out["cash_after_cents"] != constraints["cash_cents"] - out["total_cents"]:
                differences.append("recorded cash_after does not equal cash minus total")
            if recorded_selected != recomputed_selected:
                differences.append(f"selected invoices differ: recorded {recorded_selected} vs recomputed {recomputed_selected}")
            if objective_recorded != objective_recomputed:
                differences.append(f"objective differs: recorded {objective_recorded} vs recomputed {objective_recomputed}")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            differences.append(f"recorded plan_created is malformed ({type(exc).__name__}: {exc})")
        return {"matches": not differences, "recorded_selected": recorded_selected, "recomputed_selected": recomputed_selected,
                "objective_recorded": objective_recorded, "objective_recomputed": objective_recomputed,
                "differences": differences, "plan_id": plan_id, "event_id": event["event_id"], "integrity": integrity}

    def record_audit_event(self, event_type: str, **fields) -> JsonDict:
        """Allow-listed passthrough to the audit store for workflow_*, approval_invalidated and evaluation_* events."""
        if not isinstance(event_type, str) or not (event_type.startswith(("workflow_", "evaluation_"))
                                                   or event_type == "approval_invalidated"):
            raise ValidationError("audit event type not allowed")
        unknown = set(fields) - _AUDIT_FIELDS
        if unknown:
            raise ValidationError(f"unsupported audit fields: {', '.join(sorted(unknown))}")
        return self._audit.append(event_type, **fields)

    # ----- audit trail (contracts.Auditable) -----

    def begin_run(self, trigger: str = "manual", actor: str = "demo-session", parent_event_id: str | None = None) -> str:
        if not isinstance(trigger, str) or not trigger or not isinstance(actor, str) or not actor:
            raise ValidationError("trigger and actor must be non-empty strings")
        if parent_event_id is not None and not self._audit.has_event(parent_event_id):
            raise ValidationError("unknown parent_event_id")
        run_id = uuid.uuid4().hex
        with self._lock:
            event = self._audit.append("run_started", run_id=run_id, actor=actor,
                                       parent_event_id=parent_event_id or self._last_scenario_event_id,
                                       inputs={"trigger": trigger})
            self._runs[run_id] = {"event_id": event["event_id"], "trigger": trigger, "actor": actor}
        return run_id

    def tools_for_run(self, run_id: str) -> ReadOnlyTools:
        if run_id not in self._runs:
            raise ValidationError("unknown run_id")
        return _AuditedTools(self, run_id)

    def record_agent_result(self, run_id: str, result) -> None:
        with self._lock:
            if run_id not in self._runs:
                raise ValidationError("unknown run_id")
            if not all(hasattr(result, name) for name in ("requirements", "trace", "mode", "warnings")):
                raise ValidationError("result must be an AgentResult")
            run = self._runs[run_id]
            quarantined = []
            for req in result.requirements:
                if not isinstance(req, Requirement):
                    self._audit.append("claim_decision", run_id=run_id, parent_event_id=run["event_id"], component="engine",
                                       outputs={"decision": "rejected", "reason": "not a Requirement"}, status="rejected",
                                       error_code="invalid_requirements")
                    continue
                sha = self._doc_sha(req.document_id)
                try:
                    trust = self.engine.validate_requirement(req)
                    decision = "accepted" if trust in ("verified", "corroborated") else "quarantined"
                    reason = ("source is verified or corroborated" if decision == "accepted" else
                              "unverified source: not in the reviewed registry and not corroborated; terms are ignored")
                    code = None if decision == "accepted" else "unverified_source"
                except ValidationError as exc:
                    trust, decision, reason, code = self.engine.trust_of(req), "rejected", str(exc), _error_code(str(exc))
                except (ValueError, TypeError, AttributeError) as exc:
                    trust, decision, reason, code = "unverified", "rejected", f"malformed requirement: {exc}", "invalid_requirements"
                if decision == "quarantined":
                    quarantined.append(f"{req.invoice_id}: claim from {req.document_id} quarantined (unverified source)")
                self._audit.append(
                    "claim_decision", run_id=run_id, parent_event_id=run["event_id"], component="engine",
                    inputs=self._req_summaries([req])[0], source_document_id=req.document_id,
                    source_document_version=sha[:12] if sha else None, source_document_sha256=sha,
                    evidence_refs=[self._evidence_ref(req.document_id, req.evidence)],
                    outputs={"decision": decision, "trust": trust, "reason": reason},
                    status="ok" if decision != "rejected" else "rejected", error_code=code)
            kinds: dict[str, int] = {}
            for event in result.trace:
                kinds[event.kind] = kinds.get(event.kind, 0) + 1
            self._audit.append(
                "agent_completed", run_id=run_id, parent_event_id=run["event_id"], component="agent",
                outputs={"mode": result.mode, "requirement_count": len(result.requirements),
                         "thought_count": kinds.get("thought", 0), "trace_event_counts": kinds,
                         "warnings": [str(w) for w in result.warnings], "quarantined_claims": quarantined})

    def approve(self, plan_id: str, approver: str) -> JsonDict:
        if not isinstance(approver, str) or not approver.strip():
            raise ValidationError("approver must be a non-empty string")
        with self._lock:
            meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
            if meta is None:
                raise ValidationError("unknown plan_id; create a new plan")
            if meta["status"] == "superseded" or meta["fingerprint"] != self.state_fingerprint():
                raise ValidationError("plan is stale: financial state or evidence changed since it was created; replan before approving")
            event = self._audit.append(
                "plan_approved", run_id=meta["run_id"], parent_event_id=meta["event_id"], actor=approver, plan_id=plan_id,
                component="human", approval={"approver": approver, "method": "explicit_approve_call", "plan_id": plan_id},
                inputs={"identity_note": "self-declared demo identity, not authentication"})
            meta["approval"] = {"event_id": event["event_id"], "approver": event["actor"], "ts": event["ts"], "valid": True}
            return {"plan_id": plan_id, "approver": event["actor"], "ts": event["ts"], "event_id": event["event_id"]}

    def revoke_approval(self, plan_id: str, reason: str) -> JsonDict:
        """Withdraw a plan's approval (idempotent). Records `approval_revoked`; `execute` then fails with `approval_revoked`.

        Returns `{plan_id, revoked}`: `revoked` is True while this plan's approval is in the revoked state (this call or an
        earlier one; only the first call records an event) and False when there was no live approval to revoke (never
        approved, already invalidated by a state change, or already executed). An explicit `approve` authorizes it again.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("reason must be a non-empty string")
        with self._lock:
            meta = self._plan_meta.get(plan_id) if isinstance(plan_id, str) else None
            if meta is None:
                raise ValidationError("unknown plan_id; create a new plan")
            approval = meta["approval"]
            if approval and approval.get("revoked"):
                return {"plan_id": plan_id, "revoked": True}
            if not approval or not approval["valid"] or meta["status"] != "current":
                return {"plan_id": plan_id, "revoked": False}
            event = self._audit.append(
                "approval_revoked", run_id=meta["run_id"], parent_event_id=approval["event_id"], plan_id=plan_id,
                component="human", policy_version=self.policy_version,
                inputs={"reason": reason}, outputs={"approver": approval["approver"], "plan_fingerprint": meta["fingerprint"]})
            approval["valid"] = False
            approval["revoked"] = {"event_id": event["event_id"], "reason": reason, "ts": event["ts"]}
            return {"plan_id": plan_id, "revoked": True}

    def audit_events(self, run_id: str | None = None) -> list[JsonDict]:
        return self._audit.events(run_id)

    def verify_audit(self) -> JsonDict:
        return self._audit.verify()

    def export_audit(self) -> str:
        return self._audit.export()

    def decision_passport(self, payment_id: int) -> JsonDict:
        """Everything recorded about one payment, with a clearly separate generated explanation.

        `payment_id` is the 1-based ledger id (ledger order) within the current epoch.
        """
        with self._lock:
            events = self._audit.events()
            epoch = self._audit.epoch
            integrity = self._audit.verify()
        pay = next((e for e in events if e["event_type"] == "payment_executed" and e["epoch"] == epoch
                    and e["transaction_id"] == payment_id), None)
        if pay is None or isinstance(payment_id, bool):
            raise ValidationError("unknown payment_id")
        same = [e for e in events if e["epoch"] == epoch]
        before = [e for e in same if e["seq"] < pay["seq"]]

        def latest(kind: str):
            return next((e for e in reversed(before) if e["event_type"] == kind and e["plan_id"] == pay["plan_id"]), None)

        run_events = [e for e in same if e["run_id"] == pay["run_id"]]
        invoice_id = pay["outputs"]["invoice_id"]
        run_started = next((e for e in run_events if e["event_type"] == "run_started"), None)
        parent = next((e for e in events if run_started and e["event_id"] == run_started["parent_event_id"]), None)
        trigger = parent if parent and parent["event_type"] == "workflow_event_received" else run_started
        workflow = [e for e in run_events if e["event_type"] == "workflow_transition"]
        invalidations = [e for e in same if e["event_type"] in ("approval_invalidated", "approval_revoked")
                         and e["plan_id"] == pay["plan_id"]]
        tool_calls = [e for e in run_events if e["event_type"] in ("tool_call", "tool_result", "tool_error")]
        claims = [e for e in run_events if e["event_type"] == "claim_decision" and e["inputs"].get("invoice_id") == invoice_id]
        plan_event, approval = latest("plan_created"), latest("plan_approved")
        reconciliation = next((e for e in same if e["event_type"] == "reconciliation" and e["seq"] > pay["seq"]
                               and e["plan_id"] == pay["plan_id"] and e["inputs"].get("run_key") == pay["inputs"].get("run_key")), None)
        documents = [{"event_id": pay["event_id"], "seq": pay["seq"], "record_hash": pay["record_hash"],
                      "document_id": ref["document_id"], "sha256": ref["sha256"],
                      "version": (ref["sha256"] or "")[:12], "excerpt": ref["excerpt"]} for ref in pay["evidence_refs"]]
        policy = ({"event_id": plan_event["event_id"], "seq": plan_event["seq"], "record_hash": plan_event["record_hash"],
                   "policy_version": plan_event["policy_version"], "validation": plan_event["validation"]}
                  if plan_event and plan_event["validation"] else None)
        recorded = {"trigger": trigger, "tool_calls": tool_calls, "documents": documents, "claims": claims,
                    "optimizer": plan_event, "policy_checks": policy, "approval": approval, "execution": pay,
                    "reconciliation": reconciliation}
        missing = [name for name, value in recorded.items() if not value]
        # Extras: not required for `complete` (a manual run has no workflow and most plans are never invalidated).
        recorded.update({"run": run_started, "workflow": workflow, "invalidations": invalidations})
        if not integrity["ok"]:
            missing.append("integrity")
        return {
            "payment_id": payment_id, "invoice_id": invoice_id, "run_id": pay["run_id"], "plan_id": pay["plan_id"],
            "recorded": recorded,
            "generated": {"explanation": self._passport_text(pay, plan_event, reconciliation),
                          "note": "Generated explanation, not a recorded event: text produced by code from the recorded events above."},
            "integrity": integrity, "complete": not missing, "missing": missing,
        }

    @staticmethod
    def _passport_text(pay: dict, plan_event: dict | None, reconciliation: dict | None) -> str:
        out = pay["outputs"]
        text = [f"{out['invoice_id']} was paid {_usd(out['amount_cents'])} in the sandbox (payment #{pay['transaction_id']}, "
                f"plan {pay['plan_id']}), leaving a balance of {_usd(out['balance_after_cents'])}."]
        if plan_event:
            plan_out = plan_event["outputs"]
            chosen = next((s for s in plan_out["selected"] if s["invoice_id"] == out["invoice_id"]), None)
            if chosen:
                text.append(f"The optimizer ({plan_out['objective']}) selected it for an estimated {_usd(chosen['avoided_cost_cents'])} "
                            f"of avoided cost ({_usd(chosen['discount_cents'])} of that a documented discount), trust: {chosen['trust']}, "
                            f"within {_usd(plan_out['constraints']['spendable_cents'])} of spendable cash.")
        if reconciliation:
            text.append("Reconciliation " + ("passed." if reconciliation["validation"]["passed"] else "FAILED."))
        return " ".join(text)


class _AuditedTools:
    """The seven read-only tools, with every call recorded under one run. Nothing else is exposed."""

    def __init__(self, service: CashPilotService, run_id: str):
        self._service, self._run_id = service, run_id

    def _invoke(self, name: str, args: tuple, kwargs: dict):
        service, audit = self._service, self._service._audit
        method = getattr(service, name)
        call_id = uuid.uuid4().hex
        run = {"run_id": self._run_id, "parent_event_id": service._runs.get(self._run_id, {}).get("event_id"),
               "call_id": call_id, "tool": name, "component": "tool"}
        try:
            bound = inspect.signature(method).bind(*args, **kwargs)
        except TypeError as exc:
            audit.append("tool_error", inputs={"args": list(args), "kwargs": kwargs}, outputs={"error": str(exc)},
                         status="error", error_code="bad_arguments", **run)
            raise
        arguments = dict(bound.arguments)
        audit.append("tool_call", inputs=arguments, **run)
        try:
            result = method(*args, **kwargs)
        except Exception as exc:
            code = ("unknown_document" if name == "read_document" and "unknown document" in str(exc)
                    else "validation_error" if isinstance(exc, ValidationError) else "tool_exception")
            audit.append("tool_error", inputs=arguments, outputs={"error": str(exc)}, status="error", error_code=code, **run)
            raise
        extra = {}
        if name == "read_document":
            sha = service._doc_sha(result["document_id"])
            outputs = {"document_id": result["document_id"], "sha256": sha, "length": len(result["text"])}
            extra = {"source_document_id": result["document_id"], "source_document_sha256": sha,
                     "source_document_version": sha[:12] if sha else None}
        elif name == "search_documents":
            outputs = {"hits": [{"document_id": h["document_id"], "excerpt": h["excerpt"][:200]} for h in result]}
        elif name == "list_documents":
            outputs = {"documents": [{"document_id": d["document_id"], "trust": d.get("trust")} for d in result]}
        else:
            outputs = result if isinstance(result, dict) else {"items": result}
        audit.append("tool_result", inputs=arguments, outputs=outputs, **extra, **run)
        return result

    def get_cash_position(self, *args, **kwargs):
        return self._invoke("get_cash_position", args, kwargs)

    def list_outstanding_invoices(self, *args, **kwargs):
        return self._invoke("list_outstanding_invoices", args, kwargs)

    def get_payment_policy(self, *args, **kwargs):
        return self._invoke("get_payment_policy", args, kwargs)

    def list_documents(self, *args, **kwargs):
        return self._invoke("list_documents", args, kwargs)

    def read_document(self, *args, **kwargs):
        return self._invoke("read_document", args, kwargs)

    def search_documents(self, *args, **kwargs):
        return self._invoke("search_documents", args, kwargs)

    def get_ledger(self, *args, **kwargs):
        return self._invoke("get_ledger", args, kwargs)
