"""Treasury workspace: event-driven, audit-backed UI for CashPilot.

Run from the repository root with:
    PYTHONPATH=src .venv/bin/streamlit run app/treasury_workspace.py --server.port 8502

Everything shown here is read from the backend (service, workflow engine, audit trail, evaluation files).
Nothing is mocked: when a capability is missing from the build the page says so. Execution is never
automatic; a payment needs an explicit approval of the exact plan. Dynamic text is rendered with st.* text
elements or html-escaped, never as unsafe HTML.
"""
from __future__ import annotations

from datetime import date, timedelta
from html import escape

import pandas as pd
import streamlit as st
import cashflow_panel
import eval_panel
import streamlit_app as legacy  # session bootstrap, BYOK panel, passport renderer, audit panel
import theme
import wiring
from cashpilot.contracts import EVENT_TYPES, Auditable, Treasury
from cashpilot.engine import ValidationError
from helpers import (
    ATTENTION_STATES,
    EVAL_MODES,
    dollars,
    eval_dir,
    friendly_workflow_error,
    latest_plan_event,
    load_eval_results,
    scrub,
    scrub_obj,
    state_kind,
    state_label,
    to_cents,
)

ss = st.session_state
PAGES = ("Overview", "Payments", "Agent Activity", "Trust Center", "Documents", "Settings")

