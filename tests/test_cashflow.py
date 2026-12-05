"""Advisory multi-period cashflow: feasibility, validator, trust exclusion, determinism, heuristics."""
import copy
import json
import shutil
from dataclasses import replace

import pytest

from cashpilot import ValidationError, cashflow, load_requirements
from cashpilot.engine import DATA_DIR
from cashpilot.service import CashPilotService

SCENARIOS = ("optimistic", "base", "stress")


@pytest.fixture
def svc():
    s = CashPilotService()
    yield s
    s.close()


@pytest.fixture
def reqs():
    return load_requirements()


@pytest.fixture
def ctx(svc, reqs):
    return svc._cashflow_context(reqs, True)


def schedule_of(result):
    return {row["invoice_id"]: row for row in result["schedule"]}


def swap(reqs, invoice_id, **changes):
    return [replace(r, **changes) if r.invoice_id == invoice_id else r for r in reqs]


# ---- shipped scenario ------------------------------------------------------------------

def test_robust_schedule_is_feasible_in_every_scenario_and_differs_from_single_period(svc, reqs):
    out = svc.cashflow_plan(reqs)
    rec = out["recommended"]
    assert rec["robust_feasible"] and rec["violating_scenarios"] == [] and rec["status"] == "optimal"
    assert all(rec["scenarios"][n]["feasible"] and rec["scenarios"][n]["reserve_violations"] == [] for n in SCENARIOS)
    assert all(len(rec["scenarios"][n]["daily_balance_cents"]) == 7 for n in SCENARIOS)
    assert {n: (r["day"], r["amount_cents"]) for n, r in schedule_of(rec).items()} == {
        "CLOUD-001": (1, 600_000), "LOG-001": (2, 450_000)}
    assert rec["total_paid_cents"] == 1_050_000 and rec["net_benefit_cents"] == 1_490_000
    assert rec["worst_case_balance_cents"] == 1_050_000 and rec["worst_case_headroom_cents"] == 50_000
    # visibly different from the single-period plan: SOFT-001's discount is forgone, nothing is paid on day 0
    single = out["single_period_reference"]
    assert single["selected"] == ["CLOUD-001", "LOG-001", "SOFT-001"] and single["total_cents"] == 1_335_000
    assert single["feasible_in_all_scenarios"] is False and single["violating_scenarios"] == ["stress"]
    assert [v["day"] for v in single["violations"]["stress"]] == [2, 3]
    assert any("SOFT-001" in d and "does not pay" in d for d in single["differences"])
    assert [c["invoice_id"] for c in rec["carried_forward"]] == ["EQUIP-001", "MKT-001", "SOFT-001"]
    assert out["validation"]["valid"] and out["validation"]["feasible_in_all_scenarios"]


def test_compare_reports_heuristic_violations_instead_of_hiding_them(svc, reqs):
    out = svc.cashflow_compare(reqs)
    by = {s["strategy"]: s for s in out["summary"]}
    assert list(by) == ["robust_milp", "pay_now_greedy", "earliest_due_first"]
    greedy = out["strategies"]["pay_now_greedy"]
    assert not by["pay_now_greedy"]["robust_feasible"] and by["pay_now_greedy"]["violating_scenarios"] == ["stress"]
    assert by["pay_now_greedy"]["worst_case_headroom_cents"] == -235_000
    assert greedy["scenarios"]["stress"]["reserve_violations"][0] == {"day": 2, "date": "2026-12-07",
                                                                      "balance_cents": 765_000, "shortfall_cents": 235_000}
    assert by["pay_now_greedy"]["net_benefit_cents"] == 1_505_000 and by["pay_now_greedy"]["total_paid_cents"] == 1_335_000
    assert by["earliest_due_first"]["robust_feasible"] and by["earliest_due_first"]["net_benefit_cents"] == 1_490_000
    assert by["robust_milp"]["net_benefit_cents"] >= by["earliest_due_first"]["net_benefit_cents"]
    assert out["best_feasible_strategy"] == "robust_milp"
    # the validator agrees with every strategy's own report
    assert all(v["valid"] for v in out["validation"].values())


def test_robust_objective_beats_every_heuristic_that_satisfies_the_same_constraints(svc, reqs):
    out = svc.cashflow_compare(reqs)
    robust = out["strategies"]["robust_milp"]["net_benefit_cents"]
    for name, res in out["strategies"].items():
        if res["robust_feasible"]:
            assert robust >= res["net_benefit_cents"], name


