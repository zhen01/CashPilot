"""CashPilot: sandbox-only payment planning demo (Streamlit UI)."""

from __future__ import annotations

from html import escape
import sys
from pathlib import Path

APP_DIR = str(Path(__file__).resolve().parent)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

import theme  # noqa: E402
import wiring  # noqa: E402
from cashpilot.engine import ValidationError  # noqa: E402
from helpers import (  # noqa: E402
    MODE_BANNERS,
    TRUST_LABELS,
    ReadOnlyView,
    cash_chart_rows,
    connection_message,
    deferred_label,
    dollars,
    ledger_rows,
    payment_breakdown,
    payment_reason,
    plan_is_current,
    requirement_trust,
    run_key_for,
    scrub,
    scrub_obj,
    trust_map,
)


KIND_LABELS = {
    "thought": "thought",
    "tool_call": "tool call",
    "tool_result": "result",
    "requirement": "requirement",
    "warning": "warning",
    "final": "final",
}
PROVIDERS = ("OpenAI",)  # extension point: add providers here and branch in wiring.make_agent
ss = st.session_state


# --- credentials (session-only; never logged, cached, echoed or persisted) --------
def key_widget() -> str:
    return f"api_key_{ss.key_version}"


def current_key() -> str:
    return str(ss.get(key_widget(), "") or "").strip()


def live_ready() -> bool:
    """Live mode needs BYOK support, a key, and the light data-disclosure acknowledgement."""
    return wiring.byok_available() and bool(current_key()) and bool(ss.get("ai_consent"))


def safe(text) -> str:
    return scrub(text, current_key())


# --- session state -----------------------------------------------------------
def _init() -> None:
    if "service" not in ss:
        ss.service, ss.service_backend = wiring.make_service()
        ss.notices = []
        ss.key_version = 0
        ss.conn_status = None
        ss.run_live_requested = False
        ss.fallback_reason = ""
        _clear_flow()


def _clear_flow(keep_agent: bool = False) -> None:
    ss.plan = None
    ss.explanation = None
    ss.approved_plan_id = None
    ss.last_run = None
    if not keep_agent:
        ss.trace = []
        ss.requirements = []
        ss.agent_mode = None
        ss.agent_warnings = []
        ss.agent_backend = None
        ss.run_live_requested = False
        ss.fallback_reason = ""


def notify(level: str, message: str) -> None:
    ss.notices.append((level, safe(message)))


def call(label: str, fn, *args):
    """Run a service/agent call; show failures as readable messages, never tracebacks."""
    try:
        return True, fn(*args)
    except ValidationError as exc:
        notify("error", f"{label} was rejected by the engine: {exc}")
    except Exception as exc:  # noqa: BLE001 - UI boundary: never show a traceback
        notify("error", f"{label} failed: {type(exc).__name__}: {exc}")
    return False, None


# --- callbacks (run before the script body, so the dashboard is always fresh) -
def on_plan() -> None:
    ok, invoices = call("Loading invoices", ss.service.list_outstanding_invoices)
    if not ok:
        return
    outstanding = {i["id"] for i in invoices}
    reqs = [r for r in ss.requirements if r.invoice_id in outstanding]
    if not reqs:
        notify("warning", "No requirements for the outstanding invoices. Run the agent first.")
        return
    ok, view = call("Planning", ss.service.plan, reqs)
    if ok:
        ss.plan, ss.approved_plan_id = view, None
        ss.explanation = None
        explain = getattr(ss.service, "explain_plan", None)
        if explain is not None:
            _, ss.explanation = call("Explaining the plan", explain, view["plan_id"])


def on_approve() -> None:
    if ss.plan:
        ss.approved_plan_id = ss.plan["plan_id"]
        notify("info", f"Plan {ss.plan['plan_id'][:8]} approved. You can now execute it.")


def on_execute() -> None:
    plan = ss.plan
    if not plan or ss.approved_plan_id != plan["plan_id"]:
        notify("error", "Execute is blocked: create a plan and approve it first.")
        return
    ok, result = call("Execution", ss.service.execute, plan["plan_id"], run_key_for(plan["plan_id"]))
    if ok:
        ss.last_run = result
        ss.plan, ss.approved_plan_id, ss.explanation = None, None, None
        suffix = " (replayed, no duplicate payments)" if result.get("replayed") else ""
        notify("success", f"Executed {len(result['payments'])} sandbox payment(s){suffix}. "
                          f"Cash is now {dollars(result['cash_after_cents'])}.")


