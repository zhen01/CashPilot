"""Treasury workspace: alternative, live-backed UI for CashPilot.

Run from repository root with:
PYTHONPATH=src .venv/bin/streamlit run app/treasury_workspace.py --server.port 8502

The existing Streamlit callbacks and service are deliberately reused. No
financial logic, policy, credentials or payment execution is duplicated here.
"""
from __future__ import annotations

from html import escape

import pandas as pd
import streamlit as st
import streamlit_app as legacy
import intelligence_lab

from helpers import dollars

ss = st.session_state
PAGES = ("Overview", "Payments", "Decision Lab", "Agent Activity", "Trust Center", "Documents", "Settings")

CSS = """
<style>
:root { --cp-green:#173e33; --cp-deep:#142e27; --cp-cream:#f5f7f5; --cp-soft:#547168; }
[data-testid="stAppViewContainer"] {background:#f5f7f5;}
.block-container {max-width:1320px;padding-top:2rem;padding-bottom:3rem;}
h1,h2,h3,[data-testid="stHeading"] h1,[data-testid="stHeading"] h2,[data-testid="stHeading"] h3 {
 font-family:Inter,system-ui,sans-serif!important;letter-spacing:-.035em;font-weight:650;color:#18372e;
}
[data-testid="stMetric"] {border-radius:12px;padding:18px;border:1px solid #dfe6e1;box-shadow:0 1px 2px #163b3108;}
[data-testid="stMetricValue"] {font-family:Inter,system-ui,sans-serif;font-size:1.85rem;}
[data-testid="stMetricLabel"] p {font-variant:normal;letter-spacing:0;color:#54665f;}
[data-testid="stSidebar"] {background:#142e27;}
[data-testid="stSidebar"] [data-testid="stRadio"] label {padding:6px 0;}
[data-testid="stVerticalBlockBorderWrapper"] {border-radius:12px;}
.cp-workspace-brand {font-size:1.65rem;font-weight:700;letter-spacing:-.07em;color:#f5f7f5;margin:.3rem 0 1rem;}
.cp-workspace-kicker {text-transform:uppercase;font-size:.72rem;font-weight:600;letter-spacing:.12em;color:#547168;margin:0 0 .4rem;}
.cp-allocation {height:18px;display:flex;border-radius:6px;overflow:hidden;background:#e4ebe6;margin:16px 0 10px;}
.cp-allocation span {height:100%;display:block;}
.cp-legend {display:flex;flex-wrap:wrap;gap:18px;font-size:.82rem;color:#53665d;}
.cp-dot {display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px;}
</style>
"""

def goto(page: str) -> None:
    ss.workspace_page = page


def investigate_and_plan(trigger: str) -> None:
    """One bounded investigation and optimization; never approve or execute."""
    if legacy.investigate(trigger):
        legacy.on_plan()


def on_financial_event() -> None:
    """A synthetic finance event triggers a fresh audited investigation and plan."""
    name = ss.scenario_choice
    ok, before = legacy.call("Reading pre-event state", ss.service.get_cash_position)
    if not ok:
        return
    previous = ss.plan
    ok, after = legacy.call("Applying scenario", ss.service.apply_scenario, name)
    if not ok:
        return
    if before == after and previous is not None:
        legacy.notify("info", "Event received, but financial state did not change. Existing plan retained.")
        return
    # Invalidate the UI's approval even if the new investigation fails.
    legacy._clear_flow()
    ok, invoices = legacy.call("Checking outstanding invoices", ss.service.list_outstanding_invoices)
    if ok and invoices:
        investigate_and_plan(f"event:{name}")
    result = ss.plan
    if previous and result and hasattr(ss.service, "record_replan"):
        recorded, _ = legacy.call("Recording decision impact", ss.service.record_replan,
                                  previous["plan_id"], result["plan_id"])
        if not recorded:
            ss.plan = ss.explanation = result = None
    ss.event_review = {"event": name, "before": before, "after": after, "previous": previous,
                       "replacement": result, "status": ("ready" if result else "no invoices" if ok and not invoices else "review required")}
    if result:
        legacy.notify("success", "Financial event investigated and replanned automatically. New approval required.")
    elif ok and not invoices:
        legacy.notify("info", "Event received. No outstanding invoices remain.")
    else:
        legacy.notify("warning", "Event applied; no safe replacement plan was produced. Review the investigation.")