def test_modes_and_scenario_specific_schedules(svc, reqs):
    for mode in ("robust", "optimistic", "base", "stress"):
        rec = svc.cashflow_plan(reqs, mode)["recommended"]
        assert rec["mode"] == mode and rec["scenarios"][mode if mode != "robust" else "stress"]["feasible"]
    optimistic = svc.cashflow_plan(reqs, "optimistic")["recommended"]
    assert "SOFT-001" in schedule_of(optimistic)  # the discount is affordable when every receipt arrives
    assert schedule_of(optimistic)["SOFT-001"]["discount_cents"] == 15_000
    with pytest.raises(ValidationError):
        svc.cashflow_plan(reqs, "wildly_optimistic")


def test_discount_deadline_is_respected(ctx):
    soft = next(i for i in ctx.invoices if i.invoice_id == "SOFT-001")
    assert cashflow.payment_amount(soft, ctx, 0) == (285_000, 15_000)
    assert cashflow.payment_amount(soft, ctx, 1) == (285_000, 15_000)  # 2026-12-06 is the deadline day
    assert cashflow.payment_amount(soft, ctx, 2) == (300_000, 0)
    for mode in ("robust", "optimistic", "base", "stress"):
        result = cashflow.plan(ctx, mode)["recommended"]
        for row in result["schedule"]:
            assert row["discount_cents"] == (15_000 if row["invoice_id"] == "SOFT-001" and row["date"] <= "2026-12-06" else 0)
            assert row["amount_cents"] == row["face_cents"] - row["discount_cents"]


def test_day_zero_amounts_match_single_period_engine_amounts(ctx, svc, reqs):
    view = svc.plan(reqs)
    engine_amounts = {p["invoice_id"]: p["amount_cents"] for p in view["payments"]}
    for inv in ctx.invoices:
        if inv.invoice_id in engine_amounts:
            assert cashflow.payment_amount(inv, ctx, 0)[0] == engine_amounts[inv.invoice_id] == inv.engine_amount_cents


def test_output_is_deterministic_json_and_advisory(svc, reqs):
    first = json.dumps(svc.cashflow_compare(reqs), sort_keys=True)
    assert first == json.dumps(svc.cashflow_compare(reqs), sort_keys=True)
    other = CashPilotService()
    assert first == json.dumps(other.cashflow_compare(reqs), sort_keys=True)
    other.close()
    plan = svc.cashflow_plan(reqs)
    assert json.dumps(plan, sort_keys=True) == json.dumps(svc.cashflow_plan(reqs), sort_keys=True)
    assert plan["advisory"] is True and plan["authorizes_payment"] is False and plan["recommended"]["advisory"] is True
    assert "SYNTHETIC" in plan["label"] and plan["assumptions"] and plan["uncertainty"]
    compare = svc.cashflow_compare(reqs)
    assert compare["advisory"] is True and all(r["advisory"] is True and r["authorizes_payment"] is False
                                                for r in compare["strategies"].values())
    assert "advisory" in cashflow.__doc__.lower()


def test_money_is_integer_cents_everywhere(svc, reqs):
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key.endswith("_cents"):
                    items = list(value.values()) if isinstance(value, dict) else [value]
                    items = [v for item in items for v in (item if isinstance(item, list) else [item])]
                    assert all(type(v) is int or v is None for v in items), key
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(svc.cashflow_compare(reqs))
    walk(svc.cashflow_plan(reqs))


def test_cashflow_never_mutates_state_or_audits_plans(svc, reqs):
    cash = svc.engine.state()["cash_cents"]
    events = len(svc.audit_events())
    fingerprint = svc.state_fingerprint()
    svc.cashflow_plan(reqs)
    svc.cashflow_compare(reqs)
    assert svc.engine.state()["cash_cents"] == cash and svc.state_fingerprint() == fingerprint
    assert not [e for e in svc.audit_events()[events:] if e["event_type"] in ("plan_created", "payment_executed")]
    assert svc.engine.ledger() == []


def test_single_period_behaviour_is_unchanged(svc, reqs):
    svc.cashflow_compare(reqs)
    view = svc.plan(reqs)
    assert [p["invoice_id"] for p in view["payments"]] == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert (view["total_cents"], view["estimated_avoided_cost_cents"]) == (1_335_000, 1_535_000)


# ---- trust: unverified / blocked invoices are never scheduled -----------------------------

def test_unverified_invoice_is_excluded_and_never_scheduled(svc, reqs):
    out = svc.cashflow_plan(swap(reqs, "CLOUD-001", document_id="vendor_notice.md"))
    excluded = {e["invoice_id"]: e for e in out["excluded_invoices"]}
    assert "CLOUD-001" in excluded and excluded["CLOUD-001"]["reason"]
    assert "CLOUD-001" not in schedule_of(out["recommended"])
    assert out["recommended"]["excluded"] == out["excluded_invoices"]
    assert out["validation"]["valid"]
    compare = svc.cashflow_compare(swap(reqs, "CLOUD-001", document_id="vendor_notice.md"))
    assert all("CLOUD-001" not in schedule_of(r) for r in compare["strategies"].values())


