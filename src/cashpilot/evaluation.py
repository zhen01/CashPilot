"""Synthetic agent evaluations against a checked-in, reviewed oracle.

No API calls are needed for the replay suite. A live run can be scored from its
actual outputs, but replay results must never be presented as live LLM quality.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from time import perf_counter

from .engine import CashEngine, Requirement, ValidationError, load_requirements


TERM_FIELDS = ('due_date', 'late_fee_cents', 'operational_loss_cents', 'discount_percent', 'discount_deadline')


def evaluate(engine: CashEngine, requirements: list[Requirement], trace: list[dict], mode: str,
             oracle_path: Path, expected_selection: set[str] | None = None) -> dict:
    ids = {i['id'] for i in engine.outstanding()}
    gold = {r.invoice_id: r for r in load_requirements(oracle_path) if r.invoice_id in ids}
    if set(gold) != ids:
        raise ValidationError('reviewed evaluation oracle does not cover all outstanding invoices')
    counts = Counter(r.invoice_id for r in requirements)
    actual = {r.invoice_id: r for r in requirements}
    rows = []
    for iid, expected in sorted(gold.items()):
        r = actual.get(iid)
        unique = counts[iid] == 1
        equal = sum(getattr(r, field) == getattr(expected, field) for field in TERM_FIELDS) if r and unique else 0
        citation_valid = False
        trust = 'missing'
        if r and unique:
            try:
                trust = engine.validate_requirement(r)
                citation_valid = trust in ('verified', 'corroborated')
            except (ValidationError, ValueError, TypeError):
                trust = 'invalid'
        rows.append({'invoice_id': iid, 'present': unique, 'terms_correct': equal,
                     'terms_total': len(TERM_FIELDS), 'citation_valid': citation_valid, 'trust': trust})
    extras = sorted(set(actual)-ids)
    plan = None
    error = None
    try:
        plan = engine.plan(requirements)
    except (ValidationError, ValueError, TypeError) as exc:
        error = str(exc)
    selected = {iid for iid, _ in plan.payments} if plan else set()
    expected_match = selected == expected_selection if (expected_selection is not None and plan is not None) else None
    n = len(rows)
    correct = sum(row['terms_correct'] for row in rows)
    valid = sum(row['citation_valid'] for row in rows)
    coverage = sum(row['present'] for row in rows)
    return {'mode': mode, 'expected_invoices': n, 'covered_invoices': coverage,
            'correct_terms': correct, 'total_terms': n*len(TERM_FIELDS), 'valid_citations': valid,
            'coverage_pct': 100*coverage/n if n else None, 'term_accuracy_pct': 100*correct/(n*len(TERM_FIELDS)) if n else None,
            'citation_coverage_pct': 100*valid/n if n else None,
            'unexpected_invoices': extras, 'duplicate_invoices': sorted(i for i, count in counts.items() if count>1),
            'plan_valid': plan is not None, 'selected': sorted(selected), 'expected_selection': sorted(expected_selection) if expected_selection is not None else None,
            'expected_match': expected_match, 'plan_error': error,
            'task_complete': plan is not None and coverage == n and correct == n*len(TERM_FIELDS) and valid == n and not extras,
            'tool_calls': sum(e.get('kind') == 'tool_call' for e in trace),
            'warnings': sum(e.get('kind') == 'warning' for e in trace), 'rows': rows}


def replay_suite() -> list[dict]:
    """Run independent synthetic scenarios using real tools and optimizer."""
    from .agent.replay_agent import ReplayAgent
    from .service import CashPilotService

    cases = [('Baseline', None, {'CLOUD-001', 'LOG-001', 'SOFT-001'}),
             ('Payroll obligation', 'payroll_run', {'CLOUD-001', 'LOG-001'}),
             ('Customer receipt', 'customer_receipt', {'CLOUD-001', 'LOG-001', 'SOFT-001', 'EQUIP-001'}),
             ('Receipt after payroll settlement', 'post_settlement', {'SOFT-001', 'EQUIP-001'})]
    results = []
    for label, scenario, expected in cases:
        service = CashPilotService()
        try:
            if scenario == 'post_settlement':
                # A fresh isolated sandbox: exercise actual state transition before re-investigation.
                service.apply_scenario('payroll_run')
                initial = ReplayAgent().run(service)
                plan = service.plan(list(initial.requirements))
                service.approve(plan['plan_id'], 'evaluation:isolated-sandbox')
                service.execute(plan['plan_id'], run_key='evaluation-only')
                service.apply_scenario('customer_receipt')
            elif scenario:
                service.apply_scenario(scenario)
            start = perf_counter()
            agent = ReplayAgent().run(service.tools_for_run(service.begin_run(trigger='evaluation:replay')))
            elapsed = round((perf_counter()-start)*1000)
            result = service.evaluate_research(list(agent.requirements), [e.to_dict() for e in agent.trace], agent.mode, expected)
            results.append({'case': label, 'elapsed_ms': elapsed, **result})
        finally:
            service.close()
    return results
