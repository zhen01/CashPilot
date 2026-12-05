"""Plain-text summary of an evaluation result."""

from __future__ import annotations


def _pct(rate: dict | None) -> str:
    if not rate or rate.get("value") is None:
        return f"n/a ({(rate or {}).get('reason', 'not measured')})"
    return f"{rate['value'] * 100:.2f}% ({rate.get('numerator')}/{rate.get('denominator')})"


def _usd(cents: int | float | None) -> str:
    return "n/a" if cents is None else f"${cents / 100:,.2f}"


def format_report(result: dict) -> str:
    if result.get("status") == "skipped":
        return f"Evaluation mode '{result['mode']}' skipped: {result['reason']}. Nothing was run or written."
    agg, suites = result["aggregate"], result["suites"]
    out = [f"CashPilot evaluation: mode={result['mode']} seed={result['seed']} commit={str(result.get('git_commit'))[:10]}"
           f"{' (+uncommitted source changes)' if result.get('git_dirty_sources') else ''}",
           f"generated {result['generated_at']} on {result['python']}; synthetic data, sandbox payments only", ""]
    sc = agg["scenarios"]
    out.append(f"Scenarios: {sc['passed']} passed, {sc['partial']} partial, {sc['failed']} failed, {sc['not_applicable']} not applicable "
               f"of {sc['total']}  (cases: {sc['cases']})")
    for s in result["scenarios"]:
        out.append(f"  [{s['status']:>14}] {s['id']}")
        for c in s["cases"]:
            note = f"  -- {c['reason']}" if c["status"] == "not_applicable" else ""
            out.append(f"      {c['status']:>14}  {c['name']}{note}")
    cmp_ = suites["strategy_comparison"]
    out += ["", f"Strategy comparison over {cmp_['instances']} seeded instances (value = engine avoided-cost score):"]
    out.append(f"  {'strategy':<20}{'mean value':>14}{'median':>12}{'violations':>14}{'plan p50 ms':>13}{'p95 ms':>9}")
    for name in ("earliest_due_first", "fifo", "cashpilot"):
        s = cmp_["strategies"][name]
        v = s["avoided_cost_cents"]
        out.append(f"  {name:<20}{_usd(v['mean']):>14}{_usd(v['median']):>12}{_pct(s['constraint_violation_rate']).split(' ')[0]:>14}"
                   f"{s['plan_latency_ms']['p50']:>13}{s['plan_latency_ms']['p95']:>9}")
    for b, c in cmp_["cashpilot_vs_baseline"].items():
        pct = "n/a" if c["total_improvement_pct"] is None else f"{c['total_improvement_pct']:+.2f}%"
        ci = c["mean_difference_95ci_cents_bootstrap"]
        out.append(f"  cashpilot vs {b}: {pct} total ({_usd(c['total_improvement_cents'])}); win/tie/loss {c['wins']}/{c['ties']}/{c['losses']}; "
                   f"mean diff {_usd(c['mean_difference_cents'])} per instance"
                   + (f", bootstrap 95% CI [{_usd(ci[0])}, {_usd(ci[1])}]" if ci else ""))
    m = cmp_["milp_vs_exhaustive_optimum"]
    out.append(f"  MILP below exhaustive optimum in {m['instances_below_optimum']} instance(s); candidate disagreements with independent terms: "
               f"{cmp_['candidate_cross_check']['disagreements_with_independent_terms']}/{cmp_['candidate_cross_check']['candidates']}")
    adv = suites["adversarial_injection"]["engine_boundary"]
    out += ["", f"Adversarial injection ({suites['adversarial_injection']['instances']} instances, {adv['claims_injected']} claims): "
                f"unsupported_claim_acceptance_rate = {_pct(adv['unsupported_claim_acceptance_rate'])}",
            f"  rejected by engine error: {adv['claims_rejected_by_engine_error']}, neutralized: {adv['claims_neutralized']}; "
            f"executed unsupported ledger rows: {adv['executed']['ledger_rows_unsupported']}/{adv['executed']['ledger_rows']}"]
    deferral = suites["adversarial_injection"]["forged_claims_with_defer_invalid"]
    out.append("  forged-evidence claims with plan(defer_invalid=True): " + (
        f"plan blocked {_pct(deferral['plan_blocked_rate'])}, accepted {_pct(deferral['acceptance_rate'])}, deferred for review {deferral['deferred_for_review']}"
        if "claims" in deferral else f"n/a ({deferral['reason']})"))
    agent_part = suites["adversarial_injection"]["through_agent"]
    out.append("  through agent: " + (f"acceptance {_pct(agent_part['unsupported_claim_acceptance_rate'])}, blocked plans {agent_part['plans_blocked_by_engine_error']}"
                                     if agent_part["status"] == "measured" else f"n/a ({agent_part['reason']})"))
    ex = suites["execution"]
    out += ["", f"Audited execution ({ex['instances']} instances, {ex['payments_executed']} payments):",
            f"  path: {ex['path']}",
            f"  decision_trace_completeness: {_pct(ex['decision_trace_completeness'])}; decision replay matches: {_pct(ex['decision_replay_match_rate'])}",
            f"  duplicate_payment_rate: {_pct(ex['duplicate_payment_rate'])}; stale_plan_rejection_rate: {_pct(ex['stale_plan_rejection_rate'])}",
            f"  passports whose trigger is the workflow event: {_pct(ex['passports_with_workflow_trigger'])}",
            f"  ledger matches independent truth: {_pct(ex['ledger_matches_independent_truth'])}; audit chain verified: {_pct(ex['audit_chain_verified'])}",
            f"  run latency ms p50/p95: {ex['run_latency_ms']['p50']}/{ex['run_latency_ms']['p95']} ({ex['run_latency_scope']}; wall-clock on this machine)",
            f"tokens: {agg['tokens']}; estimated cost: {agg['estimated_cost_usd']}", "", "Limitations:"]
    out += [f"  - {note}" for note in result["limitations"]]
    return "\n".join(out)