def test_conflicting_trusted_documents_block_the_invoice(svc, reqs):
    svc.add_document("cloud_amendment.md", "Invoice CLOUD-001 is due 2026-12-09. Late payment incurs a $400 fee.",
                     trust="verified", kind="contract")
    out = svc.cashflow_compare(reqs)
    assert {e["invoice_id"]: e["code"] for e in out["excluded_invoices"]} == {"CLOUD-001": "conflicting_trusted_documents"}
    for name, result in out["strategies"].items():
        assert "CLOUD-001" not in schedule_of(result), name
        assert result["excluded"][0]["invoice_id"] == "CLOUD-001"


def test_invoice_without_any_document_is_excluded(svc, reqs):
    svc.add_invoice("NEW-001", "Mystery vendor", 123_400)
    out = svc.cashflow_compare(reqs)
    for result in out["strategies"].values():
        assert "NEW-001" not in schedule_of(result)
    assert {e["invoice_id"] for e in out["excluded_invoices"]} == {"NEW-001"}


def test_everything_unverified_yields_an_empty_feasible_schedule(tmp_path, reqs):
    root = tmp_path / "data"
    shutil.copytree(DATA_DIR, root)
    (root / "sources.json").write_text("{broken")  # fail closed: every document is unverified
    svc = CashPilotService(data_dir=root)
    out = svc.cashflow_plan(reqs)
    rec = out["recommended"]
    assert rec["schedule"] == [] and rec["robust_feasible"] and len(out["excluded_invoices"]) == 5
    assert {e["code"] for e in out["excluded_invoices"]} <= {"unverified_source", "unsupported_claim", "missing_evidence"}
    svc.close()


# ---- independent validator -------------------------------------------------------------

def test_validator_accepts_the_recommended_schedule(ctx):
    result = cashflow.plan(ctx)["recommended"]
    check = cashflow.validate_result(ctx, result, require_feasible=True)
    assert check["valid"] and check["errors"] == [] and check["feasible_in_all_scenarios"]
    assert check["daily_balance_cents"]["stress"] == result["scenarios"]["stress"]["daily_balance_cents"]


def test_validator_catches_reserve_breach(ctx):
    check = cashflow.validate_schedule(ctx, [{"invoice_id": i, "day": 0} for i in ("CLOUD-001", "LOG-001", "SOFT-001")],
                                       require_feasible=True)
    assert not check["valid"] and check["violating_scenarios"] == ["stress"]
    assert check["violations"]["stress"][0]["shortfall_cents"] == 235_000
    assert any("reserve violated in: stress" in e for e in check["errors"])
    # without require_feasible the breach is reported but is not a structural error
    loose = cashflow.validate_schedule(ctx, [{"invoice_id": i, "day": 0} for i in ("CLOUD-001", "LOG-001", "SOFT-001")])
    assert loose["valid"] and not loose["feasible_in_all_scenarios"]


@pytest.mark.parametrize("row, fragment", [
    ({"invoice_id": "NOPE-1", "day": 1}, "not a payable outstanding invoice"),
    ({"invoice_id": "CLOUD-001", "day": 7}, "outside the horizon"),
    ({"invoice_id": "CLOUD-001", "day": -1}, "outside the horizon"),
    ({"invoice_id": "CLOUD-001", "day": 1.5}, "outside the horizon"),
    ({"invoice_id": "CLOUD-001", "day": 1, "amount_cents": 1}, "does not match the documented terms"),
    ({"invoice_id": "SOFT-001", "day": 3, "amount_cents": 285_000}, "does not match the documented terms"),
    ({"invoice_id": "SOFT-001", "day": 0, "amount_cents": 300_000}, "does not match the documented terms"),
    ({"invoice_id": "CLOUD-001", "day": 1, "amount_cents": 600_000.0}, "does not match the documented terms"),
])
def test_validator_catches_bad_rows(ctx, row, fragment):
    check = cashflow.validate_schedule(ctx, [row])
    assert not check["valid"] and any(fragment in e for e in check["errors"])


def test_validator_catches_duplicates_and_excluded_invoices(svc, reqs):
    ctx = svc._cashflow_context(swap(reqs, "CLOUD-001", document_id="vendor_notice.md"), True)
    check = cashflow.validate_schedule(ctx, [{"invoice_id": "CLOUD-001", "day": 1}])
    assert not check["valid"] and "must never be scheduled" in check["errors"][0]
    ok = svc._cashflow_context(reqs, True)
    dup = cashflow.validate_schedule(ok, [{"invoice_id": "LOG-001", "day": 1}, {"invoice_id": "LOG-001", "day": 2}])
    assert not dup["valid"] and "scheduled more than once" in dup["errors"][0]