CSS = """
<style>
:root { --cp-green:#173e33; --cp-deep:#142e27; --cp-cream:#f5f7f5; --cp-soft:#547168; }
[data-testid="stAppViewContainer"] {background:#f5f7f5;}
html, body, [data-testid="stMarkdownContainer"] {font-family:Inter,system-ui,sans-serif;}
.block-container {max-width:1320px;padding-top:2rem;padding-bottom:3rem;}
h1,h2,h3,[data-testid="stHeading"] h1,[data-testid="stHeading"] h2,[data-testid="stHeading"] h3 {
 font-family:Inter,system-ui,sans-serif!important;letter-spacing:-.035em;font-weight:650;color:#18372e;
}
[data-testid="stMetric"] {border-radius:12px;padding:18px;border:1px solid #dfe6e1;box-shadow:0 1px 2px #163b3108;}
[data-testid="stMetricValue"] {font-family:Inter,system-ui,sans-serif;font-size:1.85rem;font-variant-numeric:tabular-nums;}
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

EVENT_TITLES = {
    "invoice_received": "Invoice received",
    "customer_payment_received": "Customer payment received",
    "obligation_detected": "Obligation detected",
    "contract_updated": "Contract updated",
    "evidence_conflict_detected": "Conflicting evidence detected",
    "policy_changed": "Policy changed",
    "payment_execution_failed": "Payment execution failed",
}


# --- small shared helpers ----------------------------------------------------------
def goto(page: str, workflow_id: str | None = None) -> None:
    ss.workspace_page = page
    if workflow_id:
        ss.sel_wf = workflow_id
        ss.pop("wf_picker", None)


def heading(section: str, title: str, description: str) -> None:
    st.markdown(f'<div class="cp-workspace-kicker">{escape(section)}</div>', unsafe_allow_html=True)
    st.title(title)
    st.caption(description)


def pill(kind: str, label: str) -> None:
    st.markdown(theme.pill(kind, label), unsafe_allow_html=True)


def key() -> str:
    return legacy.current_key()


def clean(value):
    """Defense in depth: redact the BYOK key (and key-shaped text) from anything the backend returns."""
    return scrub_obj(value, key())


def info_unavailable(what: str, detail: str) -> None:
    st.info(f"**{what} is not available in this build.** {detail} Nothing is simulated here.")


def has_audit() -> bool:
    return isinstance(ss.service, Auditable)


def has_treasury() -> bool:
    return isinstance(ss.service, Treasury)


def workflow_unavailable() -> None:
    reason = ss.get("workflow_status")
    detail = {
        "no_workflow_module": "The workflow module (cashpilot.workflow) is not installed.",
        "no_treasury": "The service does not implement the Treasury interface the workflow needs.",
        "stubs": "Stub mode is active.",
    }.get(reason, "")
    st.info(f"**Workflow engine not available in this build.** {detail} Events cannot be processed and no plans "
            "are generated here; nothing is simulated. The classic console on port 8501 still supports manual runs.")


def ensure_agent() -> None:
    """Give the workflow the agent matching the current BYOK state (replay without a key and consent)."""
    if ss.workflow is None:
        return
    live = legacy.live_ready()
    try:
        agent, backend = wiring.make_agent(api_key=legacy.current_key() if live else None, model=ss.get("ai_model"))
    except Exception as exc:  # noqa: BLE001
        legacy.notify("warning", f"Could not start the live LLM agent ({type(exc).__name__}); using offline replay.")
        agent, backend = wiring.make_agent(api_key=None, model=None)
    ss.workflow.set_agent(agent)
    ss.agent_backend = backend


def init_workspace() -> None:
    legacy._init()
    if "workflow_status" not in ss:
        agent, _ = wiring.make_agent(api_key=None, model=None)
        ss.workflow, ss.workflow_status = wiring.make_workflow(ss.service, agent)
        ss.sel_wf = None
        ss.last_event_result = None
    ss.setdefault("workspace_page", PAGES[0])


def load_context() -> dict:
    """One consistent read of backend state per script run (every number on every page comes from here)."""
    ctx: dict = {"workflows": [], "events": [], "audit": [], "docs": [], "findings": [], "ledger": [], "invoices": []}
    ok, ctx["pos"] = legacy.call("Loading cash position", ss.service.get_cash_position)
    ctx["ok"] = ok
    _, ctx["invoices"] = _list("Loading invoices", ss.service.list_outstanding_invoices)
    _, ctx["docs"] = _list("Loading documents", ss.service.list_documents)
    _, ctx["ledger"] = _list("Loading ledger", ss.service.get_ledger)
    if has_audit():
        _, audit = _list("Loading audit events", ss.service.audit_events)
        ctx["audit"] = clean(audit)
    if has_treasury():
        _, ctx["findings"] = _list("Loading document findings", ss.service.document_findings)
    if ss.workflow is not None:
        _, workflows = _list("Loading workflows", ss.workflow.list_workflows)
        ctx["workflows"] = sorted(clean(workflows), key=lambda w: (w.get("created_ts") or "", w.get("workflow_id") or ""))
        _, events = _list("Loading events", ss.workflow.list_events)
        ctx["events"] = clean(events)
    return ctx


def _list(label: str, fn):
    ok, value = legacy.call(label, fn)
    return ok, (value if ok and value is not None else [])


def selected_workflow(ctx: dict) -> dict | None:
    workflows = ctx["workflows"]
    by_id = {w["workflow_id"]: w for w in workflows}
    chosen = by_id.get(ss.get("sel_wf"))
    if chosen:
        return chosen
    active = [w for w in workflows if w.get("state") in ATTENTION_STATES]
    pick = (active or workflows or [None])[-1]
    ss.sel_wf = pick["workflow_id"] if pick else None
    return pick


def on_pick() -> None:
    ss.sel_wf = ss.wf_picker


def workflow_picker(ctx: dict) -> dict:
    """Select which workflow the page shows; the choice survives page changes (plain session variable)."""
    workflows = ctx["workflows"]
    wf = selected_workflow(ctx)
    ids = [w["workflow_id"] for w in reversed(workflows)]
    labels = {w["workflow_id"]: f"{EVENT_TITLES.get(w.get('event_type'), w.get('event_type'))} · "
                                f"{state_label(w.get('state'))} · {w['workflow_id'][:8]}" for w in workflows}
    st.selectbox("Workflow", ids, index=ids.index(wf["workflow_id"]), key="wf_picker", on_change=on_pick,
                 format_func=lambda i: labels[i])
    return next(w for w in workflows if w["workflow_id"] == ss.wf_picker)


def agent_label(wf: dict) -> tuple[str, str]:
    """(pill kind, honest label) for what actually ran."""
    mode = wf.get("agent_mode")
    if wf.get("llm_requested") and mode != "llm":
        reason = wf.get("fallback_reason") or "no reason was reported"
        return "bad", f"Live LLM requested, ran offline replay: {reason}"
    if mode == "llm":
        return "live", "Live LLM"
    if mode == "replay":
        return "replay", "Offline replay (deterministic parsing, no LLM)"
    return "neutral", "Agent not run yet"


def workspace_banner(ctx: dict) -> None:
    latest = next((w for w in reversed(ctx["workflows"]) if w.get("agent_mode") or w.get("llm_requested")), None)
    if latest:
        kind, label = agent_label(latest)
        if kind == "bad":
            theme.banner("fallback", "Live LLM requested but fell back to Offline Replay", f": {label.split(': ', 1)[-1]}")
        elif kind == "live":
            theme.banner("llm", "LIVE LLM", " The last investigation used the language model through read-only tools. "
                         "It only proposes requirements; the engine decides every amount.")
        else:
            theme.banner("replay", "OFFLINE REPLAY", " The last investigation used deterministic parsing, not an LLM. "
                         "It still calls the read-only tools and records a real trace.")
    elif legacy.live_ready():
        theme.banner("llm", "LIVE LLM requested", " The next investigation will use your OpenAI key; if the call fails it "
                     "falls back to offline replay and says so.")
    else:
        theme.banner("replay", "OFFLINE REPLAY", " No LLM key is active. Investigations use deterministic parsing and still "
                     "record real tool calls.")


def plan_details(ctx: dict, wf: dict | None) -> dict | None:
    """Plan facts for a workflow, taken from the recorded ``plan_created`` event (never recomputed here)."""
    event = latest_plan_event(ctx["audit"], (wf or {}).get("plan_id"))
    return event


def vendor_of(ctx: dict, invoice_id: str) -> str:
    return next((i["vendor"] for i in ctx["invoices"] if i["id"] == invoice_id), "")


def approval_valid(wf: dict) -> bool:
    if not wf.get("approval"):
        return False
    if has_treasury() and wf.get("plan_id"):
        try:
            return bool(ss.service.is_approval_valid(wf["plan_id"]))
        except Exception:  # noqa: BLE001
            return False
    return True


# --- Overview ----------------------------------------------------------------------
def allocation(pos: dict) -> None:
    cash = max(0, int(pos["cash_cents"]))
    segments = [("Reserve", max(0, int(pos["reserve_cents"])), "#245b48"),
                ("Obligations", max(0, int(pos["upcoming_obligation_cents"])), "#b9a47d"),
                ("Spendable", max(0, int(pos["spendable_cents"])), "#9ab8aa")]
    remaining, bars, legend = cash, [], []
    for label, amount, color in segments:
        visible = min(remaining, amount)
        remaining -= visible
        width = 100 * visible / cash if cash else 0
        bars.append(f'<span style="width:{width:.6f}%;background:{color}"></span>')
        legend.append(f'<span><i class="cp-dot" style="background:{color}"></i>{label} {escape(dollars(amount))}</span>')
    st.markdown('<div class="cp-allocation">' + "".join(bars) + '</div><div class="cp-legend">' + "".join(legend) + "</div>",
                unsafe_allow_html=True)


def recommendation_for(ctx: dict, wf: dict | None) -> list[str]:
    """Plain-language recommendation built only from the workflow view and its recorded plan."""
    if not wf:
        return []
    summary = wf.get("plan_summary") or {}
    lines = []
    paying = summary.get("payments") or []
    if wf.get("state") in ("awaiting_authorization", "executing", "reconciling", "completed") and (paying or summary):
        if paying:
            lines.append(f"Pay {', '.join(paying)} ({dollars(summary.get('total_cents'))}) now.")
        else:
            lines.append("No invoice can be paid safely right now.")
        details = plan_details(ctx, wf)
        reasons = {d["invoice_id"]: d["reason"] for d in ((details or {}).get("outputs") or {}).get("deferred", [])}
        for invoice_id in summary.get("deferred") or []:
            lines.append(f"Defer {invoice_id}: {reasons.get(invoice_id, 'see the plan for the reason')}")
    for item in wf.get("needs_review") or []:
        lines.append(f"Review {item.get('invoice_id')}: {item.get('reason') or item.get('code')}")
    return lines


def attention_items(ctx: dict) -> list[tuple[str, str, str, str | None]]:
    """(kind, text, page, workflow_id) for everything that needs a human, each backed by a record."""
    items = []
    for wf in ctx["workflows"]:
        state = wf.get("state")
        title = EVENT_TITLES.get(wf.get("event_type"), str(wf.get("event_type")))
        if state == "awaiting_authorization":
            total = (wf.get("plan_summary") or {}).get("total_cents")
            if wf.get("approval") and not approval_valid(wf):
                items.append(("bad", f"{title}: approval was invalidated; the plan must be reviewed again.", "Payments", wf["workflow_id"]))
            elif wf.get("approval"):
                items.append(("ok", f"{title}: approved, ready to execute ({dollars(total)}).", "Payments", wf["workflow_id"]))
            else:
                items.append(("warn", f"{title}: plan of {dollars(total)} awaits your approval.", "Payments", wf["workflow_id"]))
        elif state == "needs_review":
            why = "; ".join(str(r) for r in (wf.get("reasons") or [])) or "evidence needs human review"
            items.append(("warn", f"{title}: needs review ({why}).", "Agent Activity", wf["workflow_id"]))
        elif state == "failed":
            err = (wf.get("error") or {}).get("message") or "see the workflow timeline"
            items.append(("bad", f"{title}: failed ({err}).", "Agent Activity", wf["workflow_id"]))
    unverified = [d for d in ctx["docs"] if d.get("trust") != "verified"]
    if unverified:
        items.append(("neutral", f"{len(unverified)} document(s) are unverified; their claims are ignored.", "Documents", None))
    blocking = [f for f in ctx["findings"] if f.get("severity") == "blocking"]
    if blocking:
        items.append(("bad", f"{len(blocking)} blocking evidence finding(s): invoices are held for review.", "Documents", None))
    pos = ctx.get("pos") or {}
    if pos and pos.get("cash_cents", 0) < pos.get("reserve_cents", 0) + pos.get("upcoming_obligation_cents", 0):
        items.append(("bad", "Cash is below protected reserve and obligations.", "Overview", None))
    return items


def overview(ctx: dict) -> None:
    heading("Treasury / Overview", "Your financial position", "A decision-focused view of liquidity and upcoming payment actions.")
    pos = ctx.get("pos")
    if not ctx["ok"] or not pos:
        return
    outstanding = sum(i["face_cents"] for i in ctx["invoices"])
    cols = st.columns(4)
    cols[0].metric("Cash balance", dollars(pos["cash_cents"]))
    cols[1].metric("Available to pay", dollars(pos["spendable_cents"]))
    cols[2].metric("Outstanding invoices", dollars(outstanding))
    cols[3].metric("Protected cash", dollars(pos["reserve_cents"] + pos["upcoming_obligation_cents"]))
    left, right = st.columns([3, 2], gap="large")
    wf = selected_workflow(ctx)
    with left:
        with st.container(border=True):
            st.subheader("Cash allocation")
            allocation(pos)
            st.caption(f"As of {pos['as_of']} · Synthetic workspace")
        with st.container(border=True):
            st.subheader("Recommendation")
            if ss.workflow is None:
                workflow_unavailable()
            elif not wf:
                st.markdown("No recommendation yet. Recommendations are generated automatically when a business event is processed.")
                st.button("Submit a business event", on_click=goto, args=("Agent Activity",), type="primary", key="ws_to_events")
            else:
                st.caption(f"From {EVENT_TITLES.get(wf.get('event_type'), wf.get('event_type'))} · {state_label(wf.get('state'))}")
                lines = recommendation_for(ctx, wf)
                if lines:
                    for line in lines:
                        st.markdown(f"- {line}")
                else:
                    st.markdown(f"Workflow is {state_label(wf.get('state')).lower()}; no payment recommendation is available yet.")
                st.button("Open payment decision", on_click=goto, args=("Payments", wf["workflow_id"]), key="ws_to_payments")
    with right:
        with st.container(border=True):
            st.subheader("Needs your attention")
            items = attention_items(ctx)
            if not items:
                st.markdown("Nothing needs attention.")
            for n, (kind, text, page, workflow_id) in enumerate(items):
                st.markdown(theme.pill(kind, {"ok": "Ready", "warn": "Action", "bad": "Problem", "neutral": "Info"}[kind]),
                            unsafe_allow_html=True)
                st.markdown(text)
                if workflow_id and page != "Overview":
                    st.button(f"Open {page}", on_click=goto, args=(page, workflow_id), key=f"ws_attn_{n}")
    st.subheader("Outstanding invoices")
    if ctx["invoices"]:
        summary = (wf or {}).get("plan_summary") or {}
        pay, defer = set(summary.get("payments") or []), set(summary.get("deferred") or [])
        review = {r.get("invoice_id") for r in (wf or {}).get("needs_review") or []}
        rows = []
        for invoice in ctx["invoices"]:
            iid = invoice["id"]
            action = ("Needs review" if iid in review else "Pay now" if iid in pay else "Deferred" if iid in defer
                      else "Not planned")
            rows.append({"Invoice": iid, "Vendor": invoice["vendor"], "Amount": dollars(invoice["face_cents"]), "Recommendation": action})
        st.dataframe(pd.DataFrame(rows), hide_index=True)
    else:
        st.info("No outstanding invoices.")


# --- Payments ----------------------------------------------------------------------
def wcall(label: str, fn, *args):
    """Call the workflow engine; rejections (``code: message``) become readable messages, never tracebacks."""
    try:
        return True, fn(*args)
    except ValidationError as exc:
        legacy.notify("error", friendly_workflow_error(label, str(exc)))
    except Exception as exc:  # noqa: BLE001 - UI boundary
        legacy.notify("error", f"{label} failed: {type(exc).__name__}: {exc}")
    return False, None


def on_approve(workflow_id: str) -> None:
    ok, view = wcall("Approval", ss.workflow.approve, workflow_id, ss.identity)
    if ok:
        approval = (view or {}).get("approval") or {}
        legacy.notify("info", f"Approved by {approval.get('approver', ss.identity)}. The exact plan can now be executed.")


def on_reject(workflow_id: str) -> None:
    ok, _ = wcall("Rejection", ss.workflow.reject, workflow_id, ss.identity, "Rejected in the treasury workspace")
    if ok:
        legacy.notify("info", "Plan rejected. No payment was made.")


def on_execute(workflow_id: str) -> None:
    ok, result = wcall("Execution", ss.workflow.execute, workflow_id)
    if not ok:
        return
    ok, view = wcall("Reloading the workflow", ss.workflow.get_workflow, workflow_id)
    if not ok:
        return
    if (result or {}).get("replayed"):
        legacy.notify("info", "This workflow was already executed; the recorded result was returned and nothing was paid twice.")
    if view.get("state") == "completed":
        audit_id = ((view.get("history") or [{}])[-1] or {}).get("audit_event_id")
        legacy.notify("success", f"Workflow completed (audit record {str(audit_id)[:8] if audit_id else 'n/a'}). "
                                 "Sandbox payments are in the ledger.")
    else:
        err = (view.get("error") or {}).get("message") or f"state is {state_label(view.get('state'))}"
        legacy.notify("error", f"Execution did not complete: {err}")


def payments(ctx: dict) -> None:
    heading("Treasury / Payments", "Payment decisions",
            "Review the optimizer's recorded plan, approve that exact plan, and execute in the sandbox.")
    if ss.workflow is None:
        workflow_unavailable()
        return
    workflows = ctx["workflows"]
    if not workflows:
        st.info("No payment workflows yet. Submit a business event and CashPilot will investigate, plan and ask for approval.")
        st.button("Submit a business event", on_click=goto, args=("Agent Activity",), type="primary", key="ws_pay_events")
        return
    wf = workflow_picker(ctx)
    wid, plan_id, state = wf["workflow_id"], wf.get("plan_id"), wf.get("state")

    top = st.columns([2, 3])
    with top[0]:
        pill(state_kind(state), state_label(state))
    with top[1]:
        kind, label = agent_label(wf)
        pill(kind, label)
    if wf.get("superseded_by"):
        st.warning(f"This workflow was superseded by a newer event (workflow {str(wf['superseded_by'])[:8]}). "
                   "Its plan can no longer be executed.")
        st.button("Open the current workflow", on_click=goto, args=("Payments", wf["superseded_by"]), key="ws_open_current")
    invalidations = [e for e in ctx["audit"] if e.get("event_type") == "approval_invalidated" and plan_id and e.get("plan_id") == plan_id]
    if invalidations and state != "completed":
        reason = (invalidations[-1].get("outputs") or {}).get("reason") or (invalidations[-1].get("inputs") or {}).get("reason") or "inputs changed"
        st.warning(f"The approval for this plan was invalidated ({reason}). Inputs changed after approval, so the plan must be "
                   "regenerated and approved again.")
    if wf.get("error"):
        st.error(f"{wf['error'].get('code', 'error')}: {wf['error'].get('message', '')}")

    details = plan_details(ctx, wf)
    if not plan_id or not details:
        if state in ("needs_review",):
            st.warning("No plan was produced: " + ("; ".join(str(r) for r in wf.get("reasons") or []) or "evidence needs review"))
        else:
            st.info("This workflow has no plan yet." if not plan_id else "The recorded plan could not be loaded from the audit trail.")
        review_panel(wf)
        return

    out = details.get("outputs") or {}
    cols = st.columns(3)
    cols[0].metric("Total to pay", dollars(out.get("total_cents")))
    cols[1].metric("Cash after", dollars(out.get("cash_after_cents")))
    cols[2].metric("Estimated avoided cost", dollars(out.get("estimated_avoided_cost_cents")))

    left, right = st.columns(2, gap="large")
    refs = {r.get("document_id"): r for r in details.get("evidence_refs") or []}
    with left:
        st.subheader("Pay now")
        selected = out.get("selected") or []
        if not selected:
            st.caption("Nothing is recommended for payment.")
        for p in selected:
            with st.container(border=True):
                face = (p.get("amount_cents") or 0) + (p.get("discount_cents") or 0)
                st.markdown(f"**{escape(p['invoice_id'])}** · {escape(vendor_of(ctx, p['invoice_id']))}", unsafe_allow_html=True)
                st.markdown(f"{dollars(face)} face − {dollars(p.get('discount_cents'))} discount = **{dollars(p.get('amount_cents'))}**")
                st.caption(f"Avoids {dollars(p.get('avoided_cost_cents'))} · source trust: {p.get('trust', 'unknown')}")
    with right:
        st.subheader("Deferred")
        held = {str(r.get("invoice_id")) for r in (out.get("needs_review") or wf.get("needs_review") or [])}
        deferred = [d for d in out.get("deferred") or [] if d.get("invoice_id") not in held]
        if not deferred:
            st.caption("Nothing deferred.")
        for d in deferred:
            with st.container(border=True):
                st.markdown(f"**{escape(d['invoice_id'])}** · {escape(vendor_of(ctx, d['invoice_id']))}", unsafe_allow_html=True)
                st.markdown(d.get("reason", ""))
        review = out.get("needs_review") or wf.get("needs_review") or []
        if review:
            st.subheader("Needs review")
            for item in review:
                with st.container(border=True):
                    st.markdown(f"**{escape(str(item.get('invoice_id')))}** · {escape(str(item.get('code', '')))}", unsafe_allow_html=True)
                    st.markdown(str(item.get("reason", "")))
                    st.caption("Held out of the plan: never paid and never guessed.")

    with st.expander("Evidence behind the payments"):
        for p in out.get("selected") or []:
            ref = next((r for r in details.get("evidence_refs") or [] if p["invoice_id"] in str(r.get("excerpt", ""))), None)
            if ref:
                st.text(f"{p['invoice_id']} · {ref.get('document_id')} (sha256 {str(ref.get('sha256'))[:12]})")
                st.code(str(ref.get("excerpt", "")), language=None)
    if has_treasury() or has_audit():
        explanation = None
        try:
            explanation = clean(ss.service.explain_plan(plan_id))
        except Exception:  # noqa: BLE001 - stale or unknown plans simply have no explanation
            explanation = None
        if explanation:
            with st.container(border=True):
                st.markdown("**Generated explanation (not a recorded event)**")
                st.text(explanation.get("summary", ""))
    checks = (details.get("validation") or {}).get("checks") or []
    if checks:
        with st.expander("Policy checks recorded for this plan"):
            st.dataframe(pd.DataFrame([{"Check": c.get("name"), "Passed": "yes" if c.get("passed") else "NO", "Detail": c.get("detail")}
                                       for c in checks]), hide_index=True)

    st.subheader("Authorization")
    with st.container(border=True):
        st.markdown("Approving authorizes exactly this plan:")
        st.code(plan_id, language=None)
        fingerprint = out.get("fingerprint") or details.get("fingerprint")
        if not fingerprint and has_treasury() and state == "awaiting_authorization":
            try:
                fingerprint = ss.service.state_fingerprint()
            except Exception:  # noqa: BLE001
                fingerprint = None
        if fingerprint:
            st.caption(f"Current state fingerprint {str(fingerprint)[:16]}: this approval stays valid only while the books, "
                       "documents and policy it was computed from are unchanged.")
        approval = wf.get("approval")
        valid = approval_valid(wf)
        if approval and (valid or state == "completed"):
            st.markdown(f"**Approved by** `{approval.get('approver')}` **at** {approval.get('ts')}")
            if state == "completed":
                st.caption("This plan was executed in the sandbox; the approval is consumed.")
        elif approval:
            st.error("A previous approval exists but is no longer valid. Execution is blocked.")
        else:
            st.caption("Not approved yet. Execution is blocked until you approve this exact plan.")
        awaiting = state == "awaiting_authorization"
        c1, c2, c3 = st.columns(3)
        c1.button("Approve this plan", key="ws_approve", on_click=on_approve, args=(wid,), type="primary",
                  disabled=not awaiting or bool(approval and valid))
        c2.button("Reject", key="ws_reject", on_click=on_reject, args=(wid,), disabled=not awaiting)
        c3.button("Execute (sandbox)", key="ws_execute", on_click=on_execute, args=(wid,), type="primary",
                  disabled=not (awaiting and approval and valid))
        st.caption(f"Identity for this session: {ss.identity} (demo identity, not authentication). Execution requires "
                   "explicit approval; there is no automatic execution.")
    review_panel(wf)
    with st.container(border=True):
        if state == "awaiting_authorization":
            cashflow_panel.render(ss.service, wf, details, ss.setdefault("cashflow_cache", {}))
        else:
            st.subheader("Seven-day cash-flow outlook")
            st.caption("The advisory outlook is shown only for a plan that is still awaiting a decision. This workflow is "
                       f"{state_label(state).lower()}, and the books have moved on since its plan was made.")
    with st.expander("Payment ledger"):
        if ctx["ledger"]:
            st.dataframe(pd.DataFrame(legacy.ledger_rows(ctx["ledger"])), hide_index=True)
        else:
            st.caption("No sandbox payments yet.")


# --- Agent Activity ------------------------------------------------------------------
def default_values(event_type: str, ctx: dict) -> dict:
    return {
        "invoice_received": {"invoice_id": "", "vendor": "", "amount": "0.00", "attach": False, "document_id": "", "document_text": "",
                             "verified": False},
        "customer_payment_received": {"amount": "0.00", "reference": ""},
        "obligation_detected": {"amount": "0.00", "label": ""},
        "contract_updated": {"document_id": "", "text": ""},
        "evidence_conflict_detected": {"document_id": "", "text": "", "verified": False},
        "policy_changed": {"set_reserve": False, "min_reserve": "0.00", "set_max": False, "max_single": "0.00"},
        "payment_execution_failed": {"workflow_id": "", "reason": ""},
    }[event_type]


def presets(event_type: str, ctx: dict) -> dict[str, dict]:
    """Sample inputs only (not results). Dates derive from the books' as-of date."""
    as_of = date.fromisoformat((ctx.get("pos") or {}).get("as_of", date.today().isoformat()))
    due = (as_of + timedelta(days=10)).isoformat()
    if event_type == "invoice_received":
        return {
            "Facilities invoice with an unverified document": {
                "invoice_id": "FAC-001", "vendor": "Facilities contractor", "amount": "1200.00", "attach": True,
                "document_id": "facilities_notice.md", "verified": False,
                "document_text": f"Invoice FAC-001 is due {due}. Late payment incurs a $120 fee."},
            "Invoice without any document (missing evidence)": {
                "invoice_id": "MISC-001", "vendor": "Unknown vendor", "amount": "800.00", "attach": False,
                "document_id": "", "document_text": "", "verified": False},
            "Duplicate of an existing invoice": {
                "invoice_id": (ctx["invoices"][0]["id"] if ctx["invoices"] else "CLOUD-001"), "vendor": "Duplicate vendor",
                "amount": "100.00", "attach": False, "document_id": "", "document_text": "", "verified": False},
        }
    if event_type == "customer_payment_received":
        return {"Customer receipt": {"amount": "6000.00", "reference": "CUST-RECEIPT-1"}}
    if event_type == "obligation_detected":
        return {"Payroll run": {"amount": "4000.00", "label": "Payroll run"},
                "Large unexpected obligation": {"amount": "20000.00", "label": "Unexpected tax bill"}}
    if event_type == "contract_updated":
        first = (ctx["docs"] or [{"document_id": ""}])[0]["document_id"]
        return {"Append a clarification to the first document": {"document_id": first, "text": "__current__"}}
    if event_type == "evidence_conflict_detected":
        target = (ctx["invoices"] or [{"id": "CLOUD-001"}])[0]["id"]
        return {"Verified-looking notice with a different due date": {
            "document_id": "conflicting_notice.md", "verified": True,
            "text": f"Invoice {target} is due {(as_of + timedelta(days=40)).isoformat()}. Late payment incurs a $55 fee."}}
    if event_type == "policy_changed":
        pol = (ctx.get("pos") or {}).get("reserve_cents", 0)
        return {"Raise the reserve by $1,000": {"set_reserve": True, "min_reserve": f"{(pol + 100_000) / 100:.2f}",
                                                "set_max": False, "max_single": "0.00"}}
    if event_type == "payment_execution_failed":
        last = (ctx["workflows"] or [{"workflow_id": ""}])[-1]["workflow_id"]
        return {"Sandbox transfer rejected": {"workflow_id": last, "reason": "Sandbox transfer rejected by the bank simulator"}}
    return {}


