"""Money movement decisions and sandbox execution. No LLM output is trusted here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp


DATA_DIR = Path(__file__).resolve().parents[2] / "data"


class ValidationError(ValueError):
    """A plan, requirement, or payment violated a deterministic rule."""


@dataclass(frozen=True)
class Requirement:
    invoice_id: str
    document_id: str
    evidence: str
    due_date: str
    late_fee_cents: int
    operational_loss_cents: int
    discount_percent: int
    discount_deadline: str | None
    corroborated_by: str | None = None


@dataclass(frozen=True)
class Plan:
    as_of: str
    cash_cents: int
    reserve_cents: int
    upcoming_obligation_cents: int
    payments: tuple[tuple[str, int], ...]
    estimated_avoided_cost_cents: int

    @property
    def total_cents(self) -> int:
        return sum(amount for _, amount in self.payments)


def load_requirements(path: Path = DATA_DIR / "requirements.json") -> list[Requirement]:
    return [Requirement(**item) for item in json.loads(path.read_text())]


def _load_trust(path: Path | None) -> dict[str, str]:
    """Reviewed source registry. Missing, corrupt, or malformed entries fail closed (unverified)."""
    try:
        data = json.loads(Path(path).read_text()) if path else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: "verified" for name, entry in data.items()
            if isinstance(name, str) and isinstance(entry, dict) and entry.get("trust") == "verified"}


def _load_kinds(path: Path | None) -> dict[str, str]:
    try:
        data = json.loads(Path(path).read_text()) if path else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: entry["kind"] for name, entry in data.items()
            if isinstance(name, str) and isinstance(entry, dict) and isinstance(entry.get("kind"), str)}


def solve_selection(eligible: list[tuple[str, int, int]], capacity: int) -> list[tuple[str, int, int]]:
    """Binary MILP: maximize documented avoidable cost under protected capacity.

    `eligible` is [(invoice_id, amount_cents, score_cents)]. Shared by `CashEngine.plan`
    and the audit replay so both run the identical optimization.
    """
    if not eligible:
        return []
    result = milp(c=-np.array([c[2] for c in eligible], dtype=float),
                  integrality=np.ones(len(eligible)),
                  bounds=Bounds(np.zeros(len(eligible)), np.ones(len(eligible))),
                  constraints=LinearConstraint(np.array([[c[1] for c in eligible]], dtype=float), -np.inf, capacity),
                  options={"mip_rel_gap": 0.0})
    if not result.success or result.x is None:
        raise ValidationError(f"optimizer failed: {result.message}")
    return [c for c, x in zip(eligible, result.x) if x > 0.5]


def _terms(text: str) -> tuple:
    """Due date, late fee, operational loss, and discount terms as the engine parses them."""
    due = re.search(r"is due (\d{4}-\d{2}-\d{2})", text)
    discount = re.search(r"Payment by (\d{4}-\d{2}-\d{2}) receives a (\d+)% discount", text)
    return (due.group(1) if due else None,
            _document_money(text, r"Late payment incurs a \$([\d,]+) fee"),
            _document_money(text, r"estimated to (?:cause|cost) \$([\d,]+)"),
            (discount.group(1), int(discount.group(2))) if discount else (None, 0))


def _money(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValidationError(f"{name} must be nonnegative integer cents")
    return value


def _document_money(text: str, pattern: str) -> int:
    match = re.search(pattern, text)
    return int(match.group(1).replace(",", "")) * 100 if match else 0


class CashEngine:
    def __init__(self, db_path: str | Path, documents_dir: Path = DATA_DIR / "documents", check_same_thread: bool = True,
                 trust_path: Path | None = DATA_DIR / "sources.json",
                 document_reader: Callable[[str], str | None] | None = None):
        self.trust = _load_trust(trust_path)
        self.kinds = _load_kinds(trust_path)
        self.document_reader = document_reader
        self.db = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=check_same_thread)
        self.db.row_factory = sqlite3.Row
        self.documents_dir = documents_dir
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS state (
                id INTEGER PRIMARY KEY CHECK(id=1), as_of TEXT NOT NULL,
                cash_cents INTEGER NOT NULL CHECK(cash_cents>=0),
                reserve_cents INTEGER NOT NULL CHECK(reserve_cents>=0),
                upcoming_obligation_cents INTEGER NOT NULL CHECK(upcoming_obligation_cents>=0),
                max_single_payment_cents INTEGER NOT NULL CHECK(max_single_payment_cents>=0)
            );
            CREATE TABLE IF NOT EXISTS invoices (
                id TEXT PRIMARY KEY, vendor TEXT NOT NULL,
                face_cents INTEGER NOT NULL CHECK(face_cents>0),
                status TEXT NOT NULL CHECK(status IN ('outstanding','paid'))
            );
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL UNIQUE REFERENCES invoices(id),
                idempotency_key TEXT NOT NULL UNIQUE,
                amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
                balance_after_cents INTEGER NOT NULL CHECK(balance_after_cents>=0),
                sandbox INTEGER NOT NULL CHECK(sandbox=1)
            );
            CREATE TABLE IF NOT EXISTS scenario_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                obligation_before_cents INTEGER NOT NULL, obligation_after_cents INTEGER NOT NULL,
                cash_delta_cents INTEGER NOT NULL, cash_after_cents INTEGER NOT NULL
            );
        """)

    def close(self) -> None:
        self.db.close()

    def seed(self, path: Path = DATA_DIR / "seed.json") -> None:
        data = json.loads(path.read_text())
        if self.db.execute("SELECT 1 FROM state").fetchone():
            raise ValidationError("database already seeded")
        cash = _money(data["cash_cents"], "cash")
        reserve = _money(data["minimum_reserve_cents"], "reserve")
        upcoming = _money(data["upcoming_obligation_cents"], "upcoming obligation")
        maximum = _money(data["max_single_payment_cents"], "payment limit")
        if cash < reserve + upcoming:
            raise ValidationError("starting cash cannot protect reserve and obligations")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT INTO state VALUES (1,?,?,?,?,?)", (data["as_of"], cash, reserve, upcoming, maximum))
            for invoice in data["invoices"]:
                self.db.execute("INSERT INTO invoices VALUES (?,?,?,'outstanding')", (invoice["id"], invoice["vendor"], _money(invoice["face_cents"], "invoice face")))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def state(self) -> dict:
        row = self.db.execute("SELECT * FROM state WHERE id=1").fetchone()
        if row is None:
            raise ValidationError("database is not seeded")
        return dict(row)

    def outstanding(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM invoices WHERE status='outstanding' ORDER BY id")]

    def ledger(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM payments ORDER BY id")]

    def set_upcoming_obligation(self, amount_cents: int) -> None:
        amount = _money(amount_cents, "upcoming obligation")
        state = self.state()
        if state["cash_cents"] < state["reserve_cents"] + amount:
            raise ValidationError("obligation would breach protected cash")
        self.db.execute("UPDATE state SET upcoming_obligation_cents=? WHERE id=1", (amount,))

    def _document_text(self, document_id: str) -> str | None:
        """Text of a source document, or None. Uses `document_reader` when the owner supplies one."""
        if not isinstance(document_id, str) or not document_id or Path(document_id).name != document_id:
            return None
        if self.document_reader is not None:
            return self.document_reader(document_id)
        path = self.documents_dir / document_id
        return path.read_text() if path.is_file() else None

    def add_invoice(self, invoice_id: str, vendor: str, face_cents: int) -> dict:
        if not isinstance(invoice_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", invoice_id):
            raise ValidationError("invalid invoice id")
        if not isinstance(vendor, str) or not vendor.strip() or len(vendor) > 200:
            raise ValidationError("vendor must be a non-empty string")
        face = _money(face_cents, "invoice face")
        if face <= 0:
            raise ValidationError("invoice face must be positive")
        self.state()
        try:
            self.db.execute("INSERT INTO invoices VALUES (?,?,?,'outstanding')", (invoice_id, vendor.strip(), face))
        except sqlite3.IntegrityError as exc:
            raise ValidationError("duplicate invoice") from exc
        return {"id": invoice_id, "vendor": vendor.strip(), "face_cents": face, "status": "outstanding"}

    def update_policy(self, min_reserve_cents: int | None = None, max_single_payment_cents: int | None = None) -> dict:
        if min_reserve_cents is None and max_single_payment_cents is None:
            raise ValidationError("no policy change given")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            state = self.state()
            reserve = state["reserve_cents"] if min_reserve_cents is None else _money(min_reserve_cents, "reserve")
            limit = state["max_single_payment_cents"] if max_single_payment_cents is None else _money(max_single_payment_cents, "payment limit")
            if state["cash_cents"] < reserve + state["upcoming_obligation_cents"]:
                raise ValidationError("policy would breach protected cash")
            self.db.execute("UPDATE state SET reserve_cents=?, max_single_payment_cents=? WHERE id=1", (reserve, limit))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return {"min_reserve_cents": reserve, "max_single_payment_cents": limit,
                "previous": {"min_reserve_cents": state["reserve_cents"], "max_single_payment_cents": state["max_single_payment_cents"]}}

    def apply_scenario(self, name: str, obligation_cents: int, cash_delta_cents: int = 0) -> dict:
        """Atomically set the upcoming obligation, add sandbox cash, and audit the change."""
        amount = _money(obligation_cents, "upcoming obligation")
        delta = _money(cash_delta_cents, "cash delta")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            state = self.state()
            cash = state["cash_cents"] + delta
            if cash < state["reserve_cents"] + amount:
                raise ValidationError("obligation would breach protected cash")
            self.db.execute("UPDATE state SET upcoming_obligation_cents=?, cash_cents=? WHERE id=1", (amount, cash))
            self.db.execute("INSERT INTO scenario_audit(name,obligation_before_cents,obligation_after_cents,cash_delta_cents,cash_after_cents) VALUES (?,?,?,?,?)",
                            (name, state["upcoming_obligation_cents"], amount, delta, cash))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return self.state()

    def scenario_audit(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM scenario_audit ORDER BY id")]

    def document_trust(self, document_id: str) -> str:
        """'verified' only for documents in the reviewed registry; everything else is 'unverified'."""
        return "verified" if self.trust.get(document_id) == "verified" else "unverified"

    def trust_of(self, requirement: Requirement) -> str:
        """'verified', 'corroborated', or 'unverified' (the claim is then neutralized)."""
        if self.document_trust(requirement.document_id) == "verified":
            return "verified"
        other = requirement.corroborated_by
        if not isinstance(other, str) or other == requirement.document_id or Path(other).name != other \
                or self.document_trust(other) != "verified":
            return "unverified"
        try:
            text = self._document_text(other) or ""
        except OSError:
            return "unverified"
        claimed = (requirement.due_date, requirement.late_fee_cents, requirement.operational_loss_cents,
                   (requirement.discount_deadline, requirement.discount_percent) if requirement.discount_percent else (None, 0))
        if requirement.invoice_id in text and _terms(text) == claimed:
            return "corroborated"
        return "unverified"

    def validate_requirement(self, requirement: Requirement) -> str:
        """Run the per-requirement evidence checks; returns its trust level or raises ValidationError."""
        state = self.state()
        invoice = next((i for i in self.outstanding() if i["id"] == requirement.invoice_id), None)
        if invoice is None:
            raise ValidationError("requirement invoice is not outstanding")
        self._candidate(invoice, requirement, state["as_of"])
        return self.trust_of(requirement)

    def candidates(self, requirements: list[Requirement], exclude: frozenset | set | tuple = ()) -> list[tuple[str, int, int]]:
        """Per outstanding invoice (minus `exclude`): (invoice_id, payment amount, documented avoidable cost)."""
        return self._candidates(requirements, exclude)

    def _candidate(self, invoice: dict, requirement: Requirement, as_of: str) -> tuple[int, int]:
        if requirement.invoice_id != invoice["id"]:
            raise ValidationError("requirement invoice does not match")
        if Path(requirement.document_id).name != requirement.document_id:
            raise ValidationError("invalid document ID")
        document_text = self._document_text(requirement.document_id)
        if document_text is None or not requirement.evidence or requirement.evidence not in document_text:
            raise ValidationError(f"missing source evidence for {invoice['id']}")
        if invoice["id"] not in requirement.evidence:
            raise ValidationError("evidence must identify its invoice")
        date.fromisoformat(requirement.due_date)
        fee = _money(requirement.late_fee_cents, "late fee")
        loss = _money(requirement.operational_loss_cents, "operational loss")
        percent = requirement.discount_percent
        if type(percent) is not int or not 0 <= percent <= 100:
            raise ValidationError("discount percent must be 0 to 100")
        if percent and not requirement.discount_deadline:
            raise ValidationError("discount deadline is required")
        if requirement.discount_deadline:
            date.fromisoformat(requirement.discount_deadline)
        excerpt = requirement.evidence
        due_match = re.search(r"is due (\d{4}-\d{2}-\d{2})", excerpt)
        discount_match = re.search(r"Payment by (\d{4}-\d{2}-\d{2}) receives a (\d+)% discount", excerpt)
        documented_fee = _document_money(excerpt, r"Late payment incurs a \$([\d,]+) fee")
        documented_loss = _document_money(excerpt, r"estimated to (?:cause|cost) \$([\d,]+)")
        if not due_match or due_match.group(1) != requirement.due_date or fee != documented_fee or loss != documented_loss:
            raise ValidationError("requirement amounts or due date do not match evidence")
        documented_discount = (discount_match.group(1), int(discount_match.group(2))) if discount_match else (None, 0)
        if documented_discount != (requirement.discount_deadline, percent):
            raise ValidationError("discount does not match evidence")
        if self.trust_of(requirement) == "unverified":
            # Neutralized: an unreviewed source cannot raise priority or lower the amount.
            return invoice["face_cents"], 0
        discount = invoice["face_cents"] * percent // 100 if requirement.discount_deadline and as_of <= requirement.discount_deadline else 0
        amount = invoice["face_cents"] - discount
        if amount <= 0:
            raise ValidationError("payment must be positive")
        # Only near-term late fees/losses contribute. Discounts contribute while active.
        days_until_due = (date.fromisoformat(requirement.due_date) - date.fromisoformat(as_of)).days
        near_term = -1 <= days_until_due <= 14
        score = discount + (fee + loss if near_term else 0)
        return amount, score

    def _candidates(self, requirements: list[Requirement], exclude: frozenset | set | tuple = ()) -> list[tuple[str, int, int]]:
        state = self.state()
        invoices = [i for i in self.outstanding() if i["id"] not in exclude]
        by_id = {r.invoice_id: r for r in requirements}
        if len(by_id) != len(requirements) or set(by_id) != {i["id"] for i in invoices}:
            raise ValidationError("exactly one requirement is needed per outstanding invoice")
        result = []
        for invoice in invoices:
            amount, score = self._candidate(invoice, by_id[invoice["id"]], state["as_of"])
            result.append((invoice["id"], amount, score))
        return result

    def plan(self, requirements: list[Requirement], exclude: frozenset | set | tuple = ()) -> Plan:
        state = self.state()
        candidates = self._candidates(requirements, exclude)
        capacity = max(0, state["cash_cents"] - state["reserve_cents"] - state["upcoming_obligation_cents"])
        eligible = [c for c in candidates if c[1] <= state["max_single_payment_cents"] and c[2] > 0]
        chosen = solve_selection(eligible, capacity)
        plan = Plan(state["as_of"], state["cash_cents"], state["reserve_cents"],
                    state["upcoming_obligation_cents"], tuple((c[0], c[1]) for c in chosen),
                    sum(c[2] for c in chosen))
        self.validate_plan(plan, requirements, exclude)
        return plan

    def validate_plan(self, plan: Plan, requirements: list[Requirement], exclude: frozenset | set | tuple = ()) -> None:
        state = self.state()
        if (plan.as_of, plan.cash_cents, plan.reserve_cents, plan.upcoming_obligation_cents) != (
            state["as_of"], state["cash_cents"], state["reserve_cents"], state["upcoming_obligation_cents"]):
            raise ValidationError("plan uses stale financial state")
        candidates = {key: (amount, score) for key, amount, score in self._candidates(requirements, exclude)}
        by_req = {r.invoice_id: r for r in requirements}
        seen = set()
        total = score_total = 0
        for invoice_id, amount in plan.payments:
            if invoice_id in seen or invoice_id not in candidates:
                raise ValidationError("duplicate or unknown invoice in plan")
            seen.add(invoice_id)
            expected, score = candidates[invoice_id]
            if self.trust_of(by_req[invoice_id]) == "unverified":
                raise ValidationError(f"unverified source: payment for {invoice_id} is not authorized")
            if type(amount) is not int or amount != expected or amount > state["max_single_payment_cents"]:
                raise ValidationError("unauthorized payment amount")
            total += amount
            score_total += score
        if total > state["cash_cents"] - state["reserve_cents"] - state["upcoming_obligation_cents"]:
            raise ValidationError("plan breaches protected cash")
        if plan.estimated_avoided_cost_cents != score_total:
            raise ValidationError("plan score does not match evidence")

    def execute_plan(self, plan: Plan, requirements: list[Requirement], run_key: str,
                     exclude: frozenset | set | tuple = ()) -> list[dict]:
        if not run_key or not isinstance(run_key, str):
            raise ValidationError("run key is required")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            keys = [(invoice_id, f"{run_key}:{invoice_id}") for invoice_id, _ in plan.payments]
            existing = [self.db.execute("SELECT * FROM payments WHERE idempotency_key=?", (key,)).fetchone() for _, key in keys]
            if any(existing):
                if not all(existing) or any(row["invoice_id"] != invoice_id for (invoice_id, _), row in zip(keys, existing)):
                    raise ValidationError("idempotency key conflicts with a partial or different run")
                self.db.execute("COMMIT")
                return [dict(row) for row in existing]
            self.validate_plan(plan, requirements, exclude)
            rows = []
            balance = plan.cash_cents
            for invoice_id, amount in plan.payments:
                balance -= amount
                self.db.execute("UPDATE invoices SET status='paid' WHERE id=? AND status='outstanding'", (invoice_id,))
                if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                    raise ValidationError("invoice is no longer outstanding")
                self.db.execute("INSERT INTO payments(invoice_id,idempotency_key,amount_cents,balance_after_cents,sandbox) VALUES (?,?,?,?,1)",
                                (invoice_id, f"{run_key}:{invoice_id}", amount, balance))
                rows.append(dict(self.db.execute("SELECT * FROM payments WHERE idempotency_key=?", (f"{run_key}:{invoice_id}",)).fetchone()))
            self.db.execute("UPDATE state SET cash_cents=? WHERE id=1", (balance,))
            self.db.execute("COMMIT")
            return rows
        except Exception:
            self.db.execute("ROLLBACK")
            raise
