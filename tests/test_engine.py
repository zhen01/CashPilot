from dataclasses import replace

import pytest

from cashpilot import CashEngine, ValidationError, load_requirements


@pytest.fixture
def engine(tmp_path):
    instance = CashEngine(tmp_path / "cashpilot.db")
    instance.seed()
    yield instance
    instance.close()


def test_seed_and_optimal_plan(engine):
    state = engine.state()
    assert (state["cash_cents"], state["reserve_cents"]) == (2_500_000, 1_000_000)
    assert len(engine.outstanding()) == 5
    plan = engine.plan(load_requirements())
    assert dict(plan.payments) == {"CLOUD-001": 600_000, "LOG-001": 450_000, "SOFT-001": 285_000}
    assert plan.total_cents == 1_335_000
    assert plan.estimated_avoided_cost_cents == 1_535_000
    engine.validate_plan(plan, load_requirements())


def test_validation_rejects_unsupported_amount_and_reserve_breach(engine):
    requirements = load_requirements()
    plan = engine.plan(requirements)
    forged = replace(plan, payments=(("CLOUD-001", 1),))
    with pytest.raises(ValidationError, match="unauthorized payment amount"):
        engine.validate_plan(forged, requirements)
    over_budget = replace(plan, payments=plan.payments + (("EQUIP-001", 400_000),), estimated_avoided_cost_cents=1_550_000)
    with pytest.raises(ValidationError, match="protected cash"):
        engine.validate_plan(over_budget, requirements)
    assert engine.ledger() == []


def test_requirement_must_match_documented_terms(engine):
    requirements = load_requirements()
    requirements[0] = replace(requirements[0], operational_loss_cents=2_000_000)
    with pytest.raises(ValidationError, match="do not match evidence"):
        engine.plan(requirements)
    requirements = load_requirements()
    requirements[2] = replace(requirements[2], discount_percent=10)
    with pytest.raises(ValidationError, match="discount does not match evidence"):
        engine.plan(requirements)


def test_execution_is_atomic_idempotent_and_sandboxed(engine):
    requirements = load_requirements()
    plan = engine.plan(requirements)
    first = engine.execute_plan(plan, requirements, "demo-1")
    assert len(first) == 3
    assert all(row["sandbox"] == 1 for row in first)
    assert engine.state()["cash_cents"] == 1_165_000
    assert len(engine.outstanding()) == 2
    assert engine.execute_plan(plan, requirements, "demo-1") == first
    assert len(engine.ledger()) == 3
    with pytest.raises(ValidationError, match="stale"):
        engine.execute_plan(plan, requirements, "demo-2")
    assert engine.state()["cash_cents"] == 1_165_000


def test_new_obligation_triggers_smaller_plan_and_stale_plan_rejection(engine):
    requirements = load_requirements()
    old_plan = engine.plan(requirements)
    engine.set_upcoming_obligation(400_000)
    with pytest.raises(ValidationError, match="stale"):
        engine.validate_plan(old_plan, requirements)
    new_plan = engine.plan(requirements)
    assert new_plan.total_cents <= 1_100_000
    assert dict(new_plan.payments) == {"CLOUD-001": 600_000, "LOG-001": 450_000}
    engine.execute_plan(new_plan, requirements, "scenario-payroll")
    assert engine.state()["cash_cents"] >= 1_400_000
    with pytest.raises(ValidationError, match="protected cash"):
        engine.set_upcoming_obligation(1_000_000)
