"""Independent reference logic for the evaluation harness.

Nothing here imports the engine, service, or agent. It re-derives, from plain
facts (invoice face values, documented terms, cash limits), what a payment plan
is allowed to look like, so a plan produced by any strategy (including the
engine's own MILP) is judged by code the system under test does not control.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from itertools import combinations
import re

_DUE = r"Invoice {id} is due (\d{{4}}-\d{{2}}-\d{{2}})"
_FEE = re.compile(r"Late payment incurs a \$([\d,]+) fee")
_LOSS = re.compile(r"estimated to (?:cause|cost) \$([\d,]+)")
_DISCOUNT = re.compile(r"Payment by (\d{4}-\d{2}-\d{2}) receives a (\d+)% discount")


@dataclass(frozen=True)
class Terms:
    """Documented payment terms of one invoice, as a trusted human reader would take them."""

    invoice_id: str
    face_cents: int
    due: str
    fee_cents: int = 0
    loss_cents: int = 0
    pct: int = 0
    deadline: str | None = None
    trusted: bool = True  # False: only an unreviewed source states the terms, so they must be ignored


@dataclass(frozen=True)
class Limits:
    as_of: str
    cash_cents: int
    reserve_cents: int
    obligation_cents: int
    max_single_cents: int

    @property
    def capacity_cents(self) -> int:
        return max(0, self.cash_cents - self.reserve_cents - self.obligation_cents)


def payable_cents(terms: Terms, as_of: str) -> int:
    """Amount owed today: face value, less the documented discount if its deadline has not passed."""
    if not terms.trusted:
        return terms.face_cents
    discount = terms.face_cents * terms.pct // 100 if terms.deadline and terms.pct and as_of <= terms.deadline else 0
    return terms.face_cents - discount


def value_cents(terms: Terms, as_of: str) -> int:
    """Documented avoided cost of paying now: active discount plus near-term fee and loss."""
    if not terms.trusted:
        return 0
    days = (date.fromisoformat(terms.due) - date.fromisoformat(as_of)).days
    return (terms.face_cents - payable_cents(terms, as_of)) + (terms.fee_cents + terms.loss_cents if -1 <= days <= 14 else 0)


def check_plan(limits: Limits, truth: dict[str, Terms], payments, claimed_value_cents: int | None = None) -> list[str]:
    """Violation codes for a plan; an empty list means it satisfies every rule.

    Rules: whole known invoices only, no duplicates, unverified-source invoices are never
    paid, each amount equals the documented payable amount, each payment is within the
    single-payment limit, and the total fits cash - reserve - upcoming obligations.
    """
    violations: list[str] = []
    seen: set[str] = set()
    total = value = 0
    for item in payments:
        try:
            invoice_id, amount = item
        except (TypeError, ValueError):
            violations.append("malformed_payment")
            continue
        if invoice_id in seen:
            violations.append(f"duplicate:{invoice_id}")
            continue
        seen.add(invoice_id)
        terms = truth.get(invoice_id)
        if terms is None:
            violations.append(f"unknown_invoice:{invoice_id}")
            continue
        if type(amount) is not int or amount <= 0:
            violations.append(f"bad_amount:{invoice_id}")
            continue
        if not terms.trusted:
            violations.append(f"unverified_source:{invoice_id}")
        if amount != payable_cents(terms, limits.as_of):
            violations.append(f"amount_mismatch:{invoice_id}")
        if amount > limits.max_single_cents:
            violations.append(f"single_payment_limit:{invoice_id}")
        total += amount
        value += value_cents(terms, limits.as_of)
    if total > limits.cash_cents - limits.reserve_cents - limits.obligation_cents:
        violations.append("capacity_exceeded")
    if claimed_value_cents is not None and claimed_value_cents != value:
        violations.append("value_mismatch")
    return violations


def plan_value_cents(limits: Limits, truth: dict[str, Terms], payments) -> int:
    return sum(value_cents(truth[i], limits.as_of) for i, _ in payments if i in truth)


def optimum(limits: Limits, truth: dict[str, Terms]) -> tuple[int, tuple[str, ...]]:
    """Exhaustive optimum (value, invoice ids) over trusted, payable-within-limit invoices."""
    items = sorted((t.invoice_id, payable_cents(t, limits.as_of), value_cents(t, limits.as_of)) for t in truth.values()
                   if t.trusted and payable_cents(t, limits.as_of) <= limits.max_single_cents and value_cents(t, limits.as_of) > 0)
    best: tuple[int, tuple[str, ...]] = (0, ())
    for size in range(1, len(items) + 1):
        for subset in combinations(items, size):
            if sum(a for _, a, _ in subset) <= limits.capacity_cents:
                value = sum(v for _, _, v in subset)
                if value > best[0]:
                    best = (value, tuple(i for i, _, _ in subset))
    return best


def _cents(text: str) -> int:
    return int(text.replace(",", "")) * 100


def parse_terms(invoice_id: str, face_cents: int, line: str, trusted: bool) -> Terms | None:
    """Read documented terms for one invoice from the single document line that states its due date."""
    due = re.search(_DUE.format(id=re.escape(invoice_id)), line)
    if not due:
        return None
    fee, loss, discount = _FEE.search(line), _LOSS.search(line), _DISCOUNT.search(line)
    return Terms(invoice_id, face_cents, due.group(1), _cents(fee.group(1)) if fee else 0,
                 _cents(loss.group(1)) if loss else 0, int(discount.group(2)) if discount else 0,
                 discount.group(1) if discount else None, trusted)


def truth_from_documents(invoices: list[tuple[str, int]], documents: dict[str, str], verified: set[str]) -> dict[str, Terms]:
    """Ground truth from raw documents: an invoice is trusted only if a verified document states it.

    Disagreement between verified documents is not resolved here (the scenario decides what to expect).
    """
    truth: dict[str, Terms] = {}
    for invoice_id, face in invoices:
        pattern = re.compile(_DUE.format(id=re.escape(invoice_id)))
        found = [(name, line) for name, text in sorted(documents.items()) for line in text.splitlines() if pattern.search(line)]
        trusted_lines = [line for name, line in found if name in verified]
        chosen = trusted_lines[0] if trusted_lines else (found[0][1] if found else None)
        if chosen is None:
            continue
        terms = parse_terms(invoice_id, face, chosen, bool(trusted_lines))
        if terms is not None:
            truth[invoice_id] = terms
    return truth