def fkey(event_type: str, field: str) -> str:
    return f"ev_{event_type}_{field}"


def load_preset(event_type: str, name: str, values: dict) -> None:
    current = ""
    if event_type == "contract_updated" and values.get("text") == "__current__":
        try:
            current = ss.service.read_document(values["document_id"])["text"]
        except Exception:  # noqa: BLE001
            current = ""
        values = {**values, "text": current + "\nClarification (synthetic sample): payment terms unchanged."}
    for field, value in values.items():
        ss[fkey(event_type, field)] = value


def build_payload(event_type: str) -> dict:
    """Payload from the form widgets. Raises ValueError with a readable message when the input is invalid."""
    g = lambda f: ss.get(fkey(event_type, f))  # noqa: E731
    if event_type == "invoice_received":
        invoice = {"invoice_id": str(g("invoice_id")).strip(), "vendor": str(g("vendor")).strip(), "face_cents": to_cents(g("amount"))}
        if not invoice["invoice_id"] or not invoice["vendor"] or invoice["face_cents"] <= 0:
            raise ValueError("invoice id, vendor and a positive amount are required")
        document = None
        if g("attach"):
            document = {"document_id": str(g("document_id")).strip(), "text": str(g("document_text")), "trust": "verified" if g("verified") else "unverified"}
            if not document["document_id"] or not document["text"].strip():
                raise ValueError("attached documents need an id and text")
        return {**invoice, "document": document}
    if event_type == "customer_payment_received":
        amount = to_cents(g("amount"))
        if amount <= 0:
            raise ValueError("amount must be positive")
        return {"amount_cents": amount, "reference": str(g("reference")).strip()}
    if event_type == "obligation_detected":
        amount = to_cents(g("amount"))
        if amount <= 0:
            raise ValueError("amount must be positive")
        return {"amount_cents": amount, "label": str(g("label")).strip()}
    if event_type == "contract_updated":
        if not str(g("document_id")).strip() or not str(g("text")).strip():
            raise ValueError("choose a document and enter its new text")
        return {"document_id": str(g("document_id")).strip(), "text": str(g("text"))}
    if event_type == "evidence_conflict_detected":
        if not str(g("document_id")).strip() or not str(g("text")).strip():
            raise ValueError("a document id and text are required")
        return {"document_id": str(g("document_id")).strip(), "text": str(g("text")), "trust": "verified" if g("verified") else "unverified"}
    if event_type == "policy_changed":
        payload = {}
        if g("set_reserve"):
            payload["min_reserve_cents"] = to_cents(g("min_reserve"))
        if g("set_max"):
            payload["max_single_payment_cents"] = to_cents(g("max_single"))
        if not payload:
            raise ValueError("tick at least one policy value to change")
        return payload
    if event_type == "payment_execution_failed":
        if not str(g("workflow_id")).strip():
            raise ValueError("choose the workflow whose execution failed")
        return {"workflow_id": str(g("workflow_id")), "reason": str(g("reason")).strip() or "unspecified"}
    raise ValueError("unknown event type")


