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

SCENARIOS = [
    {"name": "baseline", "title": "Baseline", "description": "No upcoming obligations."},
    {
        "name": "payroll_1500",
        "title": "Payroll run $1,500",
        "description": "A $1,500 obligation lands before the next plan. Applicable at any point in the demo.",
    },
    {
        "name": "tax_2000",
        "title": "Tax bill $2,000",
        "description": "A $2,000 obligation reduces spendable cash and changes the optimal plan on a fresh database.",
    },
]
_SCENARIO_OBLIGATION_CENTS = {"baseline": 0, "payroll_1500": 150_000, "tax_2000": 200_000}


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
        return [{"document_id": p.name, "title": p.read_text().splitlines()[0].lstrip("# ").strip()} for p in docs]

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
        return [dict(s) for s in SCENARIOS]

    def apply_scenario(self, name: str) -> dict:
        if name not in _SCENARIO_OBLIGATION_CENTS:
            raise ValidationError(f"unknown scenario: {name}")
        engine = self._engine()
        try:
            engine.set_upcoming_obligation(_SCENARIO_OBLIGATION_CENTS[name])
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
        events = []
        for raw in json.loads(FIXTURE_TRACE.read_text()):
            event = TraceEvent(raw["step"], raw["kind"], raw["content"], raw.get("tool"), raw.get("arguments") or {})
            events.append(event)
            if on_event:
                on_event(event)
            if self.delay_seconds:
                time.sleep(self.delay_seconds)
        requirements = tuple(r for r in load_requirements() if r.invoice_id in outstanding)
        return AgentResult(requirements=requirements, trace=tuple(events), mode="stub")  # type: ignore[arg-type]
