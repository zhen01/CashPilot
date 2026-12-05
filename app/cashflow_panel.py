"""Advisory seven-day cash-flow outlook (``service.cashflow_plan`` / ``service.cashflow_compare``).

Advisory and synthetic: the schedule never authorizes or executes a payment. Every figure comes from the service; the
UI only lays it out. Requirements are the ones recorded in the workflow's ``plan_created`` audit event.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

import theme
from cashpilot.engine import Requirement, ValidationError
from helpers import dollars

SCENARIOS = ("optimistic", "base", "stress")
STRATEGY_TITLES = {"robust_milp": "Robust schedule (recommended)", "pay_now_greedy": "Pay now, greedy",
                   "earliest_due_first": "Earliest due first"}


def requirements_from_plan_event(event: dict | None) -> tuple[list[Requirement], list[str]]:
    """Rebuild the plan's requirements from its audit record. Returns (requirements, notes)."""
    notes: list[str] = []
    rows = ((event or {}).get("inputs") or {}).get("requirements") or []
    out: list[Requirement] = []
    for row in rows:
        try:
            out.append(Requirement(invoice_id=row["invoice_id"], document_id=row["document_id"], evidence=row.get("evidence", ""),
                                   due_date=row["due_date"], late_fee_cents=int(row["late_fee_cents"]),
                                   operational_loss_cents=int(row["operational_loss_cents"]),
                                   discount_percent=int(row["discount_percent"]), discount_deadline=row.get("discount_deadline"),
                                   corroborated_by=row.get("corroborated_by")))
        except (KeyError, TypeError, ValueError):
            notes.append(f"A recorded requirement for {row.get('invoice_id', 'an invoice')} was incomplete and was skipped.")
    if any(len(r.evidence) >= 200 for r in out):
        notes.append("Some recorded evidence excerpts were truncated at 200 characters in the audit record; the engine may "
                     "therefore exclude those invoices from the outlook.")
    return out, notes


def _balance_frame(dates: list[str], scenarios: dict, reserve_floor: int) -> pd.DataFrame:
    frame = pd.DataFrame({s.capitalize(): [v / 100 for v in scenarios[s]["daily_balance_cents"]] for s in SCENARIOS if s in scenarios},
                         index=pd.to_datetime(dates[:len(next(iter(scenarios.values()))["daily_balance_cents"])]))
    frame["Reserve floor"] = reserve_floor / 100
    return frame


def _scenario_table(scenarios: dict) -> pd.DataFrame:
    rows = []
    for name in SCENARIOS:
        sc = scenarios.get(name)
        if not sc:
            continue
        violations = sc.get("reserve_violations") or []
        worst = max((v.get("shortfall_cents", 0) for v in violations), default=0)
        rows.append({"Scenario": name.capitalize(), "Lowest balance": dollars(sc["min_balance_cents"]),
                     "Headroom over reserve": dollars(sc["headroom_cents"]),
                     "Reserve violations": f"{len(violations)} day(s), worst shortfall {dollars(worst)}" if violations else "none",
                     "Within reserve": "yes" if sc.get("feasible") else "NO",
                     "Expected benefit": dollars((sc.get("benefit") or {}).get("net_benefit_cents", 0))})
    return pd.DataFrame(rows)


def _schedule_tables(rec: dict) -> None:
    schedule = rec.get("schedule") or []
    if schedule:
        st.dataframe(pd.DataFrame([{"Invoice": r["invoice_id"], "Vendor": r.get("vendor"), "Suggested pay date": r["date"],
                                    "Amount": dollars(r["amount_cents"]), "Discount": dollars(r.get("discount_cents", 0)),
                                    "Due": r.get("due_date"), "Why": r.get("reason", "")} for r in schedule]), hide_index=True)
    else:
        st.caption("The robust schedule pays nothing inside the horizon.")
    carried = rec.get("carried_forward") or []
    if carried:
        st.markdown("**Carried forward (no in-horizon gain from paying earlier)**")
        st.dataframe(pd.DataFrame([{"Invoice": r["invoice_id"], "Vendor": r.get("vendor"), "Due": r.get("due_date"),
                                    "Latest safe date": r.get("latest_safe_date"), "Amount": dollars(r.get("face_cents", 0)),
                                    "Why": r.get("reason", "")} for r in carried]), hide_index=True)
    unpaid = rec.get("unpaid_in_horizon") or []
    if unpaid:
        st.markdown("**Not paid inside the horizon**")
        for item in unpaid:
            st.markdown(f"- {item.get('invoice_id', item) if isinstance(item, dict) else item}"
                        + (f": {item.get('reason')}" if isinstance(item, dict) and item.get("reason") else ""))


