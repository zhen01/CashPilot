"""Decision Intelligence Lab. Research-only UI; no executable plan is issued."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from cashpilot.evaluation import replay_suite
from cashpilot.intelligence import benchmark, counterfactual, stress_test
from helpers import dollars
import streamlit_app as legacy

ss = st.session_state


def _percentage(value):
    return 'N/A' if value is None else f'{value:.1f}%'


def _strategy_rows(strategies):
    return [{'Strategy': r['strategy'], 'Selected': ', '.join(r['selected']) or 'None',
             'Payment total': dollars(r['paid_cents']), 'Ending cash': dollars(r['cash_after_cents']),
             'Discount captured': dollars(r['discount_cents']), 'Estimated avoided cost': dollars(r['avoided_cost_cents']),
             'Unrealized opportunity': dollars(r['unrealized_opportunity_cents']),
             'Policy compliant': 'Yes' if r['policy_compliant'] else 'No'} for r in strategies]


def render_strategies(snapshot):
    st.subheader('01 / Strategy benchmark')
    st.caption('Same cash, outstanding invoices, trusted terms and policies. All three strategies are evaluated today, not over the forecast horizon.')
    strategies = benchmark(snapshot)
    due, hold, optimized = strategies
    cols = st.columns(3)
    cols[0].metric('CashPilot estimated avoided cost', dollars(optimized['avoided_cost_cents']))
    cols[1].metric('Value vs due-date first', dollars(optimized['avoided_cost_cents']-due['avoided_cost_cents']))
    cols[2].metric('Value vs hold all cash', dollars(optimized['avoided_cost_cents']-hold['avoided_cost_cents']))
    st.dataframe(pd.DataFrame(_strategy_rows(strategies)), hide_index=True)
    st.bar_chart(pd.DataFrame([{'Strategy': r['strategy'], 'Estimated value (USD)': r['avoided_cost_cents']/100,
                               'Cash headroom (USD)': r['headroom_cents']/100} for r in strategies]).set_index('Strategy'))
    if optimized['avoided_cost_cents'] == due['avoided_cost_cents']:
        st.info('At this snapshot, due-date first ties the optimizer. CashPilot does not claim a gain when the baseline performs equally well.')
    st.caption('Value is the engine’s estimated avoidable risk/fees and discount for its near-term window. It is not realized profit or a calibrated loss forecast. Hold all cash is a deliberately conservative comparison.')


def render_counterfactual(snapshot):
    st.subheader('02 / What if we must pay this invoice today?')
    if not snapshot.candidates:
        st.info('No outstanding invoices.'); return
    deferred = [c.invoice_id for c in snapshot.candidates if c.invoice_id not in snapshot.optimized]
    choices = deferred + [c.invoice_id for c in snapshot.candidates if c.invoice_id not in deferred]
    target = st.selectbox('Force an invoice', choices, key='lab_force_invoice')
    result = counterfactual(snapshot, target)
    if not result['feasible']:
        st.warning(result['reason']); return
    a, b = st.columns(2)
    a.metric('Estimated opportunity cost of override', dollars(result['opportunity_cost_cents']))
    b.metric('Replacement cash headroom', dollars(result['forced']['headroom_cents']))
    st.dataframe(pd.DataFrame(_strategy_rows([result['original'], result['forced']])), hide_index=True)
    st.markdown('**Displaced invoices:** ' + (', '.join(result['displaced']) or 'None'))
    st.markdown('**Newly selected:** ' + (', '.join(result['added']) or 'None'))
    st.caption('Forced selection is optimized under the same constraints. This is a simulation only and cannot be approved or executed.')


def _forecast_table(result):
    payments = result['payments']
    if payments:
        st.dataframe(pd.DataFrame([{'Invoice': p['invoice_id'], 'Pay on': p['date'], 'Contract due': p['due_date'],
                                   'Amount': dollars(p['amount_cents']), 'Discount': dollars(p['discount_cents']),
                                   'Estimated avoided cost': dollars(p['avoided_cost_cents']),
                                   'Timing': 'On time' if p['on_time'] else 'Late', 'Evidence': p['document_id']} for p in payments]), hide_index=True)
    else:
        st.info('No invoice payment is scheduled.')


def render_forecasts(snapshot):
    st.subheader('03 / Thirty-day liquidity schedule')
    st.caption('A new hypothetical receipt and expense are independent of past posted sandbox events. Today’s protected obligations remain reserved for the entire horizon.')
    a, b = st.columns(2)
    receipt = a.number_input('New forecast receipt (USD)', min_value=0, max_value=1000000, value=6000, step=500, key='lab_receipt')
    expense = b.number_input('Unexpected forecast expense (USD)', min_value=0, max_value=1000000, value=4000, step=500, key='lab_expense')
    scenarios = stress_test(snapshot, int(receipt)*100, int(expense)*100)
    base = scenarios[0]['adaptive']
    if base['feasible']:
        c = st.columns(3)
        c[0].metric('Scheduled payments', dollars(base['paid_cents']))
        c[1].metric('Estimated avoided cost', dollars(base['avoided_cost_cents']))
        c[2].metric('Minimum cash headroom', dollars(base['minimum_headroom_cents']))
        _forecast_table(base)
        st.caption('Unscheduled invoices: ' + (', '.join(base['unpaid']) or 'None'))
    else:
        st.error(base['reason'])
    frame = pd.DataFrame([{'Date': p['date'], 'Balance (USD)': p['cash_cents']/100, 'Protected cash (USD)': p['protected_cents']/100} for p in base['timeline']]).set_index('Date')
    st.line_chart(frame)
    st.caption('Time-indexed binary MILP: each invoice at most once; cash remains above the protected floor each day. First maximize documented on-time value and discount, then number of settlements, then defer equivalent payments to preserve liquidity. Late fees and operational losses are estimated economic costs, not separate forecast cash debits; they are not double-counted.')

    st.divider()
    st.subheader('04 / Liquidity stress test')
    st.caption('Replay the fixed base schedule under each shock, then independently optimize a new schedule. No scenario changes your real sandbox balance.')
    rows = []
    for r in scenarios:
        p = r['adaptive']
        rows.append({'Scenario': r['scenario'], 'Fixed base reserve shortfall': dollars(r['fixed_shortfall_cents']),
                     'Adaptive feasible': 'Yes' if p['feasible'] else 'No', 'Adaptive shortfall': dollars(p['shortfall_cents']),
                     'Adaptive avoided cost': dollars(p.get('avoided_cost_cents')), 'Adaptive ending cash': dollars(p.get('ending_cash_cents')),
                     'Unscheduled invoices': ', '.join(p['unpaid']) if p['feasible'] else 'No feasible schedule'})
    st.dataframe(pd.DataFrame(rows), hide_index=True)
    chart = pd.DataFrame({'Date': [p['date'] for p in base['timeline']], 'Protected cash (USD)': [p['protected_cents']/100 for p in base['timeline']]})
    for r in scenarios:
        chart[r['scenario']+' (adaptive)'] = [p['cash_cents']/100 for p in r['adaptive']['timeline']]
    st.line_chart(chart.set_index('Date'))
    choice = st.selectbox('Inspect stress scenario', [r['scenario'] for r in scenarios], key='lab_stress')
    selected = next(r for r in scenarios if r['scenario']==choice)
    st.caption('Forecast cash flows: ' + ', '.join(f"Day {f['day']}: {f['label']} ({dollars(f['amount_cents'])})" for f in selected['flows']))
    if selected['adaptive']['feasible']:
        _forecast_table(selected['adaptive'])
    else:
        st.error(selected['adaptive']['reason'] + ' Human intervention required; no recommendation can resolve this cash gap.')


def render_evaluation(reqs):
    st.subheader('05 / Agent evaluation')
    st.caption('Reviewed synthetic contract oracle, real evidence validation and optimizer checks. Replay regression tests are not measures of live LLM accuracy.')
    if ss.agent_mode is not None and hasattr(ss.service, 'evaluate_research'):
        ok, result = legacy.call('Scoring current investigation', ss.service.evaluate_research, reqs, ss.trace, ss.agent_mode)
        if ok:
            st.markdown(f'**Current investigation · {result["mode"].upper()}**')
            cols = st.columns(4)
            cols[0].metric('Invoice coverage', _percentage(result['coverage_pct']))
            cols[1].metric('Contract term accuracy', _percentage(result['term_accuracy_pct']))
            cols[2].metric('Valid citation coverage', _percentage(result['citation_coverage_pct']))
            cols[3].metric('Policy validation', 'Pass' if result['plan_valid'] else 'Fail')
            if result['plan_error']:
                st.warning(result['plan_error'])
            st.dataframe(pd.DataFrame(result['rows']), hide_index=True)
            if result['duplicate_invoices'] or result['unexpected_invoices']:
                st.warning(f"Duplicates: {result['duplicate_invoices']}; unexpected invoices: {result['unexpected_invoices']}")
            usage = ss.get('agent_usage') or {}
            st.caption(f"{result['tool_calls']} tool calls · {result['warnings']} warnings · {usage.get('elapsed_ms', 'N/A')} ms. Evaluation is scoped to currently outstanding invoices.")
            requests = usage.get('provider_requests')
            if requests is None:
                st.caption('Provider usage not available for this run.')
            elif requests == 0:
                st.caption('No LLM provider requests made; replay has zero provider token usage.')
            else:
                st.write(f"SDK requests attempted: {requests}; responses reporting usage: {usage['responses_with_usage']}; observed tokens in/out: {usage['input_tokens']:,}/{usage['output_tokens']:,}.")
                if requests != usage['responses_with_usage']:
                    st.warning('Provider usage is partial; a total run cost cannot be reliably estimated.')
                else:
                    st.caption('Optional price inputs: enter your actual provider rates per million tokens. Estimate excludes cache discounts and other provider charges.')
                    x, y = st.columns(2)
                    in_rate = x.number_input('Input USD per million tokens', min_value=0.0, step=0.01, key='lab_input_rate')
                    out_rate = y.number_input('Output USD per million tokens', min_value=0.0, step=0.01, key='lab_output_rate')
                    if in_rate or out_rate:
                        estimate = (usage['input_tokens']*in_rate+usage['output_tokens']*out_rate)/1_000_000
                        st.metric('Estimated provider cost (USD)', f'${estimate:.6f}')
    else:
        st.info('Investigate the contracts first to score your current agent run.')
    if st.button('Run offline regression suite', key='lab_eval', type='primary'):
        with st.spinner('Evaluating independent synthetic scenarios…'):
            ok, results = legacy.call('Running replay benchmark', replay_suite)
        if ok:
            ss.lab_eval_results = results
    if ss.get('lab_eval_results'):
        results = ss.lab_eval_results
        rows = [{'Scenario': r['case'], 'Mode': r['mode'], 'Terms': _percentage(r['term_accuracy_pct']),
                 'Citations': _percentage(r['citation_coverage_pct']), 'Coverage': _percentage(r['coverage_pct']),
                 'Expected decision': 'Pass' if r['expected_match'] else 'Fail',
                 'Policy': 'Pass' if r['plan_valid'] else 'Fail', 'Tool calls': r['tool_calls'], 'Elapsed (ms)': r['elapsed_ms']}
                for r in results]
        st.dataframe(pd.DataFrame(rows), hide_index=True)
        passed = sum(r['task_complete'] and r['expected_match'] for r in results)
        st.metric('End-to-end cases passed', f'{passed}/{len(results)}')


def render():
    st.title('Decision Intelligence Lab')
    st.caption('Compare strategies, quantify trade-offs, forecast liquidity and measure agent correctness. Research only · no payment authorization or execution.')
    if not hasattr(ss.service, 'research_snapshot'):
        st.warning('Research requires the real engine backend.'); return
    ok, outstanding = legacy.call('Loading research invoices', ss.service.list_outstanding_invoices)
    if not ok:
        return
    ids = {i['id'] for i in outstanding}
    ok, ledger = legacy.call('Loading research ledger', ss.service.get_ledger)
    if not ok:
        return
    paid = {row['invoice_id'] for row in ledger}
    reqs = [r for r in ss.requirements if r.invoice_id not in paid]
    if ids and not reqs:
        st.info('Investigate verified contract evidence before running financial simulations.')
        if st.button('Investigate for research', key='lab_investigate', type='primary'):
            with st.spinner('Investigating contracts…'):
                legacy.investigate('research:investigation')
            reqs = [r for r in ss.requirements if r.invoice_id not in paid]
    snap = None
    if not ids or reqs:
        ok, snap = legacy.call('Validating research snapshot', ss.service.research_snapshot, reqs)
    if snap:
        st.caption(f'Snapshot {snap.fingerprint} · as of {snap.as_of} · {len(snap.candidates)} outstanding invoices · protected cash {dollars(snap.floor)}')
    tabs = st.tabs(['Strategy benchmark', 'Counterfactual', 'Forecast & stress', 'Agent evaluation'])
    for tab, renderer in zip(tabs[:3], (render_strategies, render_counterfactual, render_forecasts)):
        with tab:
            if snap:
                legacy.call('Research simulation', renderer, snap)
            else:
                st.info('A complete engine-validated snapshot is required. See Agent evaluation for any evidence gaps.')
    with tabs[3]:
        render_evaluation(reqs)