def on_apply_scenario() -> None:
    name = ss.scenario_choice
    ok, position = call("Applying scenario", ss.service.apply_scenario, name)
    if ok:
        _clear_flow(keep_agent=True)
        notify("success", f"Scenario '{name}' applied. Spendable is now {dollars(position['spendable_cents'])}. "
                          "Create a new plan to see the effect.")


def on_reset() -> None:
    ok, _ = call("Reset", ss.service.reset)
    if ok:
        _clear_flow()
        notify("success", "Database reset to the seed data.")


def on_key_edit() -> None:
    ss.conn_status = None


def on_test_connection() -> None:
    key = current_key()
    try:
        result = wiring.check_connection(key, ss.get("ai_model"))
        ss.conn_status = str(result.code)
    except Exception:  # noqa: BLE001 - never surface raw exception text near a credential
        ss.conn_status = "unknown"


def on_clear_credentials() -> None:
    ss.pop(key_widget(), None)  # drop the key from session state
    ss.key_version += 1  # fresh, empty input widget
    ss.ai_consent = False
    ss.conn_status = None
    _clear_flow()  # results of any live run are discarded; back to Offline Replay
    notify("success", "Credentials cleared. CashPilot is back in Offline replay mode.")


# --- rendering ---------------------------------------------------------------
def event_line(event: dict) -> str:
    tool = f" `{event['tool']}`" if event.get("tool") else ""
    args = f" {event['arguments']}" if event.get("arguments") else ""
    return f"**{KIND_LABELS.get(event['kind'], event['kind'])}**{tool}{args}: {event['content']}"


def expected_mode() -> str:
    if wiring.agent_kind() == "stub":
        return "stub"
    return "llm" if live_ready() else "replay"


def trace_warnings() -> list[str]:
    seen = [e["content"] for e in ss.trace if e["kind"] == "warning"]
    return seen + [w for w in ss.agent_warnings if w not in seen]


def render_mode_banner() -> None:
    """Prominent agent-mode label; after a run it reflects what actually ran (the LLM can fall back)."""
    if ss.agent_mode is None:
        kind, title, text = MODE_BANNERS[expected_mode()]
        theme.banner(kind, title, f" (before the first run) {text}")
        return
    if ss.run_live_requested and ss.agent_mode != "llm":
        reason = ss.fallback_reason or "no reason was reported"
        theme.banner("fallback", "Live LLM requested but fell back to Offline Replay", f": {reason}")
        return
    kind, title, text = MODE_BANNERS.get(ss.agent_mode, ("replay", ss.agent_mode.upper(), ""))
    theme.banner(kind, title, f" {text}")


def render_dashboard() -> None:
    theme.eyebrow("Overview")
    st.subheader("Financial position")
    ok, pos = call("Loading cash position", ss.service.get_cash_position)
    if not ok:
        return
    cols = st.columns(4)
    cols[0].metric("Cash", dollars(pos["cash_cents"]))
    cols[1].metric("Protected reserve", dollars(pos["reserve_cents"]))
    cols[2].metric("Upcoming obligations", dollars(pos["upcoming_obligation_cents"]))
    cols[3].metric("Spendable", dollars(pos["spendable_cents"]),
                   help="Cash minus reserve minus obligations, never below $0.")
    st.caption(f"As of {pos['as_of']} · sandbox only, synthetic data")
    ok, invoices = call("Loading invoices", ss.service.list_outstanding_invoices)
    if ok:
        st.markdown("**Outstanding invoices**")
        if invoices:
            rows = [{"Invoice": i["id"], "Vendor": i["vendor"], "Amount": dollars(i["face_cents"])} for i in invoices]
            st.dataframe(pd.DataFrame(rows), hide_index=True)
        else:
            st.info("All invoices are paid.")