def submit_event(event_type: str, payload: dict) -> None:
    """Submit one business event and process it. Feedback comes from the workflow's own records."""
    if ss.workflow is None:
        return
    ensure_agent()
    ok, receipt = wcall("Submitting the event", lambda: ss.workflow.submit_event(event_type, payload, source=ss.identity))
    if not ok:
        return
    ss.last_event_result = clean({"event_type": event_type, **(receipt or {})})
    if (receipt or {}).get("duplicate"):
        legacy.notify("warning", f"Duplicate event: this exact event was already received (event {str(receipt.get('event_id'))[:8]}, "
                                 f"status {receipt.get('status')}). It was recorded as a duplicate and no new workflow was created.")
        return
    if (receipt or {}).get("status") == "rejected":
        legacy.notify("error", f"The event was rejected and stored as rejected: {receipt.get('reason') or 'invalid event'}.")
        return
    ok, handled = wcall("Processing the event", ss.workflow.process_pending)
    if not ok:
        return
    record = next((e for e in clean(handled) or [] if e.get("event_id") == receipt.get("event_id")), None)
    if record is None:
        legacy.notify("warning", "The event was submitted but no processing record was returned.")
        return
    wf = record.get("workflow")
    if wf:
        ss.sel_wf = wf["workflow_id"]
        ss.pop("wf_picker", None)
    if record.get("status") == "rejected":
        legacy.notify("error", f"The event was rejected: {record.get('reason') or 'invalid event'}. No workflow was created.")
    else:
        state = state_label(wf.get("state")) if wf else "no workflow"
        legacy.notify("success", f"Event processed (record {str(record.get('event_id'))[:8]}): workflow {state.lower()}.")


