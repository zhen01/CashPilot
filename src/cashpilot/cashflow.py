"""Advisory seven-day cashflow optimization.

**This module only informs recommendations. It never authorizes, approves, or
executes a payment.** Every output carries ``"advisory": true`` and
``"authorizes_payment": false``. Executing anything still requires a validated
single-period plan (``CashPilotService.plan``) and an explicit approval.

Model (integer cents throughout, deterministic, no LLM-sourced numbers):

* Day 0 is the treasury ``as_of`` date; the horizon is ``horizon_days`` days.
* Opening cash, the minimum reserve and the protected upcoming obligation come
  from the live treasury state. Expected receipts, mandatory obligations and the
  three scenarios (``optimistic``, ``base``, ``stress``) are the *synthetic,
  labelled* assumptions in ``data/cashflow_week.json``.
* Invoice terms (due date, discount, late fee, operational loss) are the ones the
  engine already validated against verified or corroborated evidence. Unverified
  and blocked (needs-review) invoices are excluded and flagged, never scheduled.
* Decision variables: pay invoice *i* on day *d* or not in the horizon (binary, at
  most one date per invoice). Constraint: for every scenario *s* and day *t*,
  ``opening + receipts - obligations - payments <= ...`` i.e. the end-of-day
  balance is at least ``reserve + protected obligation``.
* Robust mode enforces the constraint in **all** scenarios at once; the other
  strategies are evaluated with the same evaluator and their violations are
  reported, not hidden.
* Economics of an invoice, relative to its terms: ``discount_captured`` when paid
  on or before the discount deadline; for an invoice due inside the horizon,
  ``penalties_avoided`` / ``losses_avoided`` (late fee, operational loss) when paid
  on or before its due date, and ``penalties_incurred`` / ``losses_incurred`` when
  paid later or not at all. ``net_benefit = discount + avoided - incurred``. An
  invoice due after the horizon carries no in-horizon penalty (it is reported as
  carried forward with its latest safe date). Overdue invoices (due before day 0)
  incur their penalty whatever the schedule does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import json
from pathlib import Path

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from .engine import DATA_DIR, ValidationError

SCENARIOS = ("optimistic", "base", "stress")
CONFIDENCE = ("high", "medium", "low")
DATA_PATH = DATA_DIR / "cashflow_week.json"
STRATEGIES = ("robust_milp", "pay_now_greedy", "earliest_due_first")
DISCLAIMER = ("Advisory only: this schedule never authorizes or executes a payment. Execution requires a validated "
              "single-period plan and an explicit approval.")


# ----------------------------------------------------------------------------- inputs

def load_assumptions(path: Path | str = DATA_PATH) -> dict:
    """Load and validate the synthetic assumptions file (raises ValidationError when malformed)."""
    try:
        data = json.loads(Path(path).read_text())
    except OSError as exc:
        raise ValidationError(f"cashflow assumptions file is missing: {exc}") from exc
    except ValueError as exc:
        raise ValidationError(f"cashflow assumptions file is not valid JSON: {exc}") from exc

    def need(cond: bool, message: str) -> None:
        if not cond:
            raise ValidationError(f"invalid cashflow assumptions: {message}")

    def is_int(value, low: int = 0) -> bool:
        return type(value) is int and value >= low

    need(isinstance(data, dict), "top level must be an object")
    horizon = data.get("horizon_days")
    need(is_int(horizon, 1) and horizon <= 31, "horizon_days must be an integer from 1 to 31")
    scenarios = data.get("scenarios")
    need(isinstance(scenarios, dict) and set(scenarios) == set(SCENARIOS), f"scenarios must be exactly {list(SCENARIOS)}")
    for name, scenario in scenarios.items():
        adjustments = scenario.get("receipt_adjustments") if isinstance(scenario, dict) else None
        need(isinstance(adjustments, dict) and set(adjustments) == set(CONFIDENCE), f"{name}: receipt_adjustments need {list(CONFIDENCE)}")
        for level, adj in adjustments.items():
            need(isinstance(adj, dict) and is_int(adj.get("haircut_pct")) and adj["haircut_pct"] <= 100
                 and is_int(adj.get("delay_days")), f"{name}.{level}: haircut_pct 0-100 and delay_days >= 0 required")
    for receipt in data.get("receipts", []):
        need(isinstance(receipt, dict) and is_int(receipt.get("amount_cents"), 1) and is_int(receipt.get("day"))
             and receipt["day"] < horizon and receipt.get("confidence") in CONFIDENCE and isinstance(receipt.get("id"), str),
             "each receipt needs id, positive integer amount_cents, day within the horizon and a known confidence")
    for obligation in data.get("obligations", []):
        need(isinstance(obligation, dict) and is_int(obligation.get("amount_cents"), 1) and is_int(obligation.get("day"))
             and obligation["day"] < horizon and isinstance(obligation.get("id"), str),
             "each obligation needs id, positive integer amount_cents and a day within the horizon")
    need(isinstance(data.get("label"), str) and "SYNTHETIC" in data["label"], "the file must carry a SYNTHETIC label")
    data.setdefault("receipts", [])
    data.setdefault("obligations", [])
    data.setdefault("assumptions", [])
    data.setdefault("uncertainty", "")
    return data


@dataclass(frozen=True)
class CashflowInvoice:
    invoice_id: str
    vendor: str
    face_cents: int
    due_date: str
    discount_percent: int
    discount_deadline: str | None
    late_fee_cents: int
    operational_loss_cents: int
    trust: str
    engine_amount_cents: int  # amount the single-period engine would pay today (cross-check)
    engine_score_cents: int


@dataclass(frozen=True)
class CashflowContext:
    as_of: str
    opening_cash_cents: int
    reserve_cents: int
    protected_obligation_cents: int
    invoices: tuple[CashflowInvoice, ...]
    excluded: tuple[dict, ...]
    assumptions: dict

    @property
    def horizon(self) -> int:
        return self.assumptions["horizon_days"]

    @property
    def floor_cents(self) -> int:
        return self.reserve_cents + self.protected_obligation_cents

    def date_of(self, day: int) -> str:
        return (date.fromisoformat(self.as_of) + timedelta(days=day)).isoformat()


def exogenous_flows(assumptions: dict, scenario: str) -> list[int]:
    """Net receipts minus obligations per day for a scenario (receipts after haircut and delay)."""
    horizon = assumptions["horizon_days"]
    flows = [0] * horizon
    adjustments = assumptions["scenarios"][scenario]["receipt_adjustments"]
    for receipt in assumptions["receipts"]:
        adj = adjustments[receipt["confidence"]]
        amount = receipt["amount_cents"] * (100 - adj["haircut_pct"]) // 100
        day = receipt["day"] + adj["delay_days"]
        if amount > 0 and day < horizon:
            flows[day] += amount
    for obligation in assumptions["obligations"]:
        flows[obligation["day"]] -= obligation["amount_cents"]
    return flows


def scenario_cash_items(assumptions: dict, scenario: str) -> dict:
    """Human-readable receipts (after adjustment) and obligations for a scenario."""
    horizon = assumptions["horizon_days"]
    adjustments = assumptions["scenarios"][scenario]["receipt_adjustments"]
    receipts = []
    for receipt in assumptions["receipts"]:
        adj = adjustments[receipt["confidence"]]
        amount = receipt["amount_cents"] * (100 - adj["haircut_pct"]) // 100
        day = receipt["day"] + adj["delay_days"]
        receipts.append({"id": receipt["id"], "label": receipt.get("label", ""), "confidence": receipt["confidence"],
                         "expected_day": receipt["day"], "expected_amount_cents": receipt["amount_cents"],
                         "effective_day": day if amount > 0 and day < horizon else None,
                         "effective_amount_cents": amount if amount > 0 and day < horizon else 0})
    return {"description": assumptions["scenarios"][scenario]["description"], "receipts": receipts,
            "obligations": [{"id": o["id"], "label": o.get("label", ""), "day": o["day"], "amount_cents": o["amount_cents"]}
                            for o in assumptions["obligations"]]}


# ----------------------------------------------------------------------------- economics (solver side)

def _day_of(ctx: CashflowContext, iso: str) -> int:
    return (date.fromisoformat(iso) - date.fromisoformat(ctx.as_of)).days


def payment_amount(inv: CashflowInvoice, ctx: CashflowContext, day: int) -> tuple[int, int]:
    """(amount_cents, discount_cents) when paying on `day`."""
    discount = 0
    if inv.discount_percent and inv.discount_deadline and day <= _day_of(ctx, inv.discount_deadline):
        discount = inv.face_cents * inv.discount_percent // 100
    return inv.face_cents - discount, discount


def _components(inv: CashflowInvoice, ctx: CashflowContext, day: int | None) -> dict:
    due_in_horizon = _day_of(ctx, inv.due_date) <= ctx.horizon - 1
    discount = payment_amount(inv, ctx, day)[1] if day is not None else 0
    on_time = day is not None and day <= _day_of(ctx, inv.due_date)
    avoided_fee = inv.late_fee_cents if due_in_horizon and on_time else 0
    avoided_loss = inv.operational_loss_cents if due_in_horizon and on_time else 0
    incurred_fee = inv.late_fee_cents if due_in_horizon and not on_time else 0
    incurred_loss = inv.operational_loss_cents if due_in_horizon and not on_time else 0
    return {"discount_captured_cents": discount, "penalties_avoided_cents": avoided_fee, "losses_avoided_cents": avoided_loss,
            "penalties_incurred_cents": incurred_fee, "losses_incurred_cents": incurred_loss,
            "net_benefit_cents": discount + avoided_fee + avoided_loss - incurred_fee - incurred_loss}


def option_gain(inv: CashflowInvoice, ctx: CashflowContext, day: int) -> int:
    """Net benefit of paying on `day` relative to not paying within the horizon."""
    return _components(inv, ctx, day)["net_benefit_cents"] - _components(inv, ctx, None)["net_benefit_cents"]


# ----------------------------------------------------------------------------- evaluation

def evaluate(ctx: CashflowContext, schedule: list[dict]) -> dict:
    """Balances, violations and economics of a schedule in every scenario. `schedule` = [{invoice_id, day}]."""
    by_id = {i.invoice_id: i for i in ctx.invoices}
    chosen = {s["invoice_id"]: s["day"] for s in schedule}
    outflow = [0] * ctx.horizon
    for invoice_id, day in chosen.items():
        outflow[day] += payment_amount(by_id[invoice_id], ctx, day)[0]
    scenarios = {}
    for name in SCENARIOS:
        flows = exogenous_flows(ctx.assumptions, name)
        balance, daily, violations = ctx.opening_cash_cents, [], []
        for t in range(ctx.horizon):
            balance += flows[t] - outflow[t]
            daily.append(balance)
            if balance < ctx.floor_cents:
                violations.append({"day": t, "date": ctx.date_of(t), "balance_cents": balance,
                                   "shortfall_cents": ctx.floor_cents - balance})
        scenarios[name] = {"daily_balance_cents": daily, "min_balance_cents": min(daily),
                           "headroom_cents": min(daily) - ctx.floor_cents, "reserve_violations": violations,
                           "feasible": not violations}
    totals = {k: 0 for k in ("discount_captured_cents", "penalties_avoided_cents", "losses_avoided_cents",
                             "penalties_incurred_cents", "losses_incurred_cents", "net_benefit_cents")}
    for inv in ctx.invoices:
        for key, value in _components(inv, ctx, chosen.get(inv.invoice_id)).items():
            totals[key] += value
    return {"scenarios": scenarios, "economics": totals, "total_paid_cents": sum(outflow)}


def _rows(ctx: CashflowContext, schedule: list[dict]) -> list[dict]:
    by_id = {i.invoice_id: i for i in ctx.invoices}
    rows = []
    for item in sorted(schedule, key=lambda s: (s["day"], s["invoice_id"])):
        inv = by_id[item["invoice_id"]]
        amount, discount = payment_amount(inv, ctx, item["day"])
        rows.append({"invoice_id": inv.invoice_id, "vendor": inv.vendor, "day": item["day"], "date": ctx.date_of(item["day"]),
                     "face_cents": inv.face_cents, "amount_cents": amount, "discount_cents": discount,
                     "due_date": inv.due_date, "trust": inv.trust, "reason": item.get("reason", "")})
    return rows


def build_result(ctx: CashflowContext, strategy: str, schedule: list[dict], *, status: str = "ok", notes: list[str] | None = None) -> dict:
    """Assemble the JSON result for a strategy from its raw schedule."""
    ev = evaluate(ctx, schedule)
    paid = {s["invoice_id"] for s in schedule}
    carried, unpaid_in_horizon = [], []
    for inv in ctx.invoices:
        if inv.invoice_id in paid:
            continue
        entry = {"invoice_id": inv.invoice_id, "vendor": inv.vendor, "due_date": inv.due_date, "face_cents": inv.face_cents}
        if _day_of(ctx, inv.due_date) <= ctx.horizon - 1:
            unpaid_in_horizon.append(entry | {"reason": "due inside the horizon but not scheduled: penalties are incurred"})
        else:
            carried.append(entry | {"latest_safe_date": inv.due_date,
                                    "reason": "due after the horizon; no in-horizon gain from paying earlier"
                                              if option_gain_max(inv, ctx) <= 0 else "carried: the in-horizon gain (e.g. an early-payment discount) "
                                              "cannot be taken without breaching the reserve in at least one scenario; "
                                              "pay by the due date"})
    worst = min(s["min_balance_cents"] for s in ev["scenarios"].values())
    scenarios = {}
    for name, data in ev["scenarios"].items():
        scenarios[name] = data | {"reserve_floor_cents": ctx.floor_cents, "benefit": dict(ev["economics"]),
                                  **scenario_cash_items(ctx.assumptions, name)}
    return {
        "strategy": strategy, "advisory": True, "authorizes_payment": False, "status": status,
        "schedule": _rows(ctx, schedule), "carried_forward": carried, "unpaid_in_horizon": unpaid_in_horizon,
        "excluded": [dict(e) for e in ctx.excluded],
        "scenarios": scenarios, "economics": ev["economics"], "net_benefit_cents": ev["economics"]["net_benefit_cents"],
        "total_paid_cents": ev["total_paid_cents"],
        "worst_case_balance_cents": worst, "worst_case_headroom_cents": worst - ctx.floor_cents,
        "robust_feasible": all(s["feasible"] for s in ev["scenarios"].values()),
        "violating_scenarios": [n for n, s in ev["scenarios"].items() if not s["feasible"]],
        "notes": list(notes or []),
    }


def option_gain_max(inv: CashflowInvoice, ctx: CashflowContext) -> int:
    return max(option_gain(inv, ctx, d) for d in range(ctx.horizon))


# ----------------------------------------------------------------------------- strategies

def _options(ctx: CashflowContext) -> list[tuple[CashflowInvoice, int, int, int]]:
    """(invoice, day, amount, gain) for every day on which paying has a positive in-horizon gain."""
    out = []
    for inv in ctx.invoices:
        for day in range(ctx.horizon):
            gain = option_gain(inv, ctx, day)
            if gain > 0:
                out.append((inv, day, payment_amount(inv, ctx, day)[0], gain))
    return out


def solve_milp(ctx: CashflowContext, scenarios: tuple[str, ...] = SCENARIOS) -> tuple[list[dict], str, list[str]]:
    """Maximize net benefit with the daily reserve constraint enforced in every listed scenario.

    Returns (schedule, status, notes). Ties are broken toward later payment dates (liquidity first) with a
    sub-cent weight so the economic objective always dominates.
    """
    options = _options(ctx)
    notes: list[str] = []
    if not options:
        return [], "ok", ["no payment has a positive in-horizon gain"]
    flows = {name: exogenous_flows(ctx.assumptions, name) for name in scenarios}
    for name in scenarios:  # the empty schedule must itself be feasible, else no payment can repair it
        balance = ctx.opening_cash_cents
        for t in range(ctx.horizon):
            balance += flows[name][t]
            if balance < ctx.floor_cents:
                return [], "infeasible_without_payments", [
                    f"the {name} scenario breaches the reserve on {ctx.date_of(t)} even with no invoice payments"]
    n = len(options)
    rows, upper = [], []
    for name in scenarios:
        cumulative = 0
        for t in range(ctx.horizon):
            cumulative += flows[name][t]
            rows.append([amount if day <= t else 0 for _, day, amount, _ in options])
            upper.append(ctx.opening_cash_cents + cumulative - ctx.floor_cents)
    for inv in ctx.invoices:
        rows.append([1 if o[0].invoice_id == inv.invoice_id else 0 for o in options])
        upper.append(1)
    objective = -np.array([gain * 100 + day for _, day, _, gain in options], dtype=float)
    result = milp(c=objective, integrality=np.ones(n), bounds=Bounds(np.zeros(n), np.ones(n)),
                  constraints=LinearConstraint(np.array(rows, dtype=float), -np.inf, np.array(upper, dtype=float)),
                  options={"mip_rel_gap": 0.0})
    if not result.success or result.x is None:
        raise ValidationError(f"cashflow optimizer failed: {result.message}")
    schedule = [{"invoice_id": inv.invoice_id, "day": day,
                 "reason": "robust MILP: scheduled as late as the discount deadline and due date allow, "
                           "within the reserve in every scenario"}
                for (inv, day, _, _), x in zip(options, result.x) if x > 0.5]
    return schedule, "optimal", notes


def pay_now_greedy(ctx: CashflowContext) -> tuple[list[dict], str, list[str]]:
    """Day-0 greedy: pay the highest-gain invoices today while today's base-scenario spendable cash allows.

    Looks only at today's cash, so later obligations and receipts are not considered (violations may appear).
    """
    base = exogenous_flows(ctx.assumptions, "base")
    spendable = ctx.opening_cash_cents + base[0] - ctx.floor_cents
    schedule = []
    ranked = sorted(((option_gain(i, ctx, 0), i) for i in ctx.invoices), key=lambda g: (-g[0], g[1].invoice_id))
    for gain, inv in ranked:
        amount = payment_amount(inv, ctx, 0)[0]
        if gain > 0 and amount <= spendable:
            spendable -= amount
            schedule.append({"invoice_id": inv.invoice_id, "day": 0, "reason": "greedy: highest gain first, paid today"})
    return schedule, "ok", ["checks today's base-scenario cash only; later days and other scenarios are not considered"]


def earliest_due_first(ctx: CashflowContext) -> tuple[list[dict], str, list[str]]:
    """Pay each invoice due inside the horizon on its due date, in due-date order, if the base balance allows.

    Ignores discount deadlines that precede the due date and ignores the stress and optimistic scenarios.
    """
    base = exogenous_flows(ctx.assumptions, "base")
    schedule: list[dict] = []
    outflow = [0] * ctx.horizon
    for inv in sorted(ctx.invoices, key=lambda i: (i.due_date, i.invoice_id)):
        due_day = _day_of(ctx, inv.due_date)
        if due_day > ctx.horizon - 1:
            continue
        day = max(0, due_day)
        amount = payment_amount(inv, ctx, day)[0]
        balance = ctx.opening_cash_cents + sum(base[: day + 1]) - sum(outflow[: day + 1]) - amount
        if balance >= ctx.floor_cents:
            outflow[day] += amount
            schedule.append({"invoice_id": inv.invoice_id, "day": day, "reason": "earliest due first: paid on its due date"})
    return schedule, "ok", ["checks the base scenario on the payment day only; discounts earlier than the due date are ignored"]


def run_strategy(ctx: CashflowContext, strategy: str, mode: str = "robust") -> dict:
    if strategy == "robust_milp":
        scenarios = SCENARIOS if mode == "robust" else (mode,)
        schedule, status, notes = solve_milp(ctx, scenarios)
        notes = [f"constraint enforced in: {', '.join(scenarios)}"] + notes
    elif strategy == "pay_now_greedy":
        schedule, status, notes = pay_now_greedy(ctx)
    elif strategy == "earliest_due_first":
        schedule, status, notes = earliest_due_first(ctx)
    else:
        raise ValidationError(f"unknown strategy: {strategy!r}")
    result = build_result(ctx, strategy, schedule, status=status, notes=notes)
    result["mode"] = mode if strategy == "robust_milp" else None
    return result


# ----------------------------------------------------------------------------- independent validator

def validate_schedule(ctx: CashflowContext, schedule: list[dict], *, require_feasible: bool = False) -> dict:
    """Recompute everything from the raw terms and assumptions and report structural or liquidity problems.

    Deliberately re-derives dates, amounts and balances with its own arithmetic instead of calling the solver's
    helpers. `schedule` rows need `invoice_id`, `day` and (optionally) `amount_cents`.
    """
    errors: list[str] = []
    warnings: list[str] = []
    terms = {i.invoice_id: i for i in ctx.invoices}
    excluded = {e["invoice_id"]: e for e in ctx.excluded}
    as_of = date.fromisoformat(ctx.as_of)
    seen: set[str] = set()
    out_by_day = [0] * ctx.assumptions["horizon_days"]
    for row in schedule:
        invoice_id, day = row.get("invoice_id"), row.get("day")
        if invoice_id in excluded:
            errors.append(f"{invoice_id}: excluded ({excluded[invoice_id].get('code')}); it must never be scheduled")
            continue
        if invoice_id not in terms:
            errors.append(f"{invoice_id}: not a payable outstanding invoice")
            continue
        if invoice_id in seen:
            errors.append(f"{invoice_id}: scheduled more than once")
            continue
        seen.add(invoice_id)
        if type(day) is not int or not 0 <= day < ctx.assumptions["horizon_days"]:
            errors.append(f"{invoice_id}: day {day!r} is outside the horizon")
            continue
        inv, pay_date = terms[invoice_id], as_of + timedelta(days=day)
        expected = inv.face_cents
        if inv.discount_percent and inv.discount_deadline and pay_date <= date.fromisoformat(inv.discount_deadline):
            expected -= inv.face_cents * inv.discount_percent // 100
        amount = row.get("amount_cents", expected)
        if type(amount) is not int or amount != expected:
            errors.append(f"{invoice_id}: amount {amount!r} does not match the documented terms for {pay_date} ({expected})")
        else:
            out_by_day[day] += amount
        if pay_date > date.fromisoformat(inv.due_date):
            warnings.append(f"{invoice_id}: paid after its due date {inv.due_date}")
    balances: dict[str, list[int]] = {}
    violations: dict[str, list[dict]] = {}
    for name in SCENARIOS:
        cash, series, bad = ctx.opening_cash_cents, [], []
        adj = ctx.assumptions["scenarios"][name]["receipt_adjustments"]
        for t in range(ctx.assumptions["horizon_days"]):
            for receipt in ctx.assumptions["receipts"]:
                a = adj[receipt["confidence"]]
                if receipt["day"] + a["delay_days"] == t:
                    cash += receipt["amount_cents"] * (100 - a["haircut_pct"]) // 100
            for obligation in ctx.assumptions["obligations"]:
                if obligation["day"] == t:
                    cash -= obligation["amount_cents"]
            cash -= out_by_day[t]
            series.append(cash)
            if cash < ctx.reserve_cents + ctx.protected_obligation_cents:
                bad.append({"day": t, "balance_cents": cash,
                            "shortfall_cents": ctx.reserve_cents + ctx.protected_obligation_cents - cash})
        balances[name], violations[name] = series, bad
    infeasible = [n for n, v in violations.items() if v]
    if require_feasible and infeasible:
        errors.append(f"reserve violated in: {', '.join(infeasible)}")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "feasible_in_all_scenarios": not infeasible,
            "violating_scenarios": infeasible, "daily_balance_cents": balances, "violations": violations}


def validate_result(ctx: CashflowContext, result: dict, *, require_feasible: bool = False) -> dict:
    """Validate a strategy result and check that the balances and violations it reports are the recomputed ones."""
    check = validate_schedule(ctx, result.get("schedule", []), require_feasible=require_feasible)
    errors = list(check["errors"])
    for name in SCENARIOS:
        reported = result.get("scenarios", {}).get(name, {})
        if reported.get("daily_balance_cents") != check["daily_balance_cents"][name]:
            errors.append(f"{name}: reported daily balances differ from the recomputed balances")
        if [v["day"] for v in reported.get("reserve_violations", [])] != [v["day"] for v in check["violations"][name]]:
            errors.append(f"{name}: reported reserve violations differ from the recomputed violations")
    if result.get("advisory") is not True or result.get("authorizes_payment") is not False:
        errors.append("result must be marked advisory and non-authorizing")
    return check | {"valid": not errors, "errors": errors}


# ----------------------------------------------------------------------------- facade used by the service

def plan(ctx: CashflowContext, mode: str = "robust") -> dict:
    if mode != "robust" and mode not in SCENARIOS:
        raise ValidationError("mode must be 'robust', 'optimistic', 'base' or 'stress'")
    result = run_strategy(ctx, "robust_milp", mode)
    return header(ctx) | {"mode": mode, "recommended": result, "validation": validate_result(ctx, result)}


def compare(ctx: CashflowContext) -> dict:
    results = {name: run_strategy(ctx, name) for name in STRATEGIES}
    summary = [{"strategy": name, "net_benefit_cents": r["net_benefit_cents"], "total_paid_cents": r["total_paid_cents"],
                "robust_feasible": r["robust_feasible"], "violating_scenarios": r["violating_scenarios"],
                "worst_case_balance_cents": r["worst_case_balance_cents"],
                "worst_case_headroom_cents": r["worst_case_headroom_cents"]} for name, r in results.items()]
    feasible = [s for s in summary if s["robust_feasible"]]
    best = max(feasible, key=lambda s: (s["net_benefit_cents"], s["strategy"] == "robust_milp"))["strategy"] if feasible else None
    return header(ctx) | {"strategies": results, "summary": summary, "best_feasible_strategy": best,
                          "validation": {name: validate_result(ctx, r) for name, r in results.items()}}


def header(ctx: CashflowContext) -> dict:
    return {
        "advisory": True, "authorizes_payment": False, "disclaimer": DISCLAIMER,
        "as_of": ctx.as_of, "horizon_days": ctx.horizon, "dates": [ctx.date_of(d) for d in range(ctx.horizon)],
        "opening_cash_cents": ctx.opening_cash_cents, "reserve_cents": ctx.reserve_cents,
        "protected_obligation_cents": ctx.protected_obligation_cents, "reserve_floor_cents": ctx.floor_cents,
        "label": ctx.assumptions["label"],
        "assumptions": list(ctx.assumptions["assumptions"]), "uncertainty": ctx.assumptions["uncertainty"],
        "scenario_descriptions": {n: ctx.assumptions["scenarios"][n]["description"] for n in SCENARIOS},
        "excluded_invoices": [dict(e) for e in ctx.excluded],
    }