def render_event_review() -> None:
    review = ss.get("event_review")
    if not review:
        return
    old, new = review["previous"], review["replacement"]
    before, after = review["before"], review["after"]
    with st.container(border=True):
        st.subheader("Latest financial event · decision impact")
        st.caption(f"{review['event'].replace('_', ' ').title()} · {review['status']} · generated comparison of actual plan outputs")
        cols = st.columns(3)
        cols[0].metric("Prior spendable", dollars(before["spendable_cents"]))
        cols[1].metric("Updated spendable", dollars(after["spendable_cents"]),
                       delta=dollars(after["spendable_cents"] - before["spendable_cents"]))
        cols[2].metric("New proposed payments", dollars(new["total_cents"]) if new else "—")
        if old and new:
            previous = {p["invoice_id"]: p for p in old["payments"]}
            current = {p["invoice_id"]: p for p in new["payments"]}
            deferred = {p["invoice_id"]: p["reason"] for p in new["deferred"]}
            rows = []
            for iid in sorted(previous.keys() | current.keys()):
                p, n = previous.get(iid), current.get(iid)
                rows.append({"Invoice": iid, "Prior payment": dollars(p["amount_cents"]) if p else "—",
                             "New payment": dollars(n["amount_cents"]) if n else "—",
                             "Decision": "Added" if p is None else "Deferred" if n is None else
                             "Amount changed" if p["amount_cents"] != n["amount_cents"] else "Retained",
                             "Reason": deferred.get(iid, "Selected by financial optimizer")})
            if rows:
                st.dataframe(pd.DataFrame(rows), hide_index=True)
            st.caption(f"Prior plan {old['plan_id'][:8]} → replacement {new['plan_id'][:8]}. "
                       f"Estimated avoided cost: {dollars(old['estimated_avoided_cost_cents'])} → "
                       f"{dollars(new['estimated_avoided_cost_cents'])} (synthetic estimates).")
        elif old:
            st.warning("Previous recommendation is no longer active; no replacement was generated.")
        elif new:
            st.caption("First recommendation after this event; no prior pending plan to compare.")
        if new and ss.plan and ss.plan["plan_id"] == new["plan_id"] and ss.approved_plan_id != new["plan_id"]:
            st.info("Replacement plan awaits explicit approval; no money has moved.")


def heading(section: str, title: str, description: str) -> None:
    st.markdown(f'<div class="cp-workspace-kicker">{escape(section)}</div>', unsafe_allow_html=True)
    st.title(title)
    st.caption(description)

def allocation(pos: dict) -> None:
    cash = max(0, int(pos["cash_cents"]))
    reserve = max(0, int(pos["reserve_cents"]))
    obligation = max(0, int(pos["upcoming_obligation_cents"]))
    spendable = max(0, int(pos["spendable_cents"]))
    # Clip the visualization to actual cash; figures below retain the true amounts.
    segments = [
        ("Reserve", reserve, "#245b48"),
        ("Obligations", obligation, "#b9a47d"),
        ("Spendable", spendable, "#9ab8aa"),
    ]
    remaining = cash
    bars, legend = [], []
    for label, amount, color in segments:
        visible = min(remaining, amount)
        remaining -= visible
        width = 100 * visible / cash if cash else 0
        bars.append(f'<span style="width:{width:.6f}%;background:{color}"></span>')
        legend.append(f'<span><i class="cp-dot" style="background:{color}"></i>{label} {escape(dollars(amount))}</span>')
    st.markdown('<div class="cp-allocation">' + "".join(bars) + '</div><div class="cp-legend">' + "".join(legend) + '</div>', unsafe_allow_html=True)