def on_submit(event_type: str) -> None:
    try:
        payload = build_payload(event_type)
    except ValueError as exc:
        legacy.notify("error", f"Cannot submit: {exc}.")
        return
    submit_event(event_type, payload)


def on_preset(event_type: str, ctx_presets: dict) -> None:
    name = ss.get(f"preset_{event_type}")
    if name in ctx_presets:
        load_preset(event_type, name, ctx_presets[name])


def event_form(ctx: dict) -> None:
    with st.container(border=True):
        st.subheader("Submit a business event")
        st.caption("Events are the input to CashPilot. Each one is validated, recorded, investigated by the agent and, if "
                   "appropriate, turned into a plan that waits for your approval. Nothing is paid automatically.")
        event_type = st.selectbox("Event type", EVENT_TYPES, key="event_type", format_func=lambda t: EVENT_TITLES[t])
        for field, default in default_values(event_type, ctx).items():
            ss.setdefault(fkey(event_type, field), default)
        available = presets(event_type, ctx)
        if available:
            c1, c2 = st.columns([3, 1])
            c1.selectbox("Sample", list(available), key=f"preset_{event_type}")
            c2.write("")
            c2.button("Load sample", key="ws_load_preset", on_click=on_preset, args=(event_type, available))
        k = lambda f: fkey(event_type, f)  # noqa: E731
        doc_ids = [d["document_id"] for d in ctx["docs"]]
        if event_type == "invoice_received":
            a, b, c = st.columns(3)
            a.text_input("Invoice id", key=k("invoice_id"))
            b.text_input("Vendor", key=k("vendor"))
            c.text_input("Amount (USD)", key=k("amount"))
            st.checkbox("Attach a vendor document", key=k("attach"))
            if ss.get(k("attach")):
                st.text_input("Document id (e.g. vendor_notice.md)", key=k("document_id"))
                st.text_area("Document text", key=k("document_text"), height=110)
                st.checkbox("Register as verified source — simulates a reviewed registry change; demo only", key=k("verified"),
                        help="Off by default: the document stays unverified and the engine ignores its claims.")
        elif event_type == "customer_payment_received":
            a, b = st.columns(2)
            a.text_input("Amount (USD)", key=k("amount"))
            b.text_input("Reference", key=k("reference"))
        elif event_type == "obligation_detected":
            a, b = st.columns(2)
            a.text_input("Amount (USD)", key=k("amount"))
            b.text_input("Label", key=k("label"))
        elif event_type == "contract_updated":
            options = doc_ids or [""]
            if ss.get(k("document_id")) not in options:
                ss[k("document_id")] = options[0]
            st.selectbox("Document", options, key=k("document_id"))
            st.text_area("New document text", key=k("text"), height=130)
        elif event_type == "evidence_conflict_detected":
            st.text_input("Document id", key=k("document_id"))
            st.text_area("Document text", key=k("text"), height=110)
            st.checkbox("Register as verified source — simulates a reviewed registry change; demo only", key=k("verified"),
                        help="Off by default: the document stays unverified and the engine ignores its claims.")
        elif event_type == "policy_changed":
            st.checkbox("Change minimum reserve", key=k("set_reserve"))
            st.text_input("New minimum reserve (USD)", key=k("min_reserve"))
            st.checkbox("Change single-payment limit", key=k("set_max"))
            st.text_input("New single-payment limit (USD)", key=k("max_single"))
        elif event_type == "payment_execution_failed":
            options = [w["workflow_id"] for w in ctx["workflows"]] or [""]
            if ss.get(k("workflow_id")) not in options:
                ss[k("workflow_id")] = options[-1]
            st.selectbox("Workflow", options, key=k("workflow_id"))
            st.text_input("Reason", key=k("reason"))
        st.button("Submit event", key="ws_submit_event", type="primary", on_click=on_submit, args=(event_type,),
                  disabled=ss.workflow is None)
        st.caption("Submitting the same event twice is detected and not processed twice.")


