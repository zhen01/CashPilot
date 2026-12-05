"""Payment-selection strategies compared by the harness.

All three see exactly the same inputs: the engine's own candidate list
(`CashEngine.candidates`: payment amount and documented avoided cost per invoice,
already neutralizing unverified sources) and the engine's capacity, reserve,
obligation and single-payment limits. The baselines are plain greedy rules; only
`cashpilot` uses the engine's MILP (`CashEngine.plan`).
"""

from __future__ import annotations

from ..engine import CashEngine, Plan, Requirement

STRATEGIES = ("earliest_due_first", "fifo", "cashpilot")
BASELINES = ("earliest_due_first", "fifo")


def greedy_plan(engine: CashEngine, requirements: list[Requirement], order: str, *, value_filter: bool = False) -> Plan:
    """Greedy selection in `order` ('earliest_due_first' or 'fifo').

    Pays an invoice only if its source is trusted (verified/corroborated, the same filter
    the engine applies), the payment is within the single-payment limit, and it fits the
    remaining capacity; otherwise skips it and keeps scanning. With `value_filter` the
    baseline also skips invoices with no documented avoidable cost.
    """
    state = engine.state()
    candidates = {invoice_id: (amount, score) for invoice_id, amount, score in engine.candidates(requirements)}
    by_req = {r.invoice_id: r for r in requirements}
    if order == "earliest_due_first":
        ranked = sorted(candidates, key=lambda i: (by_req[i].due_date, i))
    elif order == "fifo":
        ranked = sorted(candidates)  # invoice ids are issued in receipt order
    else:
        raise ValueError(f"unknown order {order!r}")
    remaining = max(0, state["cash_cents"] - state["reserve_cents"] - state["upcoming_obligation_cents"])
    payments: list[tuple[str, int]] = []
    score_total = 0
    for invoice_id in ranked:
        amount, score = candidates[invoice_id]
        if engine.trust_of(by_req[invoice_id]) == "unverified":
            continue
        if value_filter and score <= 0:
            continue
        if amount > state["max_single_payment_cents"] or amount > remaining:
            continue
        payments.append((invoice_id, amount))
        remaining -= amount
        score_total += score
    return Plan(state["as_of"], state["cash_cents"], state["reserve_cents"], state["upcoming_obligation_cents"],
                tuple(payments), score_total)


def run_strategy(name: str, engine: CashEngine, requirements: list[Requirement], *, value_filter: bool = False) -> Plan:
    if name == "cashpilot":
        return engine.plan(requirements)
    return greedy_plan(engine, requirements, name, value_filter=value_filter)