def overview() -> None:
    heading("Treasury / Overview", "Your financial position", "A decision-focused view of liquidity and upcoming payment actions.")
    ok, pos = legacy.call("Loading cash position", ss.service.get_cash_position)
    ok_inv, invoices = legacy.call("Loading invoices", ss.service.list_outstanding_invoices)
    if not ok:
        return
    outstanding = sum(i["face_cents"] for i in invoices) if ok_inv else None
    cols = st.columns(4)
    cols[0].metric("Cash balance", dollars(pos["cash_cents"]))
    cols[1].metric("Available to pay", dollars(pos["spendable_cents"]))
    cols[2].metric("Outstanding invoices", dollars(outstanding))
    cols[3].metric("Protected cash", dollars(pos["reserve_cents"] + pos["upcoming_obligation_cents"]))
    left, right = st.columns([3, 2], gap="large")
    with left:
        with st.container(border=True):
            st.subheader("Cash allocation")
            allocation(pos)
            st.caption(f"As of {pos['as_of']} · Synthetic workspace")
            if pos["cash_cents"] < pos["reserve_cents"] + pos["upcoming_obligation_cents"]:
                st.error("Cash is below protected obligations.")
    with right:
        with st.container(border=True):
            st.subheader("Needs your attention")
            if pos["upcoming_obligation_cents"]:
                st.warning(f"{dollars(pos['upcoming_obligation_cents'])} in protected upcoming obligations.")
            if ss.plan:
                st.markdown(f"**Payment plan ready: {dollars(ss.plan['total_cents'])}**")
                st.caption("Review evidence and authorize sandbox execution.")
                st.button("Review plan", on_click=goto, args=("Payments",), type="primary", key="ws_review")
            elif ss.requirements:
                st.markdown("**Investigation complete**")
                st.button("Review and create plan", on_click=goto, args=("Payments",), type="primary", key="ws_create")
            else:
                st.markdown("**Start a payment investigation**")
                st.button("Investigate & optimize", on_click=investigate_and_plan, args=("workspace:initial",),
                          type="primary", key="ws_investigate")
            st.caption("Publish a synthetic finance event in the sidebar to automatically investigate and replan.")
    render_event_review()
    st.subheader("Outstanding invoices")
    if ok_inv and invoices:
        selected = {p["invoice_id"]: p for p in (ss.plan or {}).get("payments", [])}
        deferred = {d["invoice_id"]: d for d in (ss.plan or {}).get("deferred", [])}
        rows = []
        for invoice in invoices:
            iid = invoice["id"]
            action = "Pay now" if iid in selected else "Deferred" if iid in deferred else "Not planned"
            rows.append({"Invoice": iid, "Vendor": invoice["vendor"], "Amount": dollars(invoice["face_cents"]), "Recommendation": action})
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    elif ok_inv:
        st.info("No outstanding invoices.")

def payments() -> None:
    heading("Treasury / Payments", "Payment decisions", "Review the actual optimizer output, approve a specific plan, and execute in the sandbox.")
    if not ss.requirements:
        st.button("Investigate documents first", on_click=goto, args=("Agent Activity",), key="ws_pay_investigate")
    render_event_review()
    legacy.render_plan()
    legacy.render_execute()
    with st.expander("Evidence and extracted requirements"):
        legacy.render_evidence()
    with st.expander("Payment ledger"):
        legacy.render_ledger()

def activity() -> None:
    heading("Intelligence / Activity", "Agent operations", "Run the investigation and inspect the actual tool events and exceptions.")
    legacy.render_agent()
    if ss.requirements:
        st.button("Continue to payment decisions", on_click=goto, args=("Payments",), type="primary", key="ws_activity_pay")

