"""Rendering of ``eval_results/<mode>.json`` (written only by ``cashpilot.evals.run_evaluation``).

Nothing here computes or invents a number: every figure is read from the result file. Values the harness could not
measure are shown as ``not measured: <reason>``. All text goes through st.* text elements (no unsafe HTML).
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from helpers import dollars

STATUS_LABELS = {"passed": "Passed", "partial": "Partial", "not_applicable": "Not applicable", "failed": "FAILED", "error": "ERROR"}
RATIO_PAIRS = (("numerator", "denominator"), ("detected", "variants"), ("rejected_without_side_effects", "attempts"))


def humanize(key: str) -> str:
    return str(key).replace("_", " ")


def fmt_number(name: str, value) -> str:
    """Format one measured value by the unit its name carries (…_cents, …_rate, …_pct)."""
    if isinstance(value, bool) or value is None:
        return str(value)
    if isinstance(value, list):
        return " / ".join(fmt_number(name, v) for v in value)
    if isinstance(value, (int, float)):
        low = name.lower()
        if low.endswith("_cents") or low.endswith("cents"):
            return dollars(int(round(value)))
        if low.endswith("_pct") or low.endswith("pct"):
            return f"{value:,.2f}%"
        if (low.endswith("rate") or "completeness" in low) and 0 <= value <= 1:
            return f"{value:.1%}"
        return f"{value:,}" if isinstance(value, int) else f"{value:,.3f}"
    return str(value)


def metric_rows(path: tuple[str, ...], obj, rows: list[dict]) -> None:
    """Flatten the aggregate block into (metric, result, basis, note) rows without dropping nulls."""
    label = " › ".join(humanize(p) for p in path)
    if isinstance(obj, dict):
        if "p50" in obj and "p95" in obj:
            rows.append({"Metric": label, "Result": f"p50 {obj['p50']} ms · p95 {obj['p95']} ms", "Basis": f"n={obj.get('n', '?')}",
                         "Note": str(obj.get("note") or "")})
            return
        if "value" in obj or "numerator" in obj or "detected" in obj:
            value = obj.get("value")
            basis = next((f"{obj[a]}/{obj[b]}" for a, b in RATIO_PAIRS if a in obj and b in obj), "")
            if value is None:
                rows.append({"Metric": label, "Result": "not measured: " + str(obj.get("reason") or "no reason reported"),
                             "Basis": basis, "Note": ""})
            else:
                rows.append({"Metric": label, "Result": fmt_number(path[-1], value), "Basis": basis,
                             "Note": str(obj.get("note") or obj.get("reason") or "")})
            return
        for key, value in obj.items():
            if key in ("note", "reason"):
                continue
            metric_rows(path + (key,), value, rows)
        return
    if isinstance(obj, (str, int, float, list)) or obj is None:
        if obj is None:
            rows.append({"Metric": label, "Result": "not measured: no reason reported", "Basis": "", "Note": ""})
        else:
            rows.append({"Metric": label, "Result": fmt_number(path[-1], obj), "Basis": "", "Note": ""})


def scenario_status(s: dict) -> str:
    status = s.get("status")
    if status in STATUS_LABELS:
        return status
    passed = s.get("passed")
    return "passed" if passed is True else "not_applicable" if passed is None else "failed"


def case_counts(s: dict) -> str:
    counts: dict[str, int] = {}
    for case in s.get("cases") or []:
        counts[case.get("status", "?")] = counts.get(case.get("status", "?"), 0) + 1
    return " · ".join(f"{n} {STATUS_LABELS.get(k, str(k)).lower()}" for k, n in counts.items()) or "-"


def why(s: dict) -> str:
    reasons = [f"{c.get('name')}: {c.get('reason') or c.get('status')}" for c in s.get("cases") or []
               if c.get("status") not in (None, "passed")]
    return "; ".join(reasons)


def scenario_section(scenarios: list[dict]) -> None:
    st.markdown("**Scenarios**")
    st.dataframe(pd.DataFrame([{"Scenario": s.get("title") or s.get("id"), "Result": STATUS_LABELS[scenario_status(s)],
                                "Cases": case_counts(s), "Why not fully passed": why(s),
                                "Duration (ms)": f"{s.get('duration_ms', 0):,.0f}"} for s in scenarios]), hide_index=True)
    st.caption("Partial means some cases could not be exercised in this mode (reason listed); not applicable cases are never "
               "counted as passed.")
    for s in scenarios:
        with st.expander(f"{s.get('title') or s.get('id')} · {STATUS_LABELS[scenario_status(s)]}"):
            cases = s.get("cases") or []
            if cases:
                st.dataframe(pd.DataFrame([{"Case": c.get("name"), "Result": STATUS_LABELS.get(c.get("status"), str(c.get("status"))),
                                            "Reason": c.get("reason") or c.get("missing_capability") or ""} for c in cases]),
                             hide_index=True)
            st.markdown("**Expected**")
            for name, text in (s.get("expected") or {}).items():
                st.markdown(f"- `{name}`: {text if text is not None else 'not applicable in this mode'}")
            with st.expander("Technical details: observed values and metrics"):
                st.json({"observed": s.get("observed"), "metrics": s.get("metrics")}, expanded=False)


def strategy_section(data: dict) -> None:
    strategies = data.get("strategies") or {}
    if not strategies:
        return
    st.markdown("**Strategy comparison** (seeded synthetic instances; every plan judged by the independent validator)")
    rows = []
    for name, m in strategies.items():
        avoided, viol, lat = m.get("avoided_cost_cents") or {}, m.get("constraint_violation_rate") or {}, m.get("plan_latency_ms") or {}
        rows.append({"Strategy": humanize(name), "Instances": avoided.get("n", ""),
                     "Mean avoided cost": dollars(int(avoided["mean"])) if avoided.get("mean") is not None else "not measured",
                     "Median": dollars(int(avoided["median"])) if avoided.get("median") is not None else "not measured",
                     "Constraint violations": f"{viol.get('numerator')}/{viol.get('denominator')}" if viol else "not measured",
                     "Plan latency p50 / p95 (ms)": f"{lat.get('p50')} / {lat.get('p95')}" if lat else "not measured"})
    st.dataframe(pd.DataFrame(rows), hide_index=True)
    versus = ((data.get("suites") or {}).get("strategy_comparison") or {}).get("cashpilot_vs_baseline") or {}
    if versus:
        rows = []
        for base, m in versus.items():
            pct = m.get("total_improvement_pct")
            ci = m.get("mean_difference_95ci_cents_bootstrap")
            rows.append({"CashPilot vs": humanize(base), "Wins / ties / losses": f"{m.get('wins')} / {m.get('ties')} / {m.get('losses')}",
                         "Total improvement": dollars(int(m.get("total_improvement_cents") or 0)),
                         "Improvement %": f"{pct:.2f}%" if pct is not None else "not measured: " + str(m.get("total_improvement_pct_reason") or "no reason"),
                         "Mean per instance (95% bootstrap CI)": (f"{dollars(int(m['mean_difference_cents']))} "
                                                                  f"({dollars(int(ci[0]))} to {dollars(int(ci[1]))})") if ci else "not measured"})
        st.dataframe(pd.DataFrame(rows), hide_index=True)
    st.caption("Value is the engine's own avoided-cost score on synthetic instances, not realized cash. See the limitations below.")


def render_result(mode: str, data: dict) -> None:
    """Render one mode's result file in full."""
    st.markdown(f"**Mode** {data.get('mode', mode)} · **status** {data.get('status')} · **generated** {data.get('generated_at')} · "
                f"**commit** `{str(data.get('git_commit'))[:10]}` · **seed** {data.get('seed')}")
    if data.get("git_dirty_sources"):
        st.warning("These results were generated from uncommitted source changes.")
    st.caption(f"Python {data.get('python')} · {data.get('platform')}. Written by the evaluation harness; the UI does not alter it.")
    if data.get("methodology"):
        st.markdown("**Methodology**")
        st.text(str(data["methodology"]))
    agg = data.get("aggregate") or {}
    summary = agg.get("scenarios") or {}
    if summary:
        cols = st.columns(5)
        cols[0].metric("Scenarios", summary.get("total", "?"))
        cols[1].metric("Passed", summary.get("passed", "?"))
        cols[2].metric("Partial", summary.get("partial", "?"))
        cols[3].metric("Not applicable", summary.get("not_applicable", "?"))
        cols[4].metric("Failed", summary.get("failed", "?"))
    scenarios = data.get("scenarios") or []
    if scenarios:
        scenario_section(scenarios)
    strategy_section(data)
    rows: list[dict] = []
    for key, value in agg.items():
        if key != "scenarios":
            metric_rows((key,), value, rows)
    if rows:
        st.markdown("**Aggregate metrics** (numerator/denominator shown where measured)")
        st.dataframe(pd.DataFrame(rows), hide_index=True)
    if data.get("suites"):
        with st.expander("Technical details: suites (adversarial injection, execution, strategy comparison)"):
            st.json(data["suites"], expanded=False)
    if data.get("parameters"):
        with st.expander("Run parameters"):
            st.json(data["parameters"], expanded=False)
    if data.get("limitations"):
        with st.expander("Limitations (read before quoting any number)", expanded=True):
            for item in data["limitations"]:
                st.markdown(f"- {item}")