def exceptions_panel(ctx: dict) -> None:
    st.subheader("Exceptions and recovery")
    problem = [w for w in ctx["workflows"] if w.get("state") in ("failed", "needs_review")]
    if not problem:
        st.caption("No failed or review-pending workflows.")
        return
    for wf in problem:
        with st.container(border=True):
            pill(state_kind(wf["state"]), state_label(wf["state"]))
            st.markdown(f"**{EVENT_TITLES.get(wf.get('event_type'), wf.get('event_type'))}** · workflow `{wf['workflow_id'][:8]}`")
            for r in wf.get("reasons") or []:
                st.markdown(f"- {r}")
            if wf.get("error"):
                st.error(f"{wf['error'].get('code')}: {wf['error'].get('message')}")
            review_panel(wf)


def on_retry(workflow_id: str) -> None:
    ensure_agent()
    ok, view = wcall("Retry", ss.workflow.retry, workflow_id)
    if ok:
        legacy.notify("info", f"Retry finished; the workflow is now {state_label((view or {}).get('state'))}.")


def on_resolve(workflow_id: str) -> None:
    action = ss.get(f"resolve_{workflow_id}")
    ok, view = wcall("Review resolution", ss.workflow.resolve_review, workflow_id, ss.identity, action)
    if not ok:
        return
    state = (view or {}).get("state")
    if state == "needs_review":
        why = "; ".join(str(r) for r in (view or {}).get("reasons") or []) or "no reason reported"
        legacy.notify("warning", f"Review action recorded ({action}), but the workflow still needs review: {why}.")
    else:
        legacy.notify("info", f"Review resolved ({action}); the workflow is now {state_label(state)}.")


def review_panel(wf: dict) -> None:
    wid = wf["workflow_id"]
    if wf.get("state") == "failed":
        st.button("Retry", key=f"ws_retry_{wid}", on_click=on_retry, args=(wid,))
    if wf.get("state") == "needs_review":
        for item in wf.get("needs_review") or []:
            st.markdown(f"- **{item.get('invoice_id')}** · {item.get('code')}: {item.get('reason')}")
        st.radio("Resolution", ("proceed_excluding", "dismiss"), key=f"resolve_{wid}", horizontal=True,
                 format_func=lambda a: {"proceed_excluding": "Proceed, excluding the held invoices", "dismiss": "Dismiss this review"}[a])
        st.button("Resolve review", key=f"ws_resolve_{wid}", on_click=on_resolve, args=(wid,))


def activity(ctx: dict) -> None:
    heading("Intelligence / Activity", "Agent operations",
            "Submit business events, follow each workflow's state changes, and handle exceptions.")
    if ss.workflow is None:
        workflow_unavailable()
        return
    event_form(ctx)
    result = ss.get("last_event_result")
    if result:
        with st.expander("Last submission receipt"):
            st.json(result, expanded=False)
    st.subheader("Event timeline")
    if ctx["events"]:
        rows = [{"When": e.get("received_ts") or e.get("ts"), "Event": EVENT_TITLES.get(e.get("event_type"), e.get("event_type")),
                 "Status": e.get("status"), "Source": e.get("source"), "Workflow": str(e.get("workflow_id") or "")[:8],
                 "Reason": e.get("reason") or "", "Event id": str(e.get("event_id"))[:8]} for e in ctx["events"]]
        st.dataframe(pd.DataFrame(rows), hide_index=True)
        dup = [e for e in ctx["audit"] if e.get("event_type") == "workflow_event_duplicate"]
        if dup:
            st.caption(f"{len(dup)} duplicate submission(s) were detected and recorded; none created a workflow.")
    else:
        st.caption("No events yet.")
    st.subheader("Workflows")
    if not ctx["workflows"]:
        st.caption("No workflows yet.")
        return
    wf = workflow_picker(ctx)
    top = st.columns([1, 3])
    with top[0]:
        pill(state_kind(wf.get("state")), state_label(wf.get("state")))
    with top[1]:
        kind, label = agent_label(wf)
        pill(kind, label)
    st.markdown("**State timeline**")
    history = wf.get("history") or []
    if history:
        st.dataframe(pd.DataFrame([{"When": h.get("ts"), "From": state_label(h.get("from")) if h.get("from") else "-",
                                    "To": state_label(h.get("to")), "Reason": h.get("reason") or "",
                                    "Audit record": str(h.get("audit_event_id") or "")[:8]} for h in history]), hide_index=True)
    else:
        st.caption("No transitions recorded.")
    run_events = [e for e in ctx["audit"] if wf.get("run_id") and e.get("run_id") == wf["run_id"]]
    warnings = [w for e in run_events if e.get("event_type") == "agent_completed"
                for w in ((e.get("outputs") or {}).get("warnings") or [])]
    for w in warnings:
        st.warning(str(w))
    with st.expander("Technical details: recorded tool calls"):
        calls = [e for e in run_events if e.get("event_type") in ("tool_call", "tool_error")]
        if calls:
            st.dataframe(pd.DataFrame([{"Seq": e.get("seq"), "Tool": e.get("tool"), "Status": e.get("status"),
                                        "Record": str(e.get("record_hash"))[:12]} for e in calls]), hide_index=True)
        else:
            st.caption("No tool calls recorded for this workflow.")
    exceptions_panel(ctx)


# --- Trust Center --------------------------------------------------------------------
def on_replay(plan_id: str) -> None:
    ok, result = legacy.call("Decision replay", ss.service.replay_decision, plan_id)
    ss.replay_result = clean(result) if ok else None
    ss.replay_plan = plan_id if ok else None


def run_eval(mode: str) -> None:
    """Invoke the real harness (it alone writes eval_results/<mode>.json). Blocks this session: engine ~30 s, replay ~100 s."""
    runner = wiring.eval_runner()
    if runner is None:
        st.warning("The evaluation harness is not available in this build.")
        return
    duration = {"engine": "about 30 seconds", "replay": "about 1.5 to 2 minutes", "live": "several minutes and uses your key"}[mode]
    with st.spinner(f"Running the {mode} evaluation. It executes the real engine, workflow and validators and takes {duration} "
                    "(measured on this machine); this session waits until it finishes."):
        try:
            if mode == "live":
                result = runner(mode, api_key=legacy.current_key(), model=ss.get("ai_model"), out_dir=str(eval_dir()))
            else:
                result = runner(mode, out_dir=str(eval_dir()))
        except Exception as exc:  # noqa: BLE001 - UI boundary; never echo a key
            st.error(legacy.safe(f"The {mode} evaluation failed to run: {type(exc).__name__}: {exc}"))
            return
    if (result or {}).get("status") == "skipped":
        st.warning(legacy.safe(f"The {mode} evaluation was skipped: {(result or {}).get('reason', 'no reason given')}. Nothing was written."))
    else:
        st.success(f"The {mode} evaluation finished (status: {(result or {}).get('status')}). The results below were read back from its file.")


def evaluation_panel() -> None:
    st.subheader("Evaluation results")
    st.caption("Read from eval_results/*.json, which only the evaluation harness writes. Nothing here is typed in, rounded up or "
               "estimated by the UI; values the harness could not measure say so.")
    runner = wiring.eval_runner()
    tabs = st.tabs([m.capitalize() for m in EVAL_MODES])
    for tab, mode in zip(tabs, EVAL_MODES):
        with tab:
            live_blocked = mode == "live" and not legacy.live_ready()
            disabled = runner is None or live_blocked
            help_text = "Needs an OpenAI key and the acknowledgement in the sidebar." if live_blocked else None
            if st.button(f"Run {mode} evaluation", key=f"ws_eval_{mode}", disabled=disabled, help=help_text):
                run_eval(mode)
            if runner is None:
                st.caption("The evaluation harness (cashpilot.evals) is not available in this build.")
            elif live_blocked:
                st.caption("Live evaluation is disabled: it needs your own OpenAI key and the acknowledgement in the sidebar.")
            data = load_eval_results()[mode]
            status = data.get("status")
            if status == "not_run":
                st.markdown(f"**{mode.capitalize()} evaluation: not run yet.** No result file exists, so nothing is shown.")
            elif status == "unreadable":
                st.markdown(f"**{mode.capitalize()} evaluation: the result file is unreadable.**")
            else:
                eval_panel.render_result(mode, data)