def trust() -> None:
    heading("Governance / Trust", "Trust & verification", "Review actual evidence, approved payment records, and investigation events.")
    ok, docs = legacy.call("Loading documents", ss.service.list_documents)
    ok_ledger, ledger = legacy.call("Loading ledger", ss.service.get_ledger)
    cols = st.columns(3)
    cols[0].metric("Verified sources", sum(d.get("trust") == "verified" for d in docs) if ok else "Unavailable")
    cols[1].metric("Unverified sources", sum(d.get("trust") != "verified" for d in docs) if ok else "Unavailable")
    cols[2].metric("Recorded payments", len(ledger) if ok_ledger else "Unavailable")
    st.caption("Source registry classification is not independent verification of the underlying business facts.")
    if ss.plan:
        with st.container(border=True):
            st.subheader("Current decision")
            st.write("Plan ID:", ss.plan["plan_id"])
            st.write("Approval:", "Approved in this session" if ss.approved_plan_id == ss.plan["plan_id"] else "Pending approval")
            if ss.explanation:
                st.write(ss.explanation.get("summary", ""))
    with st.expander("Source evidence", expanded=True):
        legacy.render_evidence()
    with st.expander("Investigation event trace"):
        if ss.trace:
            for event in ss.trace:
                st.markdown(legacy.event_line(event))
        else:
            st.caption("No investigation has been recorded in this session.")
    st.subheader("Decision passports & execution ledger")
    legacy.render_ledger()
    legacy.render_audit()

def documents() -> None:
    heading("Knowledge / Sources", "Business documents", "Inspect the source registry and exact evidence used by the agent.")
    legacy.render_evidence()

def settings() -> None:
    heading("Workspace / Configuration", "Settings", "AI credentials and demo scenarios are managed in the sidebar.")
    ok, policy = legacy.call("Loading payment policy", ss.service.get_payment_policy)
    if ok:
        with st.container(border=True):
            st.subheader("Active payment policy")
            st.json(policy, expanded=False)
    st.caption("Policy settings are read-only in this release. All payments are synthetic and sandbox-only.")

def main() -> None:
    st.set_page_config(page_title="CashPilot | Treasury Workspace", layout="wide")
    legacy.theme.inject()
    st.markdown(CSS, unsafe_allow_html=True)
    legacy._init()
    with st.sidebar:
        st.markdown('<div class="cp-workspace-brand">cashpilot.</div>', unsafe_allow_html=True)
        st.caption("TREASURY WORKSPACE")
        st.radio("Workspace navigation", PAGES, key="workspace_page", label_visibility="collapsed")
        st.divider()
        # Render every run so Streamlit widget cleanup does not discard credentials.
        with st.expander("AI configuration", expanded=False):
            legacy.render_ai_config()
        with st.expander("Scenario & reset", expanded=False):
            ok, scenarios = legacy.call("Loading scenarios", ss.service.list_scenarios)
            if ok and scenarios:
                titles = {s["name"]: s for s in scenarios}
                st.selectbox("Scenario", list(titles), key="scenario_choice", format_func=lambda n: titles[n]["title"])
                st.caption(titles[ss.scenario_choice]["description"])
                st.button("Publish event & replan", key="apply_scenario", on_click=on_financial_event,
                          help="Simulates a financial event; the agent investigates and proposes a replacement. Never executes automatically.")
            st.button("Reset demo", key="reset", on_click=legacy.on_reset)
        st.caption("SANDBOX ONLY")
        st.caption(f"Service backend: {ss.service_backend}")
    banner = st.container()
    notices = st.container()
    {"Overview": overview, "Payments": payments, "Decision Lab": intelligence_lab.render, "Agent Activity": activity,
     "Trust Center": trust, "Documents": documents, "Settings": settings}[ss.workspace_page]()
    with banner:
        legacy.render_mode_banner()
    with notices:
        for level, message in ss.notices:
            getattr(st, level)(message)
    ss.notices = []

if __name__ == "__main__":
    main()