def start_agent():
    """Build this session's agent: live only when ready, otherwise offline replay. Returns (agent, live_requested)."""
    live = live_ready()
    key = current_key() if live else None
    try:
        agent, backend = wiring.make_agent(api_key=key, model=ss.get("ai_model"))
    except Exception as exc:  # noqa: BLE001
        notify("warning", f"Could not start the live LLM agent ({type(exc).__name__}); using offline replay.")
        ss.fallback_reason = "the LLM agent could not be started"
        agent, backend = wiring.make_agent(api_key=None, model=None)
    ss.agent_backend = backend
    return agent, live


def render_agent() -> None:
    theme.eyebrow("Step 1")
    st.subheader("Investigate")
    st.caption("The agent reads vendor documents through read-only tools and proposes requirements. "
               "It never computes amounts or moves money.")
    clicked = st.button("Run agent", key="run_agent", type="primary")
    area = st.container()
    if clicked:
        ss.trace, ss.requirements, ss.agent_warnings, ss.fallback_reason = [], [], [], ""
        _clear_flow(keep_agent=True)
        key = current_key()
        with area:
            with st.status("Agent investigating…", expanded=True) as status:
                live_box = st.container()
                agent, live = start_agent()
                ss.run_live_requested = live

                def on_event(event) -> None:
                    ss.trace.append(scrub_obj(event.to_dict(), key))
                    live_box.markdown(event_line(ss.trace[-1]))

                ok, result = call("Agent run", agent.run, ReadOnlyView(ss.service), on_event)
                if ok:
                    ss.requirements = list(result.requirements)
                    ss.agent_mode = result.mode
                    ss.agent_warnings = [scrub(w, key) for w in result.warnings]
                    if live and result.mode != "llm":
                        ss.fallback_reason = (trace_warnings() or [ss.fallback_reason or "no reason was reported"])[0][:300]
                    status.update(label=f"Agent finished: {len(ss.requirements)} requirement(s) proposed",
                                  state="complete")
                else:
                    ss.agent_mode = "replay" if live else None
                    ss.fallback_reason = ss.fallback_reason or "the LLM run failed"
                    status.update(label="Agent failed", state="error")
    elif ss.trace:
        with area:
            with st.expander(f"Agent trace ({len(ss.trace)} events)", expanded=False):
                for event in ss.trace:
                    st.markdown(event_line(event))
    warnings = trace_warnings()
    if warnings:
        st.markdown("**Agent warnings**")
        for warning in warnings:
            st.warning(warning)
    if ss.agent_backend:
        st.caption(f"Agent backend: {ss.agent_backend}")


def render_evidence() -> None:
    theme.eyebrow("Evidence")
    st.subheader("Documents and requirements")
    ok, documents = call("Loading documents", ss.service.list_documents)
    trust = trust_map(documents) if ok else {}
    if ok:
        st.caption("Verified documents come from the reviewed source registry. Anything else is unverified: "
                   "its claims are quarantined and never change a payment.")
        for d in documents:
            level = trust[d["document_id"]]
            st.markdown(f"`{escape(d['document_id'])}` · {escape(str(d.get('title', '')))} · "
                        f"{theme.pill(level, TRUST_LABELS[level])}", unsafe_allow_html=True)
    if not ss.requirements:
        return
    st.markdown("**Evidence per requirement**")
    for r in ss.requirements:
        level = requirement_trust(r, trust)
        with st.container(border=True):
            st.markdown(f"**{escape(r.invoice_id)}** · `{escape(r.document_id)}` · "
                        f"{theme.pill(level, TRUST_LABELS[level])}", unsafe_allow_html=True)
            st.markdown(f"> {r.evidence}")
            terms = [f"due {r.due_date}", f"late fee {dollars(r.late_fee_cents)}",
                     f"operational loss {dollars(r.operational_loss_cents)}"]
            if r.discount_percent:
                terms.append(f"{r.discount_percent}% discount by {r.discount_deadline}")
            st.caption("Proposed terms: " + " · ".join(terms) + ". The engine re-verifies these against the document.")
            if level == "unverified":
                st.caption("This source is unverified, so the engine ignores these terms and treats the invoice at face value.")
            if getattr(r, "corroborated_by", None):
                st.caption(f"Corroborated by `{r.corroborated_by}`.")


