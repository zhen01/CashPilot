"""Thin facade over CashEngine implementing the shared Service and ReadOnlyTools contracts.

All financial decisions stay in the engine. This module only shapes JSON, serves
documents as read-only data, and tracks the plans it has issued.
"""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import threading

from .engine import DATA_DIR, CashEngine, Plan, Requirement, ValidationError

JsonDict = dict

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

    def __init__(self, db_path: str | Path = ":memory:", data_dir: Path = DATA_DIR, seed_path: Path | None = None):
        self._db_path = str(db_path)
        self._data_dir = Path(data_dir)
        self._documents_dir = self._data_dir / "documents"
        self._seed_path = Path(seed_path) if seed_path else self._data_dir / "seed.json"
        self._lock = threading.RLock()
        self._plans: dict[str, tuple[Plan, tuple[Requirement, ...], tuple[str, ...]]] = {}
        self._engine: CashEngine | None = None
        self.reset()

    # ----- lifecycle -----

    def reset(self) -> None:
        """Recreate the database from the seed file; forgets every issued plan."""
        with self._lock:
            if self._engine is not None:
                self._engine.close()
            if self._db_path != ":memory:":
                path = Path(self._db_path)
                for suffix in ("", "-wal", "-shm", "-journal"):
                    Path(str(path) + suffix).unlink(missing_ok=True)
            engine = CashEngine(self._db_path, self._documents_dir, check_same_thread=False,
                            trust_path=self._data_dir / "sources.json")
            engine.seed(self._seed_path)
            self._engine = engine
            self._plans.clear()

    def close(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.close()
                self._engine = None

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

    def _document_ids(self) -> list[str]:
        if not self._documents_dir.is_dir():
            return []
        return sorted(p.name for p in self._documents_dir.glob("*.md") if p.is_file() and not p.is_symlink())

    def list_documents(self) -> list[JsonDict]:
        result = []
        for document_id in self._document_ids():
            text = (self._documents_dir / document_id).read_text()
            first = _sentences(text)[0] if text.strip() else document_id
            result.append({"document_id": document_id, "title": first, "trust": self.engine.document_trust(document_id)})
        return result

    def read_document(self, document_id: str) -> JsonDict:
        if not isinstance(document_id, str) or not _DOCUMENT_ID.fullmatch(document_id) or document_id not in self._document_ids():
            raise ValidationError("unknown document ID")
        return {"document_id": document_id, "text": (self._documents_dir / document_id).read_text()}

    def search_documents(self, query: str) -> list[JsonDict]:
        if not isinstance(query, str):
            raise ValidationError("query must be a string")
        needle = query.strip().lower()
        if not needle:
            return []
        hits = []
        for document_id in self._document_ids():
            for sentence in _sentences((self._documents_dir / document_id).read_text()):
                if needle in sentence.lower():
                    hits.append({"document_id": document_id, "excerpt": sentence})
        return hits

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
        if name not in SCENARIOS:
            raise ValidationError(f"unknown scenario: {name!r}")
        _, _, obligation, inflow = SCENARIOS[name]
        with self._lock:
            if inflow and any(row["name"] == name and row["cash_delta_cents"] for row in self.engine.scenario_audit()):
                inflow = 0
            return self._position(self.engine.apply_scenario(name, obligation, inflow))

    def scenario_history(self) -> list[JsonDict]:
        """Audit trail of applied scenarios (not part of the shared protocol)."""
        with self._lock:
            return [dict(row) for row in self.engine.scenario_audit()]

    # ----- planning and execution -----

    def plan(self, requirements: list[Requirement]) -> JsonDict:
        if not isinstance(requirements, (list, tuple)) or not all(isinstance(r, Requirement) for r in requirements):
            raise ValidationError("requirements must be a list of Requirement")
        reqs = tuple(requirements)
        with self._lock:
            try:
                plan = self.engine.plan(list(reqs))
                candidates = {c[0]: c for c in self.engine.candidates(list(reqs))}
            except ValidationError:
                raise
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationError(f"unsupported requirement: {exc}") from exc
            state = self.engine.state()
            invoices = self.engine.outstanding()
            plan_id = self._plan_id(state, plan, reqs)
            self._plans[plan_id] = (plan, reqs, tuple(i["id"] for i in invoices))
            return self._view(plan_id, plan, reqs, state, invoices, candidates)

    @staticmethod
    def _plan_id(state: dict, plan: Plan, reqs: tuple[Requirement, ...]) -> str:
        body = {
            "state": state,
            "payments": [list(p) for p in plan.payments],
            "requirements": sorted((asdict(r) for r in reqs), key=lambda r: r["invoice_id"]),
        }
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]

    def _view(self, plan_id: str, plan: Plan, reqs: tuple[Requirement, ...], state: dict,
              invoices: list[dict], candidates: dict) -> JsonDict:
        by_req = {r.invoice_id: r for r in reqs}
        by_inv = {i["id"]: i for i in invoices}
        paid = dict(plan.payments)
        spendable = max(0, state["cash_cents"] - state["reserve_cents"] - state["upcoming_obligation_cents"])
        remaining = spendable - plan.total_cents
        limit = state["max_single_payment_cents"]
        payments, deferred = [], []
        for invoice in invoices:
            iid = invoice["id"]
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
        if not isinstance(run_key, str) or not run_key:
            raise ValidationError("run key is required")
        with self._lock:
            record = self._plans.get(plan_id) if isinstance(plan_id, str) else None
            if record is None:
                raise ValidationError("unknown plan_id; create a new plan")
            plan, reqs, outstanding_ids = record
            keys = [f"{run_key}:{invoice_id}" for invoice_id, _ in plan.payments]
            existing = {row["idempotency_key"] for row in self.engine.ledger()}
            replayed = bool(keys) and all(key in existing for key in keys)
            if not replayed:
                state = self.engine.state()
                current = (state["as_of"], state["cash_cents"], state["reserve_cents"], state["upcoming_obligation_cents"])
                if current != (plan.as_of, plan.cash_cents, plan.reserve_cents, plan.upcoming_obligation_cents) \
                        or tuple(i["id"] for i in self.engine.outstanding()) != outstanding_ids:
                    raise ValidationError("plan is stale: financial state changed since it was created; replan")
            try:
                rows = self.engine.execute_plan(plan, list(reqs), run_key)
            except ValidationError:
                raise
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationError(f"execution rejected: {exc}") from exc
            return {
                "payments": [self._ledger_row(row) for row in rows],
                "cash_after_cents": self.engine.state()["cash_cents"],
                "replayed": replayed,
            }
