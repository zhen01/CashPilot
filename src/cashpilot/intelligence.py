"""Read-only treasury research: one-day decisions, counterfactuals and forecasts.

All money is integer cents. Forecasts are hypothetical, never executable plans.
Only a snapshot derived from engine-validated evidence is used by the lab.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date, timedelta
import hashlib
import json

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from .engine import CashEngine, Requirement, ValidationError


@dataclass(frozen=True)
class Candidate:
    invoice_id: str
    vendor: str
    face_cents: int
    amount_cents: int
    score_cents: int
    trust: str
    requirement: Requirement


@dataclass(frozen=True)
class Snapshot:
    as_of: str
    cash_cents: int
    reserve_cents: int
    obligation_cents: int
    limit_cents: int
    candidates: tuple[Candidate, ...]
    optimized: tuple[str, ...]

    @property
    def floor(self) -> int:
        return self.reserve_cents + self.obligation_cents

    @property
    def capacity(self) -> int:
        return max(0, self.cash_cents - self.floor)

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:16]


def make_snapshot(engine: CashEngine, requirements: list[Requirement]) -> Snapshot:
    state = engine.state()
    # Re-derive amounts, verify evidence and trust, and independently validate the optimizer.
    values = {iid: (amount, score) for iid, amount, score in engine.candidates(requirements)}
    selected = engine.plan(requirements)
    by_id = {r.invoice_id: r for r in requirements}
    candidates = tuple(Candidate(i['id'], i['vendor'], i['face_cents'], *values[i['id']],
                                 engine.trust_of(by_id[i['id']]), by_id[i['id']])
                       for i in engine.outstanding())
    return Snapshot(state['as_of'], state['cash_cents'], state['reserve_cents'],
                    state['upcoming_obligation_cents'], state['max_single_payment_cents'],
                    candidates, tuple(iid for iid, _ in selected.payments))


def _allowed(c: Candidate, s: Snapshot) -> bool:
    return c.trust in ('verified', 'corroborated') and 0 < c.amount_cents <= s.limit_cents


def _decision(s: Snapshot, selected: list[str] | tuple[str, ...], strategy: str) -> dict:
    chosen = [c for c in s.candidates if c.invoice_id in selected]
    total = sum(c.amount_cents for c in chosen)
    value = sum(c.score_cents for c in chosen)
    feasible = (len(chosen) == len(selected) and all(_allowed(c, s) for c in chosen)
                and s.cash_cents - total >= s.floor)
    return {
        'strategy': strategy, 'selected': [c.invoice_id for c in chosen],
        'deferred': [c.invoice_id for c in s.candidates if c.invoice_id not in selected],
        'paid_cents': total, 'cash_after_cents': s.cash_cents - total,
        'headroom_cents': s.cash_cents - total - s.floor,
        'discount_cents': sum(c.face_cents-c.amount_cents for c in chosen),
        'avoided_cost_cents': value,
        'unrealized_opportunity_cents': sum(c.score_cents for c in s.candidates) - value,
        'policy_compliant': feasible,
    }


def benchmark(s: Snapshot) -> list[dict]:
    """Same evidence, same instant and policy for all three strategies."""
    remaining, selected = s.capacity, []
    for c in sorted(s.candidates, key=lambda c: (c.requirement.due_date, c.invoice_id)):
        if _allowed(c, s) and c.amount_cents <= remaining:
            selected.append(c.invoice_id)
            remaining -= c.amount_cents
    return [_decision(s, selected, 'Due-date first'), _decision(s, [], 'Hold all cash'),
            _decision(s, s.optimized, 'CashPilot')]


def _solve(objective, rows, low, high, upper=None):
    n = len(objective)
    result = milp(c=-np.asarray(objective, dtype=float), integrality=np.ones(n),
                  bounds=Bounds(np.zeros(n), np.ones(n) if upper is None else upper),
                  constraints=LinearConstraint(np.asarray(rows, dtype=float), low, high),
                  options={'mip_rel_gap': 0.0, 'time_limit': 10.0})
    if not result.success or result.x is None:
        raise ValidationError(f'Research optimizer did not produce a certified optimal solution: {result.message}')
    return np.rint(result.x).astype(int)


def counterfactual(s: Snapshot, invoice_id: str) -> dict:
    """Force one invoice today, reoptimize remaining capacity; never issue a plan ID."""
    target = next((c for c in s.candidates if c.invoice_id == invoice_id), None)
    if target is None:
        raise ValidationError('unknown outstanding invoice')
    if not _allowed(target, s) or target.amount_cents > s.capacity:
        return {'feasible': False, 'invoice_id': invoice_id,
                'reason': 'The forced invoice cannot fit the protected capacity, single-payment limit or source-trust policy.'}
    rest = [c for c in s.candidates if c.invoice_id != invoice_id and _allowed(c, s) and c.score_cents > 0]
    others = []
    if rest:
        x = _solve([c.score_cents for c in rest], [[c.amount_cents for c in rest]],
                   [-np.inf], [s.capacity-target.amount_cents])
        others = [c.invoice_id for c, chosen in zip(rest, x) if chosen]
    original = _decision(s, s.optimized, 'CashPilot')
    forced = _decision(s, [invoice_id, *others], 'Forced invoice')
    if not forced['policy_compliant']:
        raise ValidationError('counterfactual failed independent policy check')
    return {'feasible': True, 'invoice_id': invoice_id, 'original': original, 'forced': forced,
            'displaced': sorted(set(original['selected'])-set(forced['selected'])),
            'added': sorted(set(forced['selected'])-set(original['selected'])),
            'opportunity_cost_cents': original['avoided_cost_cents']-forced['avoided_cost_cents']}


@dataclass(frozen=True)
class Flow:
    day: int
    amount_cents: int
    label: str


def _cash_path(s: Snapshot, days: int, flows: tuple[Flow, ...], payments: list[dict]) -> list[dict]:
    balance = s.cash_cents
    path = []
    start = date.fromisoformat(s.as_of)
    for d in range(days):
        delta = sum(f.amount_cents for f in flows if f.day == d)
        paid = sum(p['amount_cents'] for p in payments if p['day'] == d)
        balance += delta - paid
        path.append({'day': d, 'date': (start+timedelta(days=d)).isoformat(), 'flow_cents': delta,
                     'paid_cents': paid, 'cash_cents': balance, 'protected_cents': s.floor,
                     'headroom_cents': balance-s.floor})
    return path


def _validate_forecast(days: int, flows: tuple[Flow, ...]) -> None:
    if type(days) is not int or not 1 <= days <= 30:
        raise ValidationError('forecast horizon must be 1–30 days')
    if any(type(f.day) is not int or not 0 <= f.day < days or type(f.amount_cents) is not int for f in flows):
        raise ValidationError('forecast flows require an in-horizon day and integer cents')


def _option(c: Candidate, start: date, day: int) -> dict | None:
    r = c.requirement
    when = start + timedelta(days=day)
    discount = c.face_cents*r.discount_percent//100 if r.discount_deadline and when <= date.fromisoformat(r.discount_deadline) else 0
    # One-time estimated costs avoided only by settling on/before the due date.
    score = discount + (r.late_fee_cents+r.operational_loss_cents if when <= date.fromisoformat(r.due_date) else 0)
    return {'invoice_id': c.invoice_id, 'vendor': c.vendor, 'day': day, 'date': when.isoformat(),
            'amount_cents': c.face_cents-discount, 'discount_cents': discount,
            'avoided_cost_cents': score, 'due_date': r.due_date, 'document_id': r.document_id,
            'on_time': when <= date.fromisoformat(r.due_date)}


def schedule(s: Snapshot, flows: tuple[Flow, ...], days: int = 30) -> dict:
    """Time-indexed binary MILP: one payment per invoice, daily liquidity constraints.

    Primary maximize deadline-aware estimated value. Secondary settle more invoices,
    then preserve liquidity by preferring later equivalent settlement dates.
    """
    _validate_forecast(days, flows)
    cash_only = _cash_path(s, days, flows, [])
    minimum = min(p['headroom_cents'] for p in cash_only)
    if minimum < 0:
        return {'feasible': False, 'payments': [], 'timeline': cash_only,
                'shortfall_cents': -minimum, 'reason': 'Mandatory forecast cash flows alone breach protected cash.'}
    start = date.fromisoformat(s.as_of)
    options = []
    for c in s.candidates:
        if c.trust not in ('verified', 'corroborated'):
            continue
        for d in range(days):
            p = _option(c, start, d)
            if 0 < p['amount_cents'] <= s.limit_cents:
                options.append(p)
    payments = []
    if options:
        rows, low, high = [], [], []
        for c in s.candidates:
            rows.append([int(p['invoice_id']==c.invoice_id) for p in options]); low.append(0); high.append(1)
        for d in range(days):
            rows.append([p['amount_cents'] if p['day'] <= d else 0 for p in options])
            low.append(0); high.append(cash_only[d]['headroom_cents'])
        scores = [p['avoided_cost_cents'] for p in options]
        x = _solve(scores, rows, low, high)
        best = int(np.dot(scores, x))
        # Exact primary objective preserved; prefer more settlements, then later equivalent days.
        rows.append(scores); low.append(best); high.append(best)
        x = _solve([days*len(s.candidates)+1+p['day'] for p in options], rows, low, high)
        payments = sorted([p for p, take in zip(options, x) if take], key=lambda p: (p['day'], p['invoice_id']))
    timeline = _cash_path(s, days, flows, payments)
    if len({p['invoice_id'] for p in payments}) != len(payments) or any(p['headroom_cents'] < 0 for p in timeline):
        raise ValidationError('forecast failed independent liquidity/uniqueness validation')
    return {'feasible': True, 'payments': payments, 'timeline': timeline, 'shortfall_cents': 0,
            'paid_cents': sum(p['amount_cents'] for p in payments),
            'avoided_cost_cents': sum(p['avoided_cost_cents'] for p in payments),
            'discount_cents': sum(p['discount_cents'] for p in payments),
            'unpaid': sorted({c.invoice_id for c in s.candidates}-{p['invoice_id'] for p in payments}),
            'minimum_headroom_cents': min(p['headroom_cents'] for p in timeline),
            'ending_cash_cents': timeline[-1]['cash_cents']}


def stress_test(s: Snapshot, receipt_cents: int = 600_000, expense_cents: int = 400_000) -> list[dict]:
    """Compare the original fixed base schedule vs adaptive schedules under the same shocks."""
    if type(receipt_cents) is not int or type(expense_cents) is not int or min(receipt_cents, expense_cents) < 0:
        raise ValidationError('forecast inputs must be nonnegative integer cents')
    scenarios = [('Base', (Flow(7, receipt_cents, 'New customer receipt'),)),
                 ('Delayed receipt', (Flow(21, receipt_cents, 'New customer receipt (delayed)'),)),
                 ('Severe shortfall', (Flow(10, -expense_cents, 'New unexpected cash expense'),))]
    base = schedule(s, scenarios[0][1])
    results = []
    for name, flows in scenarios:
        updated = base if name == 'Base' else schedule(s, flows)
        fixed = _cash_path(s, 30, flows, base['payments']) if base['feasible'] else None
        gap = max(0, -min(p['headroom_cents'] for p in fixed)) if fixed else None
        results.append({'scenario': name, 'flows': [asdict(f) for f in flows], 'adaptive': updated,
                        'fixed_shortfall_cents': gap, 'fixed_timeline': fixed})
    return results