def test_validator_warns_about_late_payment(ctx):
    check = cashflow.validate_schedule(ctx, [{"invoice_id": "CLOUD-001", "day": 3}])
    assert check["valid"] and any("after its due date" in w for w in check["warnings"])


def test_validator_catches_tampered_reported_balances_and_authorization_flags(ctx):
    result = copy.deepcopy(cashflow.plan(ctx)["recommended"])
    result["scenarios"]["stress"]["daily_balance_cents"][3] += 1
    assert any("reported daily balances differ" in e for e in cashflow.validate_result(ctx, result)["errors"])
    result = copy.deepcopy(cashflow.plan(ctx)["recommended"])
    result["scenarios"]["stress"]["reserve_violations"] = [{"day": 9}]
    assert any("reserve violations differ" in e for e in cashflow.validate_result(ctx, result)["errors"])
    result = copy.deepcopy(cashflow.plan(ctx)["recommended"])
    result["authorizes_payment"] = True
    assert any("advisory" in e for e in cashflow.validate_result(ctx, result)["errors"])


def test_validator_is_independent_of_reported_amounts(ctx):
    # a schedule row that claims a cheaper amount than the documents allow is rejected, balances are not trusted
    result = copy.deepcopy(cashflow.plan(ctx)["recommended"])
    result["schedule"][0]["amount_cents"] -= 100
    assert not cashflow.validate_result(ctx, result)["valid"]


def test_protected_obligation_raises_the_floor(svc, reqs):
    ctx = svc._cashflow_context(reqs, True)
    tight = replace(ctx, protected_obligation_cents=200_000)
    result = cashflow.plan(tight)["recommended"]
    assert result["robust_feasible"] and result["scenarios"]["stress"]["reserve_floor_cents"] == 1_200_000
    assert result["total_paid_cents"] <= 1_050_000 and result["worst_case_headroom_cents"] >= 0
    assert cashflow.validate_result(tight, result, require_feasible=True)["valid"]


def test_infeasible_without_any_payment_is_reported_not_hidden(svc, reqs):
    ctx = svc._cashflow_context(reqs, True)
    broke = replace(ctx, opening_cash_cents=1_100_000)
    result = cashflow.plan(broke)["recommended"]
    assert result["status"] == "infeasible_without_payments" and result["schedule"] == []
    assert result["robust_feasible"] is False and result["violating_scenarios"]


# ---- assumptions file -------------------------------------------------------------------

def test_shipped_assumptions_are_labelled_synthetic_and_valid():
    data = cashflow.load_assumptions()
    assert "SYNTHETIC" in data["label"] and data["horizon_days"] == 7
    assert set(data["scenarios"]) == set(SCENARIOS) and data["assumptions"] and data["uncertainty"]
    assert all(type(r["amount_cents"]) is int for r in data["receipts"] + data["obligations"])


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("label"),
    lambda d: d.update(label="real forecast"),
    lambda d: d.update(horizon_days=0),
    lambda d: d.update(horizon_days="7"),
    lambda d: d["scenarios"].pop("stress"),
    lambda d: d["scenarios"]["base"]["receipt_adjustments"]["high"].update(haircut_pct=101),
    lambda d: d["scenarios"]["base"]["receipt_adjustments"]["high"].update(delay_days=-1),
    lambda d: d["receipts"][0].update(amount_cents=12.5),
    lambda d: d["receipts"][0].update(day=7),
    lambda d: d["receipts"][0].update(confidence="certain"),
    lambda d: d["obligations"][0].update(amount_cents=0),
])
def test_malformed_assumptions_are_rejected(tmp_path, mutate):
    data = json.loads((DATA_DIR / "cashflow_week.json").read_text())
    mutate(data)
    path = tmp_path / "cashflow_week.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValidationError):
        cashflow.load_assumptions(path)


def test_missing_or_corrupt_assumptions_file_fails_closed(tmp_path, reqs):
    with pytest.raises(ValidationError):
        cashflow.load_assumptions(tmp_path / "absent.json")
    root = tmp_path / "data"
    shutil.copytree(DATA_DIR, root)
    (root / "cashflow_week.json").write_text("{broken")
    svc = CashPilotService(data_dir=root)
    with pytest.raises(ValidationError):
        svc.cashflow_plan(reqs)
    (root / "cashflow_week.json").unlink()
    with pytest.raises(ValidationError):
        svc.cashflow_compare(reqs)
    assert svc.plan(reqs)["total_cents"] == 1_335_000  # single-period planning is unaffected
    svc.close()


def test_requirements_must_be_requirement_objects(svc):
    with pytest.raises(ValidationError):
        svc.cashflow_plan([{"invoice_id": "CLOUD-001"}])
    with pytest.raises(ValidationError):
        svc.cashflow_compare("nope")