def _benefit_table(rec: dict) -> pd.DataFrame:
    e = rec.get("economics") or {}
    labels = (("discount_captured_cents", "Discounts captured"), ("penalties_avoided_cents", "Late fees avoided"),
              ("losses_avoided_cents", "Operational losses avoided"), ("penalties_incurred_cents", "Late fees incurred by waiting"),
              ("losses_incurred_cents", "Operational losses incurred by waiting"), ("net_benefit_cents", "Net expected benefit"))
    return pd.DataFrame([{"Component": label, "Amount": dollars(e.get(key, 0))} for key, label in labels if key in e])


def _strategy_table(strategies: dict) -> pd.DataFrame:
    rows = []
    for name, strat in strategies.items():
        rows.append({"Strategy": STRATEGY_TITLES.get(name, name), "Paid in horizon": dollars(strat.get("total_paid_cents", 0)),
                     "Expected benefit": dollars(strat.get("net_benefit_cents", 0)),
                     "Worst-case balance": dollars(strat.get("worst_case_balance_cents", 0)),
                     "Within reserve in every scenario": "yes" if strat.get("robust_feasible") else "NO",
                     "Scenarios with violations": ", ".join(strat.get("violating_scenarios") or []) or "none"})
    return pd.DataFrame(rows)


def _single_period(ref: dict | None, differences: list[str]) -> None:
    if not ref:
        return
    st.markdown("**Today's single-period plan, checked against the stress scenario**")
    selected = ", ".join(ref.get("selected") or []) or "nothing"
    if ref.get("feasible_in_all_scenarios"):
        st.success(f"If the single-period plan ({selected}; {dollars(ref.get('total_cents', 0))}) were paid entirely today, the "
                   "reserve would hold in every scenario.")
    else:
        bad = ref.get("violating_scenarios") or []
        detail = []
        for name in bad:
            rows = (ref.get("violations") or {}).get(name) or []
            if rows:
                worst = max(rows, key=lambda r: r.get("shortfall_cents", 0))
                detail.append(f"short by {dollars(worst.get('shortfall_cents', 0))}, balance {dollars(worst.get('balance_cents', 0))}"
                              if len(bad) == 1 else f"{name}: short by {dollars(worst.get('shortfall_cents', 0))}")
        st.error(f"If the single-period plan ({selected}; {dollars(ref.get('total_cents', 0))}) were paid entirely today, it would "
                 f"breach the protected reserve in the {', '.join(bad)} scenario" + (f" ({'; '.join(detail)})." if detail else "."))
    st.caption(str(ref.get("note") or ""))
    if differences:
        with st.expander("How the recommended schedule differs from the single-period plan"):
            for d in differences:
                st.markdown(f"- {d}")