def render_plan() -> None:
    theme.eyebrow("Step 2")
    st.subheader("Plan")
    st.button("Create plan", key="create_plan", on_click=on_plan, disabled=not ss.requirements,
              help=None if ss.requirements else "Run the agent first.")
    plan = ss.plan
    if plan:
        ok, pos = call("Loading cash position", ss.service.get_cash_position)
        if ok and not plan_is_current(plan, pos):
            ss.plan = ss.approved_plan_id = ss.explanation = plan = None
            st.warning("The financial state changed, so the old plan was discarded. Create a new plan.")
    if not plan:
        st.caption("Plan executed. Create a new plan to continue." if ss.last_run else "No plan yet.")
        return
    explanation = ss.explanation or {}
    discounts = {d["invoice_id"]: d for d in explanation.get("discounts", [])}
    cols = st.columns(3)
    cols[0].metric("Total to pay", dollars(plan["total_cents"]))
    cols[1].metric("Cash after", dollars(plan["cash_after_cents"]), delta=dollars(-plan["total_cents"]), delta_color="off")
    cols[2].metric("Estimated avoided cost", dollars(plan["estimated_avoided_cost_cents"]))
    floor = plan["reserve_cents"] + plan["upcoming_obligation_cents"]
    if plan["cash_after_cents"] >= floor:
        st.success(f"Cash after payment ({dollars(plan['cash_after_cents'])}) stays at or above "
                   f"reserve plus obligations ({dollars(floor)}).")
    else:
        st.error("This plan would breach protected cash.")
    st.caption(f"Plan ID `{plan['plan_id']}`")

    st.markdown("**Before and after cash**")
    chart = pd.DataFrame(cash_chart_rows(plan)).set_index("Item")
    left, right = st.columns([3, 2])
    left.bar_chart(chart, y="USD", color="#0F362A")
    right.dataframe(chart.assign(USD=[dollars(round(v * 100)) for v in chart["USD"]]).rename(columns={"USD": "Amount"}))

    st.markdown("**Payments (what to pay and why)**")
    if plan["payments"]:
        for p in plan["payments"]:
            level = p.get("trust") if p.get("trust") in TRUST_LABELS else "verified"
            with st.container(border=True):
                st.markdown(f"**{escape(p['invoice_id'])}** · {escape(p['vendor'])} · "
                            f"{theme.pill(level, TRUST_LABELS[level])}", unsafe_allow_html=True)
                st.markdown(payment_breakdown(p, discounts.get(p["invoice_id"])))
                st.markdown(payment_reason(p))
                st.caption(f"Source `{p['document_id']}`:")
                st.markdown(f"> {p['evidence']}")
        if explanation:
            st.markdown("**How the total adds up**")
            st.info(explanation["summary"])
            st.caption(f"Face {dollars(explanation['face_total_cents'])} − discounts "
                       f"{dollars(explanation['discount_total_cents'])} = {dollars(explanation['total_cents'])}")
            with st.expander("Who decides what"):
                for key, text in explanation.get("provenance", {}).items():
                    st.markdown(f"**{key.replace('_', ' ').capitalize()}:** {text}")
    else:
        st.info("Nothing can be paid safely right now.")

    st.markdown("**Deferred (why not paid)**")
    if plan["deferred"]:
        for d in plan["deferred"]:
            with st.container(border=True):
                badge = theme.pill("unverified", "unverified, ignored") if d["reason"].lower().startswith("unverified source") else ""
                st.markdown(f"**{escape(d['invoice_id'])}** · {escape(d['vendor'])} · {deferred_label(d['reason'])} {badge}",
                            unsafe_allow_html=True)
                st.markdown(d["reason"])
    else:
        st.caption("Nothing deferred.")