def trust(ctx: dict) -> None:
    heading("Governance / Trust", "Trust & verification",
            "Decision passports, audit integrity, policy checks, quarantined claims and evaluation results.")
    docs = ctx["docs"]
    cols = st.columns(4)
    cols[0].metric("Verified sources", sum(d.get("trust") == "verified" for d in docs))
    cols[1].metric("Unverified sources", sum(d.get("trust") != "verified" for d in docs))
    cols[2].metric("Recorded payments", len(ctx["ledger"]))
    cols[3].metric("Audit records", len(ctx["audit"]) if has_audit() else "Unavailable")
    st.caption("Source registry classification is not independent verification of the underlying business facts.")
    if not has_audit():
        info_unavailable("The audit trail", "This backend does not record audit events, so passports, verification and replay "
                         "are unavailable.")
    else:
        st.subheader("Decision passports")
        if not ctx["ledger"]:
            st.caption("No payments yet. A passport exists for every executed sandbox payment.")
        for i, row in enumerate(ctx["ledger"]):
            pid = legacy.payment_id_of(row, i)
            with st.expander(f"Decision passport · {row['invoice_id']} · {dollars(row['amount_cents'])}"):
                ok, passport = legacy.call("Loading the decision passport", ss.service.decision_passport, pid)
                if ok:
                    legacy.render_passport(pid, passport)
        legacy.render_audit()
        policy_and_claims(ctx)
        replay_panel(ctx)
    evaluation_panel()


def policy_and_claims(ctx: dict) -> None:
    st.subheader("Policy checks")
    wf = selected_workflow(ctx)
    event = latest_plan_event(ctx["audit"], (wf or {}).get("plan_id"))
    checks = ((event or {}).get("validation") or {}).get("checks") or []
    if checks:
        st.caption(f"Recorded for plan {str(event.get('plan_id'))[:8]} (policy {event.get('policy_version')}).")
        st.dataframe(pd.DataFrame([{"Check": c.get("name"), "Passed": "yes" if c.get("passed") else "NO", "Detail": c.get("detail")}
                                   for c in checks]), hide_index=True)
    else:
        st.caption("No plan with recorded policy checks is selected.")
    st.subheader("Quarantined and rejected claims")
    claims = [e for e in ctx["audit"] if e.get("event_type") == "claim_decision"
              and (e.get("outputs") or {}).get("decision") in ("quarantined", "rejected")]
    if claims:
        st.dataframe(pd.DataFrame([{"Seq": e.get("seq"), "Invoice": (e.get("inputs") or {}).get("invoice_id"),
                                    "Document": e.get("source_document_id"), "Decision": (e.get("outputs") or {}).get("decision"),
                                    "Why": (e.get("outputs") or {}).get("reason")} for e in claims[-20:]]), hide_index=True)
        theme_note = "Quarantined claims never change a payment."
        st.caption(theme_note)
    else:
        st.caption("No claim was quarantined or rejected at the engine boundary.")
    prefixes = ("Quarantined", "Ignored instruction-like", "Conflict:", "Outdated:", "Missing evidence:", "Unsupported:")
    flagged = [(e.get("seq"), str(w)) for e in ctx["audit"] if e.get("event_type") == "agent_completed"
               for w in ((e.get("outputs") or {}).get("warnings") or []) if str(w).startswith(prefixes)]
    if flagged:
        st.markdown("**Flagged by the agent while reading documents (recorded in the audit trail)**")
        st.dataframe(pd.DataFrame([{"Audit seq": seq, "Kind": next(p.rstrip(":") for p in prefixes if text.startswith(p)),
                                    "Message": text} for seq, text in flagged[-30:]]), hide_index=True)
        st.caption("Unverified claims never change a payment: the engine ignores their terms unless a verified document corroborates them.")
    if ctx["findings"]:
        with st.expander("Document findings that hold or flag invoices"):
            st.dataframe(pd.DataFrame(clean(ctx["findings"])), hide_index=True)


def replay_panel(ctx: dict) -> None:
    st.subheader("Decision replay")
    plans = []
    for e in ctx["audit"]:
        if e.get("event_type") == "plan_created" and e.get("plan_id") and e["plan_id"] not in plans:
            plans.append(e["plan_id"])
    if not has_treasury() or not plans:
        st.caption("Replay recomputes the optimizer from the recorded plan inputs. " +
                   ("It is not available in this build." if not has_treasury() else "No plan has been recorded yet."))
        return
    st.selectbox("Plan", list(reversed(plans)), key="replay_choice", format_func=lambda p: p[:12])
    st.button("Replay this decision", key="ws_replay", on_click=on_replay, args=(ss.replay_choice,))
    result = ss.get("replay_result")
    if result and ss.get("replay_plan") == ss.replay_choice:
        if result.get("matches"):
            st.success("Replay matches: recomputing the optimizer from the recorded inputs gives the same selection and objective.")
        else:
            st.error("Replay does NOT match the recorded decision.")
            for d in result.get("differences") or []:
                st.markdown(f"- {d}")
        a, b = st.columns(2)
        a.markdown("**Recorded**")
        a.json({"selected": result.get("recorded_selected"), "objective": result.get("objective_recorded")}, expanded=False)
        b.markdown("**Recomputed**")
        b.json({"selected": result.get("recomputed_selected"), "objective": result.get("objective_recomputed")}, expanded=False)
        integrity = result.get("integrity")
        if isinstance(integrity, dict):
            st.caption("Audit chain at replay time: " + ("verified" if integrity.get("ok") else
                                                         f"FAILED at record {integrity.get('first_bad_seq')}")
                       + ". Tamper-evident, not tamper-proof.")


