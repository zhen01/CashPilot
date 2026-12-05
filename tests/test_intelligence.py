"""Independent acceptance tests for all five research features."""
from dataclasses import replace
from itertools import product
import json

import pytest

from cashpilot.engine import ValidationError, load_requirements
from cashpilot.service import CashPilotService
from cashpilot.intelligence import Flow, benchmark, counterfactual, schedule, stress_test, _option
from cashpilot.evaluation import replay_suite
from datetime import date


@pytest.fixture
def svc():
    service = CashPilotService(require_approval=True)
    yield service
    service.close()


def test_benchmark_same_inputs_no_claimed_gain_when_tied(svc):
    reqs = load_requirements()
    s = svc.research_snapshot(reqs)
    due, cash, optimal = benchmark(s)
    assert due['selected'] == optimal['selected'] == ['CLOUD-001', 'LOG-001', 'SOFT-001']
    assert optimal['avoided_cost_cents'] == due['avoided_cost_cents'] == 1_535_000
    assert cash['paid_cents'] == 0 and cash['cash_after_cents'] == 2_500_000
    assert all(r['policy_compliant'] for r in (due, cash, optimal))
    assert json.dumps(benchmark(s)) and len(s.fingerprint) == 16
    assert svc.get_ledger() == [] and svc.audit_events() == []


def test_counterfactual_forced_invoice_opportunity_cost(svc):
    s = svc.research_snapshot(load_requirements())
    r = counterfactual(s, 'MKT-001')
    assert r['feasible'] and r['forced']['policy_compliant']
    assert r['displaced'] == ['LOG-001'] and r['added'] == ['MKT-001']
    assert r['opportunity_cost_cents'] == 290_000
    assert 'plan_id' not in r and not svc.get_ledger()
    # A verified invoice that exceeds available capacity must still be denied.
    tight = replace(s, obligation_cents=1_200_000)
    assert not counterfactual(tight, 'CLOUD-001')['feasible']


def test_schedule_is_daily_feasible_and_matches_bruteforce_small_horizon(svc):
    s = svc.research_snapshot(load_requirements())
    flows = (Flow(2, 600_000, 'forecast receipt'),)
    result = schedule(s, flows, days=3)
    assert result['feasible']
    assert len(result['payments']) == len(set(p['invoice_id'] for p in result['payments']))
    assert all(p['headroom_cents'] >= 0 for p in result['timeline'])
    start = date.fromisoformat(s.as_of)
    best = 0
    for choices in product((None, 0, 1, 2), repeat=len(s.candidates)):
        payments = [_option(c, start, day) for c, day in zip(s.candidates, choices) if day is not None]
        if all(sum(p['amount_cents'] for p in payments if p['day'] <= d) <= s.capacity+(600_000 if d>=2 else 0) for d in range(3)):
            best = max(best, sum(p['avoided_cost_cents'] for p in payments))
    assert result['avoided_cost_cents'] == best
    assert any(p['invoice_id']=='SOFT-001' and p['discount_cents']==15_000 and p['day']<=1 for p in result['payments'])
    assert svc.get_cash_position()['cash_cents'] == 2_500_000


def test_stress_fixed_plan_vs_adaptation_and_impossible_cash(svc):
    s = svc.research_snapshot(load_requirements())
    results = stress_test(s)
    assert [r['fixed_shortfall_cents'] for r in results] == [0, 335_000, 735_000]
    for r in results:
        assert r['adaptive']['feasible'] and r['adaptive']['shortfall_cents'] == 0
        assert min(p['headroom_cents'] for p in r['adaptive']['timeline']) >= 0
    severe = stress_test(s, expense_cents=2_000_000)[2]['adaptive']
    assert not severe['feasible'] and severe['shortfall_cents'] == 500_000 and not severe['payments']
    with pytest.raises(ValidationError):
        schedule(s, (Flow(30, 1000, 'out of horizon'),))


def test_unverified_contract_never_authorizes_research_payments(svc):
    reqs = load_requirements()
    # Mark a reviewed source unverified in this isolated engine: the snapshot is revalidated.
    svc.engine.trust.pop('marketing_contract.md')
    s = svc.research_snapshot(reqs)
    assert not counterfactual(s, 'MKT-001')['feasible']
    assert all('MKT-001' not in r['selected'] for r in benchmark(s))
    assert 'MKT-001' not in {p['invoice_id'] for p in schedule(s, (Flow(2, 2_000_000, 'receipt'),))['payments']}


def test_snapshot_fails_closed_on_incomplete_or_invalid_evidence(svc):
    reqs = load_requirements()
    with pytest.raises(ValidationError):
        svc.research_snapshot(reqs[:-1])
    with pytest.raises(ValidationError):
        svc.research_snapshot([replace(reqs[0], evidence='not a quote'), *reqs[1:]])


def test_evaluation_missing_and_bad_evidence_counted(svc):
    reqs = load_requirements()
    score = svc.evaluate_research([replace(reqs[0], evidence='bad'), *reqs[1:-1]], [], 'llm')
    assert score['coverage_pct'] == 80.0 and score['citation_coverage_pct'] == 60.0
    assert not score['task_complete'] and not score['plan_valid']
    extra = svc.evaluate_research(reqs+[replace(reqs[0], invoice_id='UNKNOWN')], [], 'llm')
    assert extra['unexpected_invoices'] == ['UNKNOWN'] and not extra['task_complete']


def test_replay_suite_quality_and_replanning():
    results = replay_suite()
    assert len(results) == 4
    assert all(r['task_complete'] and r['expected_match'] and r['mode']=='replay' for r in results)
    assert results[-1]['expected_invoices'] == 3 and results[-1]['selected'] == ['EQUIP-001', 'SOFT-001']