def render(service, wf: dict | None, plan_event: dict | None, cache: dict) -> None:
    """Draw the outlook for the selected workflow's plan. ``cache`` is per-session state (never module-global)."""
    st.subheader("Seven-day cash-flow outlook")
    st.markdown(theme.pill("warn", "Advisory"), unsafe_allow_html=True)
    st.markdown("This outlook is advisory and **never authorizes or executes a payment**. Only the plan above, approved by you, "
                "can be executed.")
    if not hasattr(service, "cashflow_compare") or not hasattr(service, "cashflow_plan"):
        st.info("**The cash-flow outlook is not available in this build.** The service has no cashflow methods. Nothing is simulated here.")
        return
    reqs, notes = requirements_from_plan_event(plan_event)
    if not reqs:
        st.info("**No outlook for this workflow.** It has no recorded plan requirements to project, so nothing is computed or "
                "guessed.")
        for n in notes:
            st.caption(n)
        return
    try:
        key = ((plan_event or {}).get("plan_id"), service.state_fingerprint())
        if cache.get("key") != key:
            cache.clear()
            cache.update(key=key, compare=service.cashflow_compare(reqs), plan=service.cashflow_plan(reqs))
        compare, plan = cache["compare"], cache["plan"]
    except ValidationError as exc:
        st.warning(f"The cash-flow outlook could not be computed: {exc}")
        return
    except Exception as exc:  # noqa: BLE001 - UI boundary: never a traceback
        st.warning(f"The cash-flow outlook could not be computed ({type(exc).__name__}: {exc}).")
        return
    if plan.get("authorizes_payment") is not False or plan.get("advisory") is not True:
        st.error("The service did not label this outlook advisory, so it is not shown.")
        return
    st.info(str(plan.get("label") or "SYNTHETIC ASSUMPTIONS"))
    st.caption(str(plan.get("disclaimer") or ""))
    for n in notes:
        st.caption(n)

    rec = plan["recommended"]
    scenarios = rec.get("scenarios") or {}
    cols = st.columns(4)
    cols[0].metric("Expected benefit (recommended)", dollars(rec.get("net_benefit_cents", 0)))
    cols[1].metric("Worst-case balance", dollars(rec.get("worst_case_balance_cents", 0)))
    cols[2].metric("Headroom over reserve (worst case)", dollars(rec.get("worst_case_headroom_cents", 0)))
    cols[3].metric("Reserve violations", sum(len((scenarios.get(s) or {}).get("reserve_violations") or []) for s in SCENARIOS))
    st.caption(f"Horizon {plan.get('horizon_days')} days from {plan.get('as_of')} · opening cash {dollars(plan.get('opening_cash_cents', 0))} · "
               f"reserve floor {dollars(plan.get('reserve_floor_cents', 0))} (reserve plus protected obligations).")

    st.markdown("**Recommended pay dates**")
    _schedule_tables(rec)
    if plan.get("excluded_invoices") or rec.get("excluded"):
        st.markdown("**Excluded from the outlook (unverified or held for review; never scheduled)**")
        for item in (plan.get("excluded_invoices") or rec.get("excluded") or []):
            st.markdown(f"- {item.get('invoice_id', item) if isinstance(item, dict) else item}"
                        + (f": {item.get('reason')}" if isinstance(item, dict) and item.get("reason") else ""))

    if scenarios:
        st.markdown("**Projected end-of-day balance per scenario (USD)**")
        st.line_chart(_balance_frame(plan.get("dates") or [], scenarios, plan.get("reserve_floor_cents", 0)))
        st.dataframe(_scenario_table(scenarios), hide_index=True)
        with st.expander("Daily projected balances"):
            frame = _balance_frame(plan.get("dates") or [], scenarios, plan.get("reserve_floor_cents", 0)).drop(columns="Reserve floor")
            frame.index = frame.index.strftime("%Y-%m-%d")
            st.dataframe(frame.map(lambda v: dollars(int(round(v * 100)))))
    st.markdown("**Expected benefit of the recommended schedule**")
    st.dataframe(_benefit_table(rec), hide_index=True)
    st.markdown("**Strategies compared across all three scenarios**")
    st.dataframe(_strategy_table(compare.get("strategies") or {}), hide_index=True)
    _single_period(plan.get("single_period_reference") or compare.get("single_period_reference"),
                   (plan.get("single_period_reference") or {}).get("differences") or [])

    with st.expander("Assumptions and uncertainty"):
        st.markdown(f"**Uncertainty.** {plan.get('uncertainty', '')}")
        for name, text in (plan.get("scenario_descriptions") or {}).items():
            st.markdown(f"- **{name.capitalize()}**: {text}")
        for a in plan.get("assumptions") or []:
            st.markdown(f"- {a}")
        for name in SCENARIOS:
            sc = scenarios.get(name) or {}
            if sc.get("receipts") or sc.get("obligations"):
                st.markdown(f"**{name.capitalize()} inputs (synthetic)**")
                if sc.get("receipts"):
                    st.json(sc["receipts"], expanded=False)
                if sc.get("obligations"):
                    st.json(sc["obligations"], expanded=False)
