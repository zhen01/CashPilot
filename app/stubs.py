"""Offline stand-ins for the Engine and Agent streams.

``StubService`` is a thin adapter over the existing ``CashEngine`` that speaks the
``Service`` JSON shapes and ``PlanView`` from AGENTS.md. ``StubAgent`` replays a
canned trace and returns requirements from ``data/requirements.json``. Both are
replaced by the real classes through ``app/wiring.py``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
import weakref
from pathlib import Path

from cashpilot.contracts import AgentResult, TraceEvent
from cashpilot.engine import (
    DATA_DIR,
    CashEngine,
    Plan,
    Requirement,
    ValidationError,
    load_requirements,
)

FIXTURE_TRACE = Path(__file__).resolve().parent / "fixtures" / "trace.json"

# name -> (title, description, upcoming obligation, sandbox cash added once); mirrors cashpilot.service.
_SCENARIO_DEFS = {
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
_BASELINE_DOCUMENTS = {
    "cloud_contract.md", "logistics_contract.md", "software_contract.md",
    "marketing_contract.md", "equipment_contract.md",
}


def _trust_of(document_id: str) -> str:
    """Trust from data/sources.json when present (fail closed); else the five reviewed demo documents."""
    registry = DATA_DIR / "sources.json"
    if registry.is_file():
        entry = json.loads(registry.read_text()).get(document_id) or {}
        return "verified" if entry.get("trust") == "verified" else "unverified"
    return "verified" if document_id in _BASELINE_DOCUMENTS else "unverified"


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


class StubService:
    """``Service`` implementation over ``CashEngine``.

    A fresh SQLite connection is opened per call so the object is safe to use
    from Streamlit's per-run script threads.
    """

    def __init__(self, db_dir: str | Path | None = None) -> None:
        self._owns_dir = db_dir is None
        self._dir = Path(db_dir) if db_dir else Path(tempfile.mkdtemp(prefix="cashpilot-stub-"))
        self._db = self._dir / "cashpilot.db"
        if self._owns_dir:
            weakref.finalize(self, shutil.rmtree, str(self._dir), True)
        self._plans: dict[str, tuple[Plan, list[Requirement], dict]] = {}
        self.reset()

    def _engine(self) -> CashEngine:
        return CashEngine(self._db)

    def close(self) -> None:
        if self._owns_dir:
            shutil.rmtree(self._dir, ignore_errors=True)

    # --- state -----------------------------------------------------------
    def reset(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(self._db) + suffix).unlink(missing_ok=True)
        self._plans = {}
        engine = self._engine()
        try:
            engine.seed()
        finally:
            engine.close()

    def get_cash_position(self) -> dict:
        engine = self._engine()
        try:
            s = engine.state()
        finally:
            engine.close()
        spendable = max(0, s["cash_cents"] - s["reserve_cents"] - s["upcoming_obligation_cents"])
        return {
            "as_of": s["as_of"],
            "cash_cents": s["cash_cents"],
            "reserve_cents": s["reserve_cents"],
            "upcoming_obligation_cents": s["upcoming_obligation_cents"],
            "spendable_cents": spendable,
        }

    def list_outstanding_invoices(self) -> list[dict]:
        engine = self._engine()
        try:
            return [{"id": i["id"], "vendor": i["vendor"], "face_cents": i["face_cents"]} for i in engine.outstanding()]
        finally:
            engine.close()

    def get_payment_policy(self) -> dict:
        engine = self._engine()
        try:
            maximum = engine.state()["max_single_payment_cents"]
        finally:
            engine.close()
        return {
            "max_single_payment_cents": maximum,
            "sandbox_only": True,
            "whole_invoices_only": True,
            "rules": [
                "Cash must never fall below the minimum reserve.",
                "Upcoming obligations are protected before any vendor payment.",
                "Whole invoices only; no partial payments.",
                "Sandbox only: no real money moves.",
            ],
        }

    def get_ledger(self) -> list[dict]:
        engine = self._engine()
        try:
            return [
                {
                    "invoice_id": r["invoice_id"],
                    "idempotency_key": r["idempotency_key"],
                    "amount_cents": r["amount_cents"],
                    "balance_after_cents": r["balance_after_cents"],
                    "sandbox": bool(r["sandbox"]),
                }
                for r in engine.ledger()
            ]
        finally:
            engine.close()

    # --- documents -------------------------------------------------------
    def list_documents(self) -> list[dict]:
        docs = sorted(DATA_DIR.joinpath("documents").glob("*.md"))
        return [
            {"document_id": p.name, "title": p.read_text().splitlines()[0].lstrip("# ").strip(), "trust": _trust_of(p.name)}
            for p in docs
        ]

    def read_document(self, document_id: str) -> dict:
        if not isinstance(document_id, str) or Path(document_id).name != document_id:
            raise ValidationError("invalid document ID")
        path = DATA_DIR / "documents" / document_id
        if not path.is_file():
            raise ValidationError(f"unknown document: {document_id}")
        return {"document_id": document_id, "text": path.read_text()}

    def search_documents(self, query: str) -> list[dict]:
        needle = str(query).lower()
        hits = []
        for doc in self.list_documents():
            text = self.read_document(doc["document_id"])["text"]
            for sentence in re.split(r"(?<=[.!?])\s+", text):
                if needle and needle in sentence.lower():
                    hits.append({"document_id": doc["document_id"], "excerpt": sentence.strip()})
        return hits

    # --- scenarios -------------------------------------------------------
    def list_scenarios(self) -> list[dict]:
        return [{"name": n, "title": t, "description": d} for n, (t, d, _, _) in _SCENARIO_DEFS.items()]

    def apply_scenario(self, name: str) -> dict:
        if name not in _SCENARIO_DEFS:
            raise ValidationError(f"unknown scenario: {name!r}")
        _, _, obligation, inflow = _SCENARIO_DEFS[name]
        engine = self._engine()
        try:
            if inflow and any(r["name"] == name and r["cash_delta_cents"] for r in engine.scenario_audit()):
                inflow = 0
            engine.apply_scenario(name, obligation, inflow)
        finally:
            engine.close()
        return self.get_cash_position()

    # --- planning --------------------------------------------------------
    def plan(self, requirements: list[Requirement]) -> dict:
        requirements = list(requirements)
        engine = self._engine()
        try:
            plan = engine.plan(requirements)
            state = engine.state()
            candidates = {c[0]: c for c in engine._candidates(requirements)}
            invoices = {i["id"]: i for i in engine.outstanding()}
        finally:
            engine.close()
        by_id = {r.invoice_id: r for r in requirements}
        chosen = {invoice_id for invoice_id, _ in plan.payments}
        payments = []
        for invoice_id, amount in plan.payments:
            face = invoices[invoice_id]["face_cents"]
            req = by_id[invoice_id]
            payments.append({
                "invoice_id": invoice_id,
                "vendor": invoices[invoice_id]["vendor"],
                "face_cents": face,
                "amount_cents": amount,
                "discount_cents": face - amount,
                "avoided_cost_cents": candidates[invoice_id][2],
                "document_id": req.document_id,
                "evidence": req.evidence,
                "trust": _trust_of(req.document_id),
            })
        capacity = max(0, state["cash_cents"] - state["reserve_cents"] - state["upcoming_obligation_cents"])
        deferred = []
        for invoice_id, amount, score in candidates.values():
            if invoice_id in chosen:
                continue
            if amount > state["max_single_payment_cents"]:
                reason = "Over the single-payment limit."
            elif score <= 0:
                reason = "No avoidable cost documented before the next planning window."
            else:
                reason = f"Over capacity: paying it would breach protected cash (spendable ${capacity / 100:,.2f})."
            deferred.append({"invoice_id": invoice_id, "vendor": invoices[invoice_id]["vendor"], "reason": reason})
        total = plan.total_cents
        digest = hashlib.sha256(json.dumps(
            [plan.as_of, plan.cash_cents, plan.reserve_cents, plan.upcoming_obligation_cents,
             list(plan.payments), plan.estimated_avoided_cost_cents], sort_keys=True).encode()).hexdigest()
        view = {
            "plan_id": digest[:16],
            "as_of": plan.as_of,
            "cash_cents": plan.cash_cents,
            "reserve_cents": plan.reserve_cents,
            "upcoming_obligation_cents": plan.upcoming_obligation_cents,
            "spendable_cents": capacity,
            "payments": payments,
            "deferred": deferred,
            "total_cents": total,
            "cash_after_cents": plan.cash_cents - total,
            "estimated_avoided_cost_cents": plan.estimated_avoided_cost_cents,
        }
        self._plans[view["plan_id"]] = (plan, requirements, view)
        return view

    def explain_plan(self, plan_id: str) -> dict:
        record = self._plans.get(plan_id) if isinstance(plan_id, str) else None
        if record is None:
            raise ValidationError("unknown plan_id; create a new plan")
        plan, requirements, _ = record
        engine = self._engine()
        try:
            face = {i["id"]: i["face_cents"] for i in engine.outstanding()}
        finally:
            engine.close()
        if any(invoice_id not in face for invoice_id, _ in plan.payments):
            raise ValidationError("plan is stale: invoices were paid since it was created")
        by_req = {r.invoice_id: r for r in requirements}
        face_total = sum(face[i] for i, _ in plan.payments)
        discounts = [
            {
                "invoice_id": i, "discount_cents": face[i] - amount, "percent": by_req[i].discount_percent,
                "deadline": by_req[i].discount_deadline, "document_id": by_req[i].document_id,
                "evidence": by_req[i].evidence, "trust": _trust_of(by_req[i].document_id),
            }
            for i, amount in plan.payments if face[i] != amount
        ]
        paid = ", ".join(i for i, _ in plan.payments) or "no invoices"
        parts = [f"The selected invoices ({paid}) have a combined face value of {_usd(face_total)}."]
        for d in discounts:
            parts.append(f"{d['invoice_id']} is paid on {plan.as_of}, on or before its {d['deadline']} discount deadline, "
                         f"so the documented {d['percent']}% discount ({_usd(d['discount_cents'])}) applies.")
        parts.append(f"The sandbox payment total is therefore {_usd(plan.total_cents)}.")
        return {
            "plan_id": plan_id,
            "face_total_cents": face_total,
            "discount_total_cents": face_total - plan.total_cents,
            "total_cents": plan.total_cents,
            "discounts": discounts,
            "summary": " ".join(parts),
            "provenance": {
                "business_findings": "Due dates, fees, losses and discounts are proposed by the agent (stub replay of a "
                                     "canned trace) and accepted only when quoted verbatim from a source document.",
                "decisions": "Which invoices are paid, the payment amounts, and the totals are computed by the deterministic "
                             "MILP engine and independently validated; no LLM output sets an amount.",
            },
        }

    def execute(self, plan_id: str, run_key: str) -> dict:
        if plan_id not in self._plans:
            raise ValidationError("unknown plan; create a new plan first")
        plan, requirements, _ = self._plans[plan_id]
        engine = self._engine()
        try:
            before = len(engine.ledger())
            rows = engine.execute_plan(plan, requirements, run_key)
            after = len(engine.ledger())
            cash_after = engine.state()["cash_cents"]
        finally:
            engine.close()
        return {
            "payments": [
                {
                    "invoice_id": r["invoice_id"],
                    "idempotency_key": r["idempotency_key"],
                    "amount_cents": r["amount_cents"],
                    "balance_after_cents": r["balance_after_cents"],
                    "sandbox": bool(r["sandbox"]),
                }
                for r in rows
            ],
            "cash_after_cents": cash_after,
            "replayed": bool(rows) and after == before,
        }


class StubAgent:
    """Replays ``fixtures/trace.json`` and proposes the fixture requirements."""

    def __init__(self, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = delay_seconds

    def run(self, tools, on_event=None) -> AgentResult:
        outstanding = {i["id"] for i in tools.list_outstanding_invoices()}
        unverified = [d["document_id"] for d in tools.list_documents() if d.get("trust", "verified") != "verified"]
        events: list[TraceEvent] = []

        def emit(kind: str, content: str, tool=None, arguments=None) -> None:
            event = TraceEvent(len(events) + 1, kind, content, tool, arguments or {})
            events.append(event)
            if on_event:
                on_event(event)
            if self.delay_seconds:
                time.sleep(self.delay_seconds)

        for raw in json.loads(FIXTURE_TRACE.read_text()):
            if raw["kind"] == "final":
                for document_id in unverified:
                    emit("warning", f"{document_id} is unverified; its claims are quarantined and ignored.")
            emit(raw["kind"], raw["content"], raw.get("tool"), raw.get("arguments"))
        requirements = tuple(r for r in load_requirements() if r.invoice_id in outstanding)
        return AgentResult(requirements=requirements, trace=tuple(events), mode="stub")  # type: ignore[arg-type]