def render_execute() -> None:
    theme.eyebrow("Step 3")
    st.subheader("Approve and execute")
    plan = ss.plan
    approved = bool(plan) and ss.approved_plan_id == plan["plan_id"]
    cols = st.columns(2)
    cols[0].button("Approve plan", key="approve", on_click=on_approve, disabled=not plan or approved)
    can_execute = approved and bool(plan["payments"])
    cols[1].button("Execute (sandbox)", key="execute", on_click=on_execute, disabled=not can_execute, type="primary")
    if not plan:
        st.caption("Execute is blocked until a plan exists and you approve it.")
    elif not approved:
        st.caption("Review the plan, then approve it. Execute stays blocked until then.")
    elif not plan["payments"]:
        st.caption("Approved, but the plan has no payments, so there is nothing to execute.")
    else:
        st.caption("Approved. Executing records sandbox payments only; no real money moves.")
    if ss.last_run:
        run = ss.last_run
        st.markdown(f"**Last execution:** {len(run['payments'])} payment(s), "
                    f"cash after {dollars(run['cash_after_cents'])}" + (" (replayed)" if run.get("replayed") else ""))


def render_ledger() -> None:
    theme.eyebrow("Record")
    st.subheader("Ledger")
    ok, ledger = call("Loading ledger", ss.service.get_ledger)
    if ok:
        if ledger:
            st.dataframe(pd.DataFrame(ledger_rows(ledger)), hide_index=True)
        else:
            st.caption("No sandbox payments yet.")


def render_ai_config() -> None:
    theme.eyebrow("AI configuration")
    available = wiring.byok_available()
    st.selectbox("Provider", PROVIDERS, key="ai_provider", disabled=True)
    st.text_input("OpenAI API key", type="password", key=key_widget(), on_change=on_key_edit,
                  autocomplete="new-password", placeholder="sk-…", disabled=not available,
                  help="Held only in this browser session's server memory. Never stored, logged or shared.")
    models = wiring.supported_models() or ("not available",)
    st.selectbox("Model", models, key="ai_model", disabled=not available)
    st.checkbox("I understand synthetic documents are sent to OpenAI in live mode", key="ai_consent",
                disabled=not available)
    c1, c2 = st.columns(2)
    c1.button("Test Connection", key="test_connection", on_click=on_test_connection,
              disabled=not (available and current_key()))
    c2.button("Clear credentials", key="clear_credentials", on_click=on_clear_credentials,
              disabled=not (current_key() or ss.get("ai_consent")))
    if ss.conn_status:
        level, text = connection_message(ss.conn_status)
        getattr(st, level)(text)
    if live_ready():
        st.markdown(theme.pill("live", "Live LLM mode"), unsafe_allow_html=True)
        st.markdown('<div class="cp-side-note">The next run sends the synthetic vendor documents, invoice metadata and '
                    'cash position the agent reads via tools to OpenAI. Synthetic data only; do not use real data. '
                    'A test is recommended but not required. If the call fails, CashPilot falls back to offline replay '
                    'and says so.</div>', unsafe_allow_html=True)
    else:
        st.markdown(theme.pill("replay", "Offline replay mode"), unsafe_allow_html=True)
        note = ("Live LLM is not available in this build." if not available else
                "Replay is deterministic and works with no key. Enter a key and tick the acknowledgement to switch to live mode.")
        st.markdown(f'<div class="cp-side-note">{escape(note)}</div>', unsafe_allow_html=True)


def render_sidebar() -> None:
    with st.sidebar:
        render_ai_config()
        theme.eyebrow("Scenario")
        ok, scenarios = call("Loading scenarios", ss.service.list_scenarios)
        if ok and scenarios:
            titles = {s["name"]: s for s in scenarios}
            st.selectbox("Scenario", list(titles), key="scenario_choice", format_func=lambda n: titles[n]["title"])
            st.caption(titles[ss.scenario_choice]["description"])
            st.button("Apply scenario", key="apply_scenario", on_click=on_apply_scenario)
        st.divider()
        st.button("Reset demo", key="reset", on_click=on_reset)
        st.caption(f"Service backend: {ss.service_backend}")


def main() -> None:
    st.set_page_config(page_title="CashPilot", page_icon=None, layout="wide")
    theme.inject()
    _init()
    theme.wordmark()
    banner_slot = st.container()
    notice_slot = st.container()
    render_sidebar()
    render_dashboard()
    st.divider()
    render_agent()
    render_evidence()
    st.divider()
    render_plan()
    render_execute()
    st.divider()
    render_ledger()
    with banner_slot:
        render_mode_banner()
    with notice_slot:
        for level, message in ss.notices:
            getattr(st, level)(message)
    ss.notices = []


if __name__ == "__main__":
    main()