# --- Documents -----------------------------------------------------------------------
def documents(ctx: dict) -> None:
    heading("Knowledge / Sources", "Business documents", "Classification, versions, extracted evidence and findings.")
    docs = ctx["docs"]
    if not docs:
        st.info("No documents are available.")
    else:
        st.dataframe(pd.DataFrame([{"Document": d["document_id"], "Classification": d.get("trust", "unverified") if d.get("trust") == "verified" else "unverified",
                                    "Kind": d.get("kind", "-"), "Version": d.get("version", "-"),
                                    "SHA-256": str(d.get("sha256", ""))[:12] or "-", "Title": d.get("title", "")} for d in docs]),
                     hide_index=True)
        if not any("version" in d for d in docs):
            st.caption("This build does not report document versions or hashes.")
        for d in docs:
            with st.expander(f"{d['document_id']}"):
                pill("verified" if d.get("trust") == "verified" else "unverified",
                     "verified" if d.get("trust") == "verified" else "unverified, ignored")
                if has_treasury():
                    ok, versions = legacy.call("Loading versions", ss.service.list_document_versions, d["document_id"])
                    if ok and versions:
                        st.dataframe(pd.DataFrame([{"Version": v.get("version"), "SHA-256": str(v.get("sha256"))[:12],
                                                    "When": v.get("ts"), "Status": v.get("status")} for v in versions]), hide_index=True)
                ok, doc = legacy.call("Reading the document", ss.service.read_document, d["document_id"])
                if ok:
                    st.text(clean(doc)["text"])
    st.subheader("Findings")
    if not has_treasury():
        info_unavailable("Document findings", "The service does not implement the Treasury interface.")
    elif not ctx["findings"]:
        st.success("No evidence findings. Every outstanding invoice has supporting documents with consistent terms.")
    else:
        for f in clean(ctx["findings"]):
            kind = {"blocking": "bad", "warning": "warn", "info": "neutral"}.get(f.get("severity"), "neutral")
            with st.container(border=True):
                pill(kind, f"{f.get('severity')}: {f.get('code')}")
                st.markdown(f"**{f.get('invoice_id') or 'n/a'}** · `{f.get('document_id') or 'n/a'}`")
                st.text(str(f.get("detail", "")))
    st.subheader("Extracted evidence")
    claims = {}
    for e in ctx["audit"]:
        if e.get("event_type") == "claim_decision":
            claims[(e.get("inputs") or {}).get("invoice_id") or e.get("seq")] = e
    if not claims:
        st.caption("No agent investigation has been recorded yet.")
    for invoice_id, e in claims.items():
        out, inp = e.get("outputs") or {}, e.get("inputs") or {}
        with st.container(border=True):
            level = {"accepted": "verified", "quarantined": "unverified", "rejected": "unverified"}.get(out.get("decision"), "neutral")
            st.markdown(f"**{escape(str(invoice_id))}** · `{escape(str(e.get('source_document_id')))}` · "
                        f"{theme.pill(level, str(out.get('decision')))}", unsafe_allow_html=True)
            for ref in e.get("evidence_refs") or []:
                st.code(str(ref.get("excerpt", "")), language=None)
            terms = [f"due {inp.get('due_date')}", f"late fee {dollars(inp.get('late_fee_cents'))}",
                     f"operational loss {dollars(inp.get('operational_loss_cents'))}"]
            if inp.get("discount_percent"):
                terms.append(f"{inp['discount_percent']}% discount by {inp.get('discount_deadline')}")
            st.caption(" · ".join(terms) + f" · {out.get('reason') or ''}")
            codes = [f.get("code") for f in ctx["findings"] if f.get("invoice_id") == invoice_id
                     and f.get("code") in ("conflicting_trusted_documents", "outdated_document")]
            for code in codes:
                pill("bad", code.replace("_", " "))


# --- Settings ------------------------------------------------------------------------
def on_policy(ctx_values: dict) -> None:
    payload = {k: v for k, v in ctx_values.items() if v is not None}
    if not payload:
        legacy.notify("warning", "No policy value was changed.")
        return
    submit_event("policy_changed", payload)


def settings(ctx: dict) -> None:
    heading("Workspace / Configuration", "Settings", "AI credentials, payment policy, authorization and sandbox status.")
    pos = ctx.get("pos") or {}
    ok, policy = legacy.call("Loading payment policy", ss.service.get_payment_policy)
    with st.container(border=True):
        st.subheader("Payment policy")
        if ok:
            c = st.columns(2)
            c[0].metric("Minimum reserve", dollars(pos.get("reserve_cents")))
            c[1].metric("Single-payment limit", dollars(policy.get("max_single_payment_cents")))
            versions = [e.get("policy_version") for e in ctx["audit"] if e.get("policy_version")]
            if versions:
                st.caption(f"Latest recorded policy version: {versions[-1]}")
            with st.expander("Policy rules"):
                for rule in policy.get("rules") or []:
                    st.markdown(f"- {rule}")
            if ss.workflow is None:
                workflow_unavailable()
                st.caption("Policy changes are submitted as policy_changed events, which need the workflow engine.")
            else:
                st.markdown("**Change policy** (submitted as a `policy_changed` event: recorded, then plans are re-evaluated)")
                a, b = st.columns(2)
                new_reserve = a.text_input("Minimum reserve (USD)", value=f"{pos.get('reserve_cents', 0) / 100:.2f}", key="ws_policy_reserve")
                new_max = b.text_input("Single-payment limit (USD)", value=f"{policy.get('max_single_payment_cents', 0) / 100:.2f}", key="ws_policy_max")
                try:
                    reserve_c, max_c = to_cents(new_reserve), to_cents(new_max)
                    values = {"min_reserve_cents": reserve_c if reserve_c != pos.get("reserve_cents") else None,
                              "max_single_payment_cents": max_c if max_c != policy.get("max_single_payment_cents") else None}
                    valid = True
                except ValueError as exc:
                    st.error(f"Enter valid dollar amounts: {exc}.")
                    values, valid = {}, False
                st.button("Apply policy change", key="ws_policy_apply", on_click=on_policy, args=(values,), disabled=not valid)
    with st.container(border=True):
        st.subheader("AI configuration")
        if legacy.live_ready():
            pill("live", "Live LLM mode")
            st.caption("Your key is held only in this session. Live investigations send the synthetic documents, invoice metadata "
                       "and cash position the agent reads via tools to OpenAI. If a call fails, the run falls back to offline "
                       "replay and the workflow records why.")
        else:
            pill("replay", "Offline replay mode")
            st.caption("Replay is deterministic and needs no key. Configure a key and acknowledgement in the sidebar to switch.")
        st.caption("Credentials are managed in the sidebar (AI configuration) so they stay available on every page.")
    with st.container(border=True):
        st.subheader("Authorization")
        st.markdown(f"Identity label: `{ss.identity}` (demo identity for this session, not authentication)")
        st.markdown("Execution requires explicit approval: **always on**. Approving authorizes one exact plan, and any change "
                    "to cash, obligations, invoices, documents or policy invalidates that approval.")
    with st.container(border=True):
        st.subheader("Sandbox status")
        sandbox_rows = [r for r in ctx["ledger"]]
        st.markdown("All payments execute in a synthetic sandbox ledger. No real payment API or credentials are configured.")
        st.caption(f"Service backend: {ss.service_backend} · workflow engine: "
                   f"{'available' if ss.workflow is not None else 'not available in this build'} · "
                   f"ledger entries: {len(sandbox_rows)} (all sandbox: {all(r.get('sandbox') for r in sandbox_rows)})")


def sidebar() -> None:
    with st.sidebar:
        st.markdown('<div class="cp-workspace-brand">cashpilot.</div>', unsafe_allow_html=True)
        st.caption("TREASURY WORKSPACE")
        st.radio("Workspace navigation", PAGES, key="workspace_page", label_visibility="collapsed")
        st.divider()
        # Rendered on every run so Streamlit widget cleanup never discards the credential widgets.
        with st.expander("AI configuration", expanded=False):
            legacy.render_ai_config()
        with st.expander("Scenario & reset", expanded=False):
            ok, scenarios = legacy.call("Loading scenarios", ss.service.list_scenarios)
            if ok and scenarios:
                titles = {s["name"]: s for s in scenarios}
                st.selectbox("Scenario", list(titles), key="scenario_choice", format_func=lambda n: titles[n]["title"])
                st.caption(titles[ss.scenario_choice]["description"])
                st.button("Apply scenario", key="apply_scenario", on_click=legacy.on_apply_scenario)
            st.button("Reset demo", key="reset", on_click=legacy.on_reset)
        st.caption("SANDBOX ONLY")
        st.caption(f"Service backend: {ss.service_backend}")


PAGE_FUNCS = {"Overview": overview, "Payments": payments, "Agent Activity": activity,
              "Trust Center": trust, "Documents": documents, "Settings": settings}


def main() -> None:
    st.set_page_config(page_title="CashPilot | Treasury Workspace", layout="wide")
    theme.inject()
    st.markdown(CSS, unsafe_allow_html=True)
    init_workspace()
    sidebar()
    banner = st.container()
    notices = st.container()
    ctx = load_context()
    with banner:
        workspace_banner(ctx)
    PAGE_FUNCS[ss.workspace_page](ctx)
    with notices:
        for level, message in ss.notices:
            getattr(st, level)(message)
    ss.notices = []


if __name__ == "__main__":
    main()
