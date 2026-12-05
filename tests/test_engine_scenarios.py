import pytest

from cashpilot import CashEngine, ValidationError, load_requirements


@pytest.fixture
def engine(tmp_path):
    instance = CashEngine(tmp_path / "cashpilot.db")
    instance.seed()
    yield instance
    instance.close()


def test_apply_scenario_is_audited_and_atomic(engine):
    state = engine.apply_scenario("payroll", 400_000, 100_000)
    assert (state["upcoming_obligation_cents"], state["cash_cents"]) == (400_000, 2_600_000)
    with pytest.raises(ValidationError, match="protected cash"):
        engine.apply_scenario("huge", 2_000_000)
    assert engine.state() == state
    audit = engine.scenario_audit()
    assert [(a["name"], a["obligation_before_cents"], a["obligation_after_cents"], a["cash_delta_cents"], a["cash_after_cents"])
            for a in audit] == [("payroll", 0, 400_000, 100_000, 2_600_000)]


def test_candidates_expose_amount_and_avoided_cost(engine):
    rows = {c[0]: c[1:] for c in engine.candidates(load_requirements())}
    assert rows["SOFT-001"] == (285_000, 45_000)
    assert rows["MKT-001"][1] == 0
