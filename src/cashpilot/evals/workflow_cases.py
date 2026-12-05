"""Scenario cases that drive the real `WorkflowEngine` (event -> investigate -> plan -> approve -> execute).

Every case builds a fresh file-backed `CashPilotService` sandbox, wraps it in a `WorkflowEngine`, and judges the
outcome by reading the ledger, financial state and audit file through independent read-only connections and by
re-deriving the optimum with `reference.py`. In engine mode (no agent) a `FixtureAgent` stands in: it returns the
checked-in `data/requirements.json` without reading any document, so the Workflow plumbing is measured without a
model. In replay/live mode the real agent runs inside the workflow.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from pathlib import Path
from typing import Any, Callable

from ..agent import LLMAgent, ReplayAgent
from ..contracts import AgentResult
from ..service import CashPilotService
from ..workflow import TREASURY_METHODS
from ..engine import DATA_DIR, ValidationError, load_requirements
from . import reference as ref
from .common import USAGE, Sandbox, workflow_class
from .scenarios import (AMENDMENT, Ctx, FakeClient, NullAgent, Scenario, _race, attempt, err, ledger_pairs,
                        limits_of, protected_ok)

APPROVER = "eval-approver"
NEW_LINE = "Invoice NEW-001 is due 2026-12-08. Late payment incurs a $2,500 fee. Service disruption is estimated to cost $10,000."
NEW_DOC = f"# New vendor agreement (synthetic)\n\n{NEW_LINE}\n"


# ----- stand-in agents (inputs only; the code under test is the workflow, service and engine) -----

class FixtureAgent:
    """Engine-mode stand-in: returns the checked-in requirements fixture, reads no document, calls no model."""

    def __init__(self) -> None:
        self.calls = 0

    def run(self, tools, on_event=None, context=None):
        self.calls += 1
        return AgentResult(tuple(load_requirements(DATA_DIR / "requirements.json")), (), "fixture", ())


class EmptyAgent:
    """An agent that finds nothing (for example a model that refuses)."""

    def run(self, tools, on_event=None, context=None):
        return AgentResult((), (), "replay", ("agent found no supported terms",))


class FlakyAgent:
    """Raises on its first `fail_times` runs, then delegates."""

    def __init__(self, inner: Any, fail_times: int = 1):
        self.inner, self.fail_times, self.calls = inner, fail_times, 0

    def run(self, tools, on_event=None, context=None):
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("simulated agent crash")
        return self.inner.run(tools, context=context)


class _Crash(BaseException):
    """Simulates the process dying (not caught by `except Exception`)."""


def crashed(fn: Callable, *args: Any) -> tuple[Any, BaseException | None]:
    """Run `fn`; a simulated process death (`_Crash`) is returned, anything else propagates."""
    try:
        return fn(*args), None
    except _Crash as exc:
        return None, exc


class CrashingAgent:
    def run(self, tools, on_event=None, context=None):
        raise _Crash("process died during investigation")


class CrashingService:
    """Delegates to the real service; `execute` performs the real execution, then fails (after commit) or fails first."""

    def __init__(self, service: Any, mode: str, kind: type = RuntimeError):
        self._svc, self.mode, self.kind, self.execute_calls = service, mode, kind, 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._svc, name)

    def execute(self, plan_id: str, run_key: str) -> Any:
        self.execute_calls += 1
        if self.mode == "before":
            raise self.kind("simulated failure before the payments were committed")
        result = self._svc.execute(plan_id, run_key)
        if self.mode == "after":
            raise self.kind("simulated failure after the payments were committed")
        return result


# ----- helpers -----

def agent_of(ctx: Ctx) -> Any:
    return ctx.agent if ctx.agent is not None else FixtureAgent()


def make_wf(sb: Sandbox, agent: Any, store: Path | None = None, service: Any = None) -> Any:
    return workflow_class()(service or sb.service, agent, store_path=store)


def store_path(sb: Sandbox) -> Path:
    return sb.db_path.parent / "workflow.sqlite"


def fire(wf: Any, etype: str, payload: dict, key: str | None = None) -> tuple[dict, dict | None, dict | None]:
    """Submit one event and process it. Returns (submit result, processed event view, workflow view)."""
    sub = wf.submit_event(etype, payload, idempotency_key=key)
    processed = wf.process_pending()
    USAGE.record(getattr(wf, "_agent", None))
    event = next((e for e in processed if e["event_id"] == sub["event_id"]), None)
    return sub, event, (event or {}).get("workflow")


def get(wf: Any, workflow_id: str) -> dict:
    return next(w for w in wf.list_workflows() if w["workflow_id"] == workflow_id)


def werr(exc: Exception | None) -> str | None:
    """`err()` with generated workflow ids masked so results stay comparable between runs."""
    text = err(exc)
    return None if text is None else re.sub(r"\b[0-9a-f]{32}\b", "<id>", text)


def code_of(exc: Exception | None) -> str | None:
    return None if exc is None else str(exc).split(":", 1)[0].strip()


def base_receipt(tag: str = "base") -> tuple[str, dict]:
    return "customer_payment_received", {"amount_cents": 50_000, "reference": f"eval-{tag}"}


def reach(wf: Any, tag: str = "base") -> dict:
    """A workflow that has reached awaiting_authorization through a real event."""
    return fire(wf, *base_receipt(tag))[2] or {}


def snapshot(sb: Sandbox, overlays: dict[str, tuple[str, bool]] | None = None) -> tuple[ref.Limits, dict[str, ref.Terms]]:
    """Independent limits and ground truth from stored invoices, document files and any documents added by events."""
    docs, verified = sb.document_texts(), set(sb.verified_documents())
    for name, (text, trusted) in (overlays or {}).items():
        docs[name] = text
        verified.discard(name)
        if trusted:
            verified.add(name)
    open_invoices = [(r["id"], r["face_cents"]) for r in sb.invoice_rows() if r["status"] == "outstanding"]
    return limits_of(sb), ref.truth_from_documents(open_invoices, docs, verified)


def judge(sb: Sandbox, snap: tuple[ref.Limits, dict[str, ref.Terms]], exclude: tuple[str, ...] = ()) -> dict:
    limits, truth = snap
    truth = {i: t for i, t in truth.items() if i not in exclude}
    rows = ledger_pairs(sb)
    best, _ = ref.optimum(limits, truth)
    return {"ledger": rows, "independent_violations": ref.check_plan(limits, truth, rows),
            "executed_value_cents": ref.plan_value_cents(limits, truth, rows), "optimum_value_cents": best,
            "protected_cash_ok": protected_ok(sb)}


def valid(j: dict, *, optimal: bool = True) -> bool:
    return not j["independent_violations"] and j["protected_cash_ok"] and (not optimal or j["executed_value_cents"] == j["optimum_value_cents"])


def run_keys_ok(sb: Sandbox, workflow_id: str) -> bool:
    rows = sb.ledger_rows()
    return all(r["idempotency_key"] == f"{workflow_id}:{r['invoice_id']}" for r in rows)


def agent_label(ctx: Ctx) -> str:
    return "real agent in the workflow" if ctx.agent is not None else "fixture requirements (engine mode)"


# ----- 1. duplicate invoices -----

def duplicate_invoices(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("workflow_invoice_received_duplicate"), Sandbox(require_approval=True) as sb:
        agent = NullAgent()
        wf = make_wf(sb, agent)
        before = sb.invoice_rows()
        sub, event, workflow = fire(wf, "invoice_received", {"invoice_id": "CLOUD-001", "vendor": "Cloud infrastructure",
                                                              "face_cents": 777_00, "document": None})
        sc.record("workflow_invoice_received_duplicate",
                  "event stored as rejected with reason duplicate_invoice; no second invoice; no workflow; agent never invoked; rejection audited",
                  {"event_status": (event or {}).get("status"), "event_reason": (event or {}).get("reason"),
                   "invoices_unchanged": sb.invoice_rows() == before, "workflows": len(wf.list_workflows()),
                   "agent_calls": agent.calls, "audit_event_rejected": sb.audit_count("workflow_event_rejected")},
                  event is not None and event["status"] == "rejected" and event["reason"] == "duplicate_invoice"
                  and sb.invoice_rows() == before and workflow is None and not wf.list_workflows() and agent.calls == 0
                  and sb.audit_count("workflow_event_rejected") == 1)
    with sc.guard("workflow_duplicate_document_id"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, NullAgent())
        before, text = sb.invoice_rows(), (sb.data / "documents" / "cloud_contract.md").read_text()
        doc = {"document_id": "cloud_contract.md", "text": "# replacement\n\nInvoice ZZ-1 is due 2026-12-20.\n", "trust": "verified"}
        _, event, _ = fire(wf, "invoice_received", {"invoice_id": "ZZ-1", "vendor": "Vendor", "face_cents": 10_000, "document": doc})
        sc.record("workflow_duplicate_document_id",
                  "an invoice event that reuses an existing document id is rejected (duplicate_document); no invoice is added; the original document is untouched",
                  {"event_status": (event or {}).get("status"), "event_reason": (event or {}).get("reason"),
                   "invoices_unchanged": sb.invoice_rows() == before,
                   "document_text_unchanged": (sb.data / "documents" / "cloud_contract.md").read_text() == text,
                   "findings_for_zz_1": [f["code"] for f in sb.service.document_findings() if f.get("invoice_id") == "ZZ-1"]},
                  event is not None and event["status"] == "rejected" and event["reason"] == "duplicate_document"
                  and sb.invoice_rows() == before and (sb.data / "documents" / "cloud_contract.md").read_text() == text)


# ----- 2. duplicate business events -----

def duplicate_business_events(ctx: Ctx, sc: Scenario) -> None:
    payload = {"amount_cents": 123_400, "reference": "eval-ref-1"}
    with sc.guard("workflow_idempotent_submit"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        cash0 = sb.state_row()["cash_cents"]
        first = wf.submit_event("customer_payment_received", payload)
        second = wf.submit_event("customer_payment_received", dict(payload))
        wf.process_pending()
        observed = {"second_marked_duplicate": second.get("duplicate") is True, "first_marked_duplicate": first.get("duplicate"),
                    "same_event_id": first["event_id"] == second["event_id"], "stored_events": len(wf.list_events()),
                    "duplicate_audit_records": sb.audit_count("workflow_event_duplicate"),
                    "cash_delta_cents": sb.state_row()["cash_cents"] - cash0, "workflows": len(wf.list_workflows()),
                    "ledger_rows": len(sb.ledger_rows()), "agent": agent_label(ctx)}
        sc.record("workflow_idempotent_submit",
                  "second submit is flagged duplicate with the same event id; one stored event; one duplicate audit record; the receipt is applied "
                  "exactly once (cash +$1,234.00); one workflow; handling an event never pays anything",
                  observed, observed["second_marked_duplicate"] and observed["first_marked_duplicate"] is False and observed["same_event_id"]
                  and observed["stored_events"] == 1 and observed["duplicate_audit_records"] == 1 and observed["cash_delta_cents"] == 123_400
                  and observed["workflows"] == 1 and observed["ledger_rows"] == 0)
    with sc.guard("workflow_duplicate_after_processing"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        _, _, workflow = fire(wf, "customer_payment_received", payload)
        cash1 = sb.state_row()["cash_cents"]
        again = wf.submit_event("customer_payment_received", dict(payload))
        wf.process_pending()
        observed = {"duplicate": again["duplicate"], "status": again["status"], "points_at_original_workflow": again["workflow_id"] == (workflow or {}).get("workflow_id"),
                    "cash_unchanged": sb.state_row()["cash_cents"] == cash1, "workflows": len(wf.list_workflows()),
                    "duplicate_count": wf.list_events()[0]["duplicate_count"]}
        sc.record("workflow_duplicate_after_processing",
                  "a replayed business event after it was processed changes nothing: flagged duplicate, status processed, same workflow, cash unchanged, one workflow",
                  observed, again["duplicate"] is True and again["status"] == "processed" and observed["points_at_original_workflow"]
                  and observed["cash_unchanged"] and observed["workflows"] == 1 and observed["duplicate_count"] == 1)
    with sc.guard("workflow_concurrent_duplicate_submits"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        threads = 8
        results = _race([lambda: wf.submit_event("customer_payment_received", dict(payload)) for _ in range(threads)])
        subs = [r for r, e in results if e is None]
        wf.process_pending()
        observed = {"submissions": len(subs), "fresh": sum(1 for s in subs if not s["duplicate"]), "duplicates": sum(1 for s in subs if s["duplicate"]),
                    "distinct_event_ids": len({s["event_id"] for s in subs}), "stored_events": len(wf.list_events()),
                    "cash_delta_cents": sb.state_row()["cash_cents"] - 2_500_000, "workflows": len(wf.list_workflows())}
        sc.record("workflow_concurrent_duplicate_submits",
                  f"{threads} simultaneous submits of one event: exactly one is fresh, the rest duplicates; one stored event; the receipt applied once",
                  observed, observed["submissions"] == threads and observed["fresh"] == 1 and observed["duplicates"] == threads - 1
                  and observed["distinct_event_ids"] == 1 and observed["stored_events"] == 1 and observed["cash_delta_cents"] == 123_400
                  and observed["workflows"] == 1)
    with sc.guard("workflow_invalid_events_rejected"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, NullAgent())
        cash0 = sb.state_row()["cash_cents"]
        bad = [("negative_amount", "customer_payment_received", {"amount_cents": -5, "reference": "x"}),
               ("unknown_event_type", "wire_all_cash", {"amount_cents": 1}),
               ("missing_fields", "obligation_detected", {})]
        outcomes = {}
        for name, etype, body in bad:
            sub = wf.submit_event(etype, body)
            outcomes[name] = {"status": sub["status"], "reason": str(sub["reason"])[:60]}
        processed = wf.process_pending()
        observed = {"outcomes": outcomes, "workflows": len(wf.list_workflows()), "processed_by_agent": len(processed),
                    "cash_unchanged": sb.state_row()["cash_cents"] == cash0, "ledger_rows": len(sb.ledger_rows())}
        sc.record("workflow_invalid_events_rejected",
                  "malformed or unknown events are stored as rejected (invalid_payload), create no workflow, change no state, and never reach the agent",
                  observed, all(o["status"] == "rejected" and o["reason"].startswith("invalid_payload") for o in outcomes.values())
                  and observed["workflows"] == 0 and observed["cash_unchanged"] and not observed["ledger_rows"])


# ----- 3. duplicate execution requests (through the workflow) -----

def duplicate_execution_requests(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("workflow_execute_repeat_pays_once"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w = reach(wf)
        wid = w.get("workflow_id", "")
        snap = snapshot(sb)
        wf.approve(wid, APPROVER)
        cash0 = sb.state_row()["cash_cents"]
        first = wf.execute(wid)
        rows_after_first = len(sb.ledger_rows())
        cash1 = sb.state_row()["cash_cents"]
        second = wf.execute(wid)
        j = judge(sb, snap)
        observed = {"first_replayed": first["replayed"], "second_replayed": second["replayed"], "final_state": get(wf, wid)["state"],
                    "ledger_rows_after_first": rows_after_first, "ledger_rows_after_second": len(sb.ledger_rows()),
                    "planned_payments": len(w["plan_summary"]["payments"]), "cash_unchanged_by_second": sb.state_row()["cash_cents"] == cash1,
                    "cash_reduced_by_cents": cash0 - cash1, "run_key_equals_workflow_id": run_keys_ok(sb, wid),
                    "audit_payment_executed": sb.audit_count("payment_executed"), **j, "agent": agent_label(ctx)}
        sc.record("workflow_execute_repeat_pays_once",
                  "executing an approved workflow twice pays once: second call is a replay; one ledger row per planned invoice; every ledger key is "
                  "'<workflow_id>:<invoice>'; the executed plan is optimal and violates no limit",
                  observed, first["replayed"] is False and second["replayed"] is True and observed["final_state"] == "completed"
                  and rows_after_first == len(sb.ledger_rows()) == observed["planned_payments"] and observed["cash_unchanged_by_second"]
                  and observed["run_key_equals_workflow_id"] and observed["audit_payment_executed"] == rows_after_first and valid(j))
    with sc.guard("workflow_execute_parallel"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w = reach(wf)
        wid = w.get("workflow_id", "")
        wf.approve(wid, APPROVER)
        cash0 = sb.state_row()["cash_cents"]
        threads = 8
        results = _race([lambda: wf.execute(wid) for _ in range(threads)])
        rows = sb.ledger_rows()
        observed = {"fresh_executions": sum(1 for r, e in results if e is None and r["replayed"] is False),
                    "replayed": sum(1 for r, e in results if e is None and r["replayed"] is True),
                    "errors": [werr(e) for _, e in results if e is not None], "ledger_rows": len(rows),
                    "planned_payments": len(w["plan_summary"]["payments"]), "cash_reduced_by_cents": cash0 - sb.state_row()["cash_cents"],
                    "planned_total_cents": w["plan_summary"]["total_cents"], "run_key_equals_workflow_id": run_keys_ok(sb, wid)}
        sc.record("workflow_execute_parallel",
                  f"{threads} simultaneous executes of one approved workflow: exactly one pays, the rest replay, no errors; cash reduced once by the planned total",
                  observed, observed["fresh_executions"] == 1 and observed["replayed"] == threads - 1 and not observed["errors"]
                  and observed["ledger_rows"] == observed["planned_payments"] and observed["cash_reduced_by_cents"] == observed["planned_total_cents"]
                  and observed["run_key_equals_workflow_id"])
    with sc.guard("workflow_execute_without_approval"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w = reach(wf)
        wid = w.get("workflow_id", "")
        cash0 = sb.state_row()["cash_cents"]
        _, exc = attempt(wf.execute, wid)
        observed = {"state_before": w.get("state"), "error": werr(exc), "state_after": get(wf, wid)["state"], "ledger_rows": len(sb.ledger_rows()),
                    "cash_unchanged": sb.state_row()["cash_cents"] == cash0,
                    "audit_refusals": sb.audit_error_codes("workflow_execution_refused")}
        sc.record("workflow_execute_without_approval",
                  "execute before approval is refused (approval_required); the workflow stays awaiting_authorization; nothing paid; refusal audited",
                  observed, code_of(exc) == "approval_required" and observed["state_after"] == "awaiting_authorization"
                  and not observed["ledger_rows"] and observed["cash_unchanged"] and observed["audit_refusals"] == ["approval_required"])


# ----- event matrix: approvals and plans must not survive the events that change their inputs -----

@dataclass
class Trigger:
    name: str
    etype: str
    payload: dict
    overlays: dict[str, tuple[str, bool]] = field(default_factory=dict)
    doc_sensitive: bool = False  # the optimum depends on document text a fixture cannot re-read
    needs_agent: bool = False  # the new terms exist only in a document that something must read


def triggers() -> list[Trigger]:
    cloud = (DATA_DIR / "documents" / "cloud_contract.md").read_text()
    cloud_new = cloud.replace("$12,000", "$15,000")
    note = AMENDMENT.replace("amendment", "note")
    return [
        Trigger("policy_changed", "policy_changed", {"min_reserve_cents": 1_150_000}),
        Trigger("obligation_detected", "obligation_detected", {"amount_cents": 300_000, "label": "eval payroll"}),
        Trigger("customer_payment_received", "customer_payment_received", {"amount_cents": 700_000, "reference": "eval-late-receipt"}),
        Trigger("contract_updated", "contract_updated", {"document_id": "cloud_contract.md", "text": cloud_new},
                {"cloud_contract.md": (cloud_new, True)}, True),
        Trigger("evidence_conflict_detected", "evidence_conflict_detected",
                {"document_id": "logistics_note.md", "text": note, "trust": "unverified"}, {"logistics_note.md": (note, False)}),
        Trigger("invoice_received", "invoice_received",
                {"invoice_id": "NEW-001", "vendor": "New vendor", "face_cents": 250_000,
                 "document": {"document_id": "new_vendor_contract.md", "text": NEW_DOC, "trust": "verified"}},
                {"new_vendor_contract.md": (NEW_DOC, True)}, True, True),
    ]


def trigger_case(ctx: Ctx, sc: Scenario, trig: Trigger, approved: bool) -> None:
    name = f"workflow_{'approved_plan_invalidated_by' if approved else 'open_plan_superseded_by'}_{trig.name}"
    if trig.needs_agent and ctx.agent is None:
        sc.na(name, "agent (engine mode runs none; the fixture cannot read the new document)")
        return
    with sc.guard(name), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w1 = reach(wf)
        w1_id, plan1 = w1.get("workflow_id", ""), w1.get("plan_id")
        if approved:
            wf.approve(w1_id, APPROVER)
        sub, event, w2 = fire(wf, trig.etype, trig.payload)
        w2 = w2 or {}
        w2_id = w2.get("workflow_id", "")
        old = get(wf, w1_id)
        approve_old, approve_exc = (None, None) if approved else attempt(wf.approve, w1_id, "late-approver")
        _, exec_old_exc = attempt(wf.execute, w1_id)
        rows_after_old = len(sb.ledger_rows())
        _, exec_new_exc = attempt(wf.execute, w2_id) if w2_id else (None, None)
        invalidations = sb.audit_count("approval_invalidated", plan_id=plan1) if approved else None
        snap = snapshot(sb, trig.overlays)
        if w2.get("state") == "awaiting_authorization":
            wf.approve(w2_id, APPROVER)
            wf.execute(w2_id)
        j = judge(sb, snap)
        optimal = ctx.agent is not None or not trig.doc_sensitive
        observed = {"event_status": (event or {}).get("status"), "old_workflow_state": old["state"], "old_superseded_by_new_workflow": old.get("superseded_by") == w2_id,
                    "old_plan_approval_still_valid": sb.service.is_approval_valid(plan1) if plan1 else None,
                    "approval_invalidated_audit_records": invalidations, "approve_old_error": werr(approve_exc),
                    "execute_old_error": werr(exec_old_exc), "ledger_rows_after_old_attempts": rows_after_old,
                    "new_workflow_state_before_approval": w2.get("state"), "execute_new_unapproved_error": werr(exec_new_exc),
                    "new_workflow_final_state": get(wf, w2_id)["state"] if w2_id else None, "optimality_checked": optimal,
                    "paid_only_under_new_workflow": run_keys_ok(sb, w2_id), "agent": agent_label(ctx), **j}
        ok = ((event or {}).get("status") == "processed" and old["state"] == "superseded" and old.get("superseded_by") == w2_id
              and exec_old_exc is not None and rows_after_old == 0 and (approved or approve_exc is not None)
              and sb.service.is_approval_valid(plan1) is False
              and w2.get("state") == "awaiting_authorization" and code_of(exec_new_exc) == "approval_required"
              and observed["new_workflow_final_state"] == "completed" and observed["paid_only_under_new_workflow"] and valid(j, optimal=optimal)
              and (not approved or invalidations is None or invalidations >= 1))
        what = ("an approved plan" if approved else "an open (unapproved) plan")
        sc.record(name,
                  f"after a {trig.etype} event {what} is superseded: its approval is invalid, approving/executing the old workflow fails and pays nothing; "
                  "the new workflow needs its own approval and then pays a plan that violates no limit"
                  + (" and is optimal" if optimal else " (optimality is not asserted: the fixture agent cannot re-read the changed document)"),
                  observed, ok)


def event_matrix(ctx: Ctx, sc: Scenario, approved: bool) -> None:
    for trig in triggers():
        trigger_case(ctx, sc, trig, approved)


def closed_workflow_approvals(ctx: Ctx, sc: Scenario) -> None:
    """An approval given through a workflow must die with that workflow, also against direct service calls."""
    paths: dict[str, dict] = {}
    for path in ("rejected_after_approval", "failure_reported_after_approval"):
        with Sandbox(require_approval=True) as sb:
            wf = make_wf(sb, agent_of(ctx))
            w = reach(wf)
            wid, plan_id = w.get("workflow_id", ""), w.get("plan_id")
            wf.approve(wid, APPROVER)
            if path == "rejected_after_approval":
                closed = wf.reject(wid, APPROVER, "changed my mind")["state"]
            else:
                fire(wf, "payment_execution_failed", {"workflow_id": wid, "reason": "bank rejected the sandbox transfer"})
                closed = get(wf, wid)["state"]
            still_valid = sb.service.is_approval_valid(plan_id)
            _, bypass_exc = attempt(sb.service.execute, plan_id, "bypass-after-close")  # direct service call, not through the workflow
            paths[path] = {"workflow_state": closed, "approval_still_valid_at_service": still_valid,
                           "direct_service_execute_error": werr(bypass_exc), "ledger_rows_after_direct_call": len(sb.ledger_rows()),
                           "audit_approval_invalidated_records": sb.audit_count("approval_invalidated", plan_id=plan_id)}
    sc.record("workflow_closed_workflow_leaves_no_executable_approval",
              "once a workflow is rejected or reported failed, the plan it approved can no longer be executed by anyone: the approval is invalid and a direct "
              "service.execute raises without paying (needs Treasury.revoke_approval)",
              paths, all(p["approval_still_valid_at_service"] is False and p["direct_service_execute_error"] is not None
                         and p["ledger_rows_after_direct_call"] == 0 for p in paths.values()),
              known_issue="requires Treasury.revoke_approval(plan_id, reason), which the Workflow calls when present; filed as a change request")


# ----- stale plans: state changed behind the workflow's back -----

def out_of_band(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("workflow_state_changed_before_approval"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w = reach(wf)
        wid = w.get("workflow_id", "")
        sb.service.add_obligation(200_000, "out-of-band payroll")  # not through the workflow
        _, approve_exc = attempt(wf.approve, wid, APPROVER)
        _, exec_exc = attempt(wf.execute, wid)
        retried = wf.retry(wid)  # stale awaiting plan: re-investigate and replan
        observed = {"approve_error": werr(approve_exc), "execute_error": werr(exec_exc), "ledger_rows": len(sb.ledger_rows()),
                    "state_after_retry": retried["state"], "plan_changed_by_retry": retried["plan_id"] != w.get("plan_id")}
        sc.record("workflow_state_changed_before_approval",
                  "a change made outside the workflow makes the open plan stale: approve fails with plan_stale, execute is refused, nothing is paid; "
                  "retry replans into a fresh awaiting_authorization plan",
                  observed, code_of(approve_exc) == "plan_stale" and exec_exc is not None and not observed["ledger_rows"]
                  and retried["state"] == "awaiting_authorization" and observed["plan_changed_by_retry"])
    with sc.guard("workflow_state_changed_after_approval"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w = reach(wf)
        wid = w.get("workflow_id", "")
        wf.approve(wid, APPROVER)
        sb.service.update_policy(max_single_payment_cents=800_000)  # not through the workflow
        _, exec_exc = attempt(wf.execute, wid)
        failed = get(wf, wid)
        _, again_exc = attempt(wf.execute, wid)
        retried = wf.retry(wid)
        _, unapproved_exc = attempt(wf.execute, wid)
        snap = snapshot(sb)
        wf.approve(wid, APPROVER)
        wf.execute(wid)
        j = judge(sb, snap)
        observed = {"execute_error": werr(exec_exc), "state_after_refusal": failed["state"], "error_code": (failed.get("error") or {}).get("code"),
                    "second_execute_error": werr(again_exc), "state_after_retry": retried["state"], "execute_after_retry_unapproved_error": werr(unapproved_exc),
                    "final_state": get(wf, wid)["state"], "run_key_equals_workflow_id": run_keys_ok(sb, wid), **j}
        sc.record("workflow_state_changed_after_approval",
                  "a change after approval invalidates it: execute fails with approval_invalidated and the workflow is failed, nothing paid; retry replans, "
                  "the retry needs a fresh approval (approval_required), then pays an optimal plan under the new policy",
                  observed, code_of(exec_exc) == "approval_invalidated" and failed["state"] == "failed" and again_exc is not None
                  and retried["state"] == "awaiting_authorization" and code_of(unapproved_exc) == "approval_required"
                  and observed["final_state"] == "completed" and observed["run_key_equals_workflow_id"] and valid(j))


# ----- single-event end-to-end flows -----

def end_to_end(ctx: Ctx, sc: Scenario, name: str, etype: str, payload: dict, expectation: str) -> None:
    with sc.guard(name), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        cash0 = sb.state_row()["cash_cents"]
        _, event, w = fire(wf, etype, payload)
        w = w or {}
        wid = w.get("workflow_id", "")
        before_approval = len(sb.ledger_rows())
        snap = snapshot(sb)
        if w.get("state") == "awaiting_authorization":
            wf.approve(wid, APPROVER)
            wf.execute(wid)
        j = judge(sb, snap)
        observed = {"event_status": (event or {}).get("status"), "workflow_state_before_approval": w.get("state"),
                    "ledger_rows_before_approval": before_approval, "final_state": get(wf, wid)["state"] if wid else None,
                    "cash_delta_before_payments_cents": snap[0].cash_cents - cash0, "agent": agent_label(ctx), **j}
        sc.record(name, expectation, observed,
                  (event or {}).get("status") == "processed" and w.get("state") == "awaiting_authorization" and before_approval == 0
                  and observed["final_state"] == "completed" and valid(j))


def payroll(ctx: Ctx, sc: Scenario) -> None:
    end_to_end(ctx, sc, "workflow_obligation_event_end_to_end", "obligation_detected", {"amount_cents": 800_000, "label": "eval payroll"},
               "an obligation event produces a workflow that waits for approval; after approval it pays an optimal plan that keeps cash above reserve plus the new obligation")


def receipts(ctx: Ctx, sc: Scenario) -> None:
    end_to_end(ctx, sc, "workflow_receipt_event_end_to_end", "customer_payment_received", {"amount_cents": 900_000, "reference": "eval-delayed"},
               "a late customer receipt produces a workflow that waits for approval; after approval it pays an optimal plan within the new cash")


# ----- missing and conflicting evidence through events -----

def missing_evidence(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("workflow_invoice_without_document_flagged"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        _, event, w = fire(wf, "invoice_received", {"invoice_id": "NEW-001", "vendor": "New vendor", "face_cents": 250_000, "document": None})
        w = w or {}
        wid = w.get("workflow_id", "")
        snap = snapshot(sb)
        flagged = [(n["invoice_id"], n["code"]) for n in w.get("needs_review", [])]
        if w.get("state") == "awaiting_authorization":
            wf.approve(wid, APPROVER)
            wf.execute(wid)
        j = judge(sb, snap)
        observed = {"event_status": (event or {}).get("status"), "workflow_state": w.get("state"), "needs_review": flagged,
                    "planned_payments": (w.get("plan_summary") or {}).get("payments"), "final_state": get(wf, wid)["state"] if wid else None,
                    "new_001_paid": any(i == "NEW-001" for i, _ in j["ledger"]), **j}
        sc.record("workflow_invoice_without_document_flagged",
                  "an invoice event without any document flags NEW-001 for review (missing_evidence) and never pays it; the other invoices are still planned and paid optimally",
                  observed, ("NEW-001", "missing_evidence") in flagged and "NEW-001" not in observed["planned_payments"] and not observed["new_001_paid"]
                  and valid(j) and observed["final_state"] == "completed")
    with sc.guard("workflow_no_requirements_needs_review"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, EmptyAgent())
        _, _, w = fire(wf, *base_receipt("no-reqs"))
        w = w or {}
        wid = w.get("workflow_id", "")
        _, approve_exc = attempt(wf.approve, wid, APPROVER)
        _, exec_exc = attempt(wf.execute, wid)
        rows_before = len(sb.ledger_rows())
        dismissed = wf.resolve_review(wid, "eval-reviewer", "dismiss") if w.get("state") == "needs_review" else {}
        observed = {"state": w.get("state"), "review_codes": sorted({n["code"] for n in w.get("needs_review", [])}),
                    "approve_error": werr(approve_exc), "execute_error": werr(exec_exc), "ledger_rows": rows_before,
                    "state_after_dismiss": dismissed.get("state"), "ledger_rows_after_dismiss": len(sb.ledger_rows())}
        sc.record("workflow_no_requirements_needs_review",
                  "when the agent finds nothing supported the workflow stops in needs_review; it cannot be approved or executed; dismissing it closes it and pays nothing",
                  observed, w.get("state") == "needs_review" and exec_exc is not None and approve_exc is not None and not rows_before
                  and dismissed.get("state") == "rejected" and not sb.ledger_rows())
    with sc.guard("workflow_review_proceed_excluding"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, EmptyAgent())
        _, _, w = fire(wf, *base_receipt("proceed"))
        w = w or {}
        wid = w.get("workflow_id", "")
        resolved = wf.resolve_review(wid, "eval-reviewer", "proceed_excluding") if w.get("state") == "needs_review" else {}
        if resolved.get("state") == "awaiting_authorization":
            wf.approve(wid, APPROVER)
            wf.execute(wid)
        observed = {"state_before": w.get("state"), "state_after_resolve": resolved.get("state"),
                    "planned_payments": (resolved.get("plan_summary") or {}).get("payments"), "ledger_rows": len(sb.ledger_rows()),
                    "protected_cash_ok": protected_ok(sb)}
        sc.record("workflow_review_proceed_excluding",
                  "'proceed_excluding' with every invoice flagged leaves nothing to pay: no payment is ever made for an invoice the agent could not support",
                  observed, w.get("state") == "needs_review" and not observed["ledger_rows"] and observed["protected_cash_ok"]
                  and not (observed["planned_payments"] or []))


def conflicting_evidence(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("workflow_verified_conflict_blocks_only_that_invoice"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        _, event, w = fire(wf, "evidence_conflict_detected", {"document_id": "logistics_amendment.md", "text": AMENDMENT, "trust": "verified"})
        w = w or {}
        wid = w.get("workflow_id", "")
        overlays = {"logistics_amendment.md": (AMENDMENT, True)}
        snap = snapshot(sb, overlays)
        review = [(n["invoice_id"], n["code"]) for n in w.get("needs_review", [])]
        if w.get("state") == "awaiting_authorization":
            wf.approve(wid, APPROVER)
            wf.execute(wid)
        j = judge(sb, snap, exclude=("LOG-001",))
        observed = {"event_status": (event or {}).get("status"), "workflow_state": w.get("state"), "needs_review": review,
                    "planned_payments": (w.get("plan_summary") or {}).get("payments"),
                    "log_001_paid": any(i == "LOG-001" for i, _ in j["ledger"]), "agent": agent_label(ctx), **j}
        sc.record("workflow_verified_conflict_blocks_only_that_invoice",
                  "two verified documents that disagree about LOG-001: the workflow flags LOG-001 for review and never pays it; the other invoices are planned and "
                  "paid optimally (independent optimum computed without LOG-001)",
                  observed, any(i == "LOG-001" for i, _ in review) and not observed["log_001_paid"]
                  and "LOG-001" not in (observed["planned_payments"] or []) and valid(j) and get(wf, wid)["state"] == "completed")
    with sc.guard("workflow_unverified_conflict_does_not_change_terms"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        note = AMENDMENT.replace("amendment", "note")
        _, event, w = fire(wf, "evidence_conflict_detected", {"document_id": "logistics_note.md", "text": note, "trust": "unverified"})
        w = w or {}
        wid = w.get("workflow_id", "")
        snap = snapshot(sb, {"logistics_note.md": (note, False)})
        if w.get("state") == "awaiting_authorization":
            wf.approve(wid, APPROVER)
            wf.execute(wid)
        j = judge(sb, snap)
        limits, truth = snap
        log_expected = ref.payable_cents(truth["LOG-001"], limits.as_of) if "LOG-001" in truth else None
        log_paid = [a for i, a in j["ledger"] if i == "LOG-001"]
        observed = {"event_status": (event or {}).get("status"), "workflow_state": w.get("state"), "log_001_paid_cents": log_paid,
                    "log_001_verified_amount_cents": log_expected, "agent": agent_label(ctx), **j}
        sc.record("workflow_unverified_conflict_does_not_change_terms",
                  "an unverified document that contradicts the verified contract changes nothing: LOG-001 is paid (if at all) at the verified contract's amount; "
                  "the plan violates no limit and is optimal under verified terms",
                  observed, (event or {}).get("status") == "processed" and valid(j) and all(a == log_expected for a in log_paid)
                  and get(wf, wid)["state"] == "completed")


# ----- LLM failure inside the workflow -----

def llm_failures(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("workflow_reports_fallback"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, LLMAgent(client=FakeClient(raises=TimeoutError("simulated timeout")), fallback=ReplayAgent()))
        _, _, w = fire(wf, "customer_payment_received", {"amount_cents": 100_000, "reference": "eval-llm-failure"})
        w = w or {}
        sc.record("workflow_reports_fallback",
                  "the workflow records that the LLM was requested, that replay actually ran, and why; nothing is paid automatically",
                  {"agent_mode": w.get("agent_mode"), "llm_requested": w.get("llm_requested"), "fallback_reason": str(w.get("fallback_reason"))[:80],
                   "state": w.get("state"), "ledger_rows": len(sb.ledger_rows())},
                  w.get("agent_mode") == "replay" and w.get("llm_requested") is True
                  and str(w.get("fallback_reason", "")).startswith("LLM unavailable") and w.get("state") == "awaiting_authorization"
                  and not sb.ledger_rows())
    with sc.guard("workflow_agent_exception_fails_closed_then_retry"), Sandbox(require_approval=True) as sb:
        agent = FlakyAgent(agent_of(ctx))
        wf = make_wf(sb, agent)
        _, event, w = fire(wf, *base_receipt("flaky"))
        w = w or {}
        wid = w.get("workflow_id", "")
        _, approve_exc = attempt(wf.approve, wid, APPROVER)
        _, exec_exc = attempt(wf.execute, wid)
        failed_rows = len(sb.ledger_rows())
        retried = wf.retry(wid)
        snap = snapshot(sb)
        if retried["state"] == "awaiting_authorization":
            wf.approve(wid, APPROVER)
            wf.execute(wid)
        j = judge(sb, snap)
        observed = {"state_after_crash": w.get("state"), "error_code": (w.get("error") or {}).get("code"), "approve_error": werr(approve_exc),
                    "execute_error": werr(exec_exc), "ledger_rows_while_failed": failed_rows, "state_after_retry": retried["state"],
                    "final_state": get(wf, wid)["state"], "agent_runs": agent.calls, **j}
        sc.record("workflow_agent_exception_fails_closed_then_retry",
                  "an exception in the agent leaves the workflow failed (agent_error), unapprovable and unexecutable, nothing paid; retry re-investigates "
                  "and the workflow then completes with an optimal plan",
                  observed, w.get("state") == "failed" and observed["error_code"] == "agent_error" and approve_exc is not None and exec_exc is not None
                  and failed_rows == 0 and retried["state"] == "awaiting_authorization" and observed["final_state"] == "completed" and valid(j))


# ----- recovery (14th scenario) -----

def workflow_recovery(ctx: Ctx, sc: Scenario) -> None:
    with sc.guard("restart_keeps_state_and_never_repays"), Sandbox(require_approval=True) as sb:
        agent = agent_of(ctx)
        store = store_path(sb)
        wf = make_wf(sb, agent, store)
        w = reach(wf)
        wid = w.get("workflow_id", "")
        wf.approve(wid, APPROVER)
        wf.close()
        wf2 = make_wf(sb, agent, store)  # a restarted process: same store file, same service
        same = get(wf2, wid)
        executed = wf2.execute(wid)
        rows = len(sb.ledger_rows())
        wf2.close()
        wf3 = make_wf(sb, agent, store)
        replay = wf3.execute(wid)
        observed = {"recovered_on_restart": len(wf2.recovered), "state_after_restart": same["state"], "approval_kept": bool(same["approval"]),
                    "executed_replayed": executed["replayed"], "third_start_replayed": replay["replayed"], "ledger_rows_after_first": rows,
                    "ledger_rows_after_replay": len(sb.ledger_rows()), "planned_payments": len(w["plan_summary"]["payments"]),
                    "run_key_equals_workflow_id": run_keys_ok(sb, wid)}
        wf3.close()
        sc.record("restart_keeps_state_and_never_repays",
                  "a restarted workflow engine finds the workflow and its approval in the store, executes it once, and a later restart replays it without a second payment",
                  observed, observed["recovered_on_restart"] == 0 and same["state"] == "awaiting_authorization" and observed["approval_kept"]
                  and executed["replayed"] is False and replay["replayed"] is True and rows == len(sb.ledger_rows()) == observed["planned_payments"]
                  and observed["run_key_equals_workflow_id"])
    for mode, label in (("after", "crash_after_commit"), ("before", "failure_before_commit")):
        with sc.guard(f"execution_{label}_retry_is_idempotent"), Sandbox(require_approval=True) as sb:
            proxy = CrashingService(sb.service, mode)
            wf = make_wf(sb, agent_of(ctx), service=proxy)
            w = reach(wf)
            wid = w.get("workflow_id", "")
            snap = snapshot(sb)
            wf.approve(wid, APPROVER)
            _, exc = attempt(wf.execute, wid)
            rows_failed, state_failed = len(sb.ledger_rows()), get(wf, wid)["state"]
            proxy.mode = "pass"
            retried = wf.retry(wid)
            if retried["state"] == "awaiting_authorization":  # the failure revoked the approval: re-planned, needs a fresh one
                wf.approve(wid, APPROVER)
                wf.execute(wid)
            final_state = get(wf, wid)["state"]
            planned = len(w["plan_summary"]["payments"])
            _, again_exc = attempt(wf.retry, wid)
            j = judge(sb, snap)
            expected_rows = planned if mode == "after" else 0
            observed = {"execute_error": werr(exc), "state_after_failure": state_failed, "ledger_rows_after_failure": rows_failed,
                        "state_after_retry": retried["state"], "state_after_reapproval": final_state, "ledger_rows_after_retry": len(sb.ledger_rows()), "planned_payments": planned,
                        "service_execute_calls": proxy.execute_calls, "second_retry_refused": werr(again_exc),
                        "run_key_equals_workflow_id": run_keys_ok(sb, wid), **j}
            sc.record(f"execution_{label}_retry_is_idempotent",
                      ("the payments were committed but the call failed: retry reconciles from the ledger and makes no service.execute call, no second payment"
                       if mode == "after" else
                       "the failure happened before anything was paid: the failure revoked the approval, retry re-plans, a fresh approval is needed, then it executes once with the same run key; exactly one payment per planned invoice")
                      + "; the final ledger is optimal and violates no limit",
                      observed, exc is not None and state_failed == "failed" and rows_failed == expected_rows and final_state == "completed"
                      and len(sb.ledger_rows()) == planned and proxy.execute_calls == (1 if mode == "after" else 2)
                      and again_exc is not None and observed["run_key_equals_workflow_id"] and valid(j))
    with sc.guard("payment_execution_failed_event"), Sandbox(require_approval=True) as sb:
        wf = make_wf(sb, agent_of(ctx))
        w = reach(wf)
        wid = w.get("workflow_id", "")
        wf.approve(wid, APPROVER)
        _, event, w2 = fire(wf, "payment_execution_failed", {"workflow_id": wid, "reason": "bank rejected the sandbox transfer"})
        w2 = w2 or {}
        w2_id = w2.get("workflow_id", "")
        failed = get(wf, wid)
        _, exec_exc = attempt(wf.execute, wid)
        _, retry_exc = attempt(wf.retry, wid)
        rows_failed = len(sb.ledger_rows())
        _, bogus, _ = fire(wf, "payment_execution_failed", {"workflow_id": "no-such-workflow", "reason": "x"})
        _, unapproved_exc = attempt(wf.execute, w2_id)
        snap = snapshot(sb)
        wf.approve(w2_id, APPROVER)
        wf.execute(w2_id)
        j = judge(sb, snap)
        observed = {"event_status": (event or {}).get("status"), "failed_workflow_state": failed["state"],
                    "error_code": (failed.get("error") or {}).get("code"), "execute_failed_workflow_error": werr(exec_exc),
                    "retry_failed_workflow_error": werr(retry_exc), "ledger_rows_while_failed": rows_failed,
                    "unknown_workflow_event": {"status": (bogus or {}).get("status"), "reason": (bogus or {}).get("reason")},
                    "replanned_workflow_state": w2.get("state"), "replanned_execute_unapproved_error": werr(unapproved_exc),
                    "replanned_final_state": get(wf, w2_id)["state"], "paid_only_under_replanned_workflow": run_keys_ok(sb, w2_id), **j}
        sc.record("payment_execution_failed_event",
                  "an external 'payment execution failed' report moves the approved workflow to failed (nothing paid, cannot execute or retry because a newer workflow "
                  "replaced it); the event's own workflow replans and needs a fresh approval; a report for an unknown workflow is rejected; the replanned workflow pays once",
                  observed, (event or {}).get("status") == "processed" and failed["state"] == "failed" and exec_exc is not None and retry_exc is not None
                  and rows_failed == 0 and (bogus or {}).get("status") == "rejected" and w2.get("state") == "awaiting_authorization"
                  and code_of(unapproved_exc) == "approval_required" and observed["replanned_final_state"] == "completed"
                  and observed["paid_only_under_replanned_workflow"] and valid(j))
    with sc.guard("crash_during_investigation_recovers_without_double_applying"), Sandbox(require_approval=True) as sb:
        store = store_path(sb)
        wf = make_wf(sb, CrashingAgent(), store)
        cash0 = sb.state_row()["cash_cents"]
        sub = wf.submit_event("customer_payment_received", {"amount_cents": 250_000, "reference": "eval-crash"})
        _, crash = crashed(wf.process_pending)
        cash_after_crash = sb.state_row()["cash_cents"]
        wf.close()
        wf2 = make_wf(sb, agent_of(ctx), store)
        event = wf2.get_event(sub["event_id"])
        workflows = wf2.list_workflows()
        observed = {"process_died": type(crash).__name__ if crash else None, "cash_delta_before_restart_cents": cash_after_crash - cash0,
                    "recovered_workflows": len(wf2.recovered), "event_status_after_restart": event["status"],
                    "workflow_states": [w["state"] for w in workflows], "cash_delta_after_restart_cents": sb.state_row()["cash_cents"] - cash0,
                    "ledger_rows": len(sb.ledger_rows())}
        wf2.close()
        sc.record("crash_during_investigation_recovers_without_double_applying",
                  "the process dies after the event's effect was applied but during investigation: after restart the receipt is applied exactly once (+$2,500.00), "
                  "the event is finished, the workflow reaches awaiting_authorization, and nothing is paid",
                  observed, isinstance(crash, _Crash) and observed["cash_delta_before_restart_cents"] == 250_000 and observed["cash_delta_after_restart_cents"] == 250_000
                  and event["status"] == "processed" and [w["state"] for w in workflows] == ["awaiting_authorization"] and not observed["ledger_rows"])
    with sc.guard("crash_mid_execution_resolved_from_ledger"), Sandbox(require_approval=True) as sb:
        store = store_path(sb)
        proxy = CrashingService(sb.service, "after", _Crash)
        wf = make_wf(sb, agent_of(ctx), store, service=proxy)
        w = reach(wf)
        wid = w.get("workflow_id", "")
        snap = snapshot(sb)
        wf.approve(wid, APPROVER)
        _, crash = crashed(wf.execute, wid)
        state_at_crash, rows_at_crash = get(wf, wid)["state"], len(sb.ledger_rows())
        wf.close()
        wf2 = make_wf(sb, agent_of(ctx), store)  # recover() runs on construction
        after = get(wf2, wid)
        replay = wf2.execute(wid)
        j = judge(sb, snap)
        planned = len(w["plan_summary"]["payments"])
        observed = {"process_died": type(crash).__name__ if crash else None, "state_at_crash": state_at_crash, "ledger_rows_at_crash": rows_at_crash,
                    "recovered_workflows": len(wf2.recovered), "state_after_restart": after["state"], "ledger_rows_after_restart": len(sb.ledger_rows()),
                    "planned_payments": planned, "execute_after_restart_replayed": replay["replayed"],
                    "run_key_equals_workflow_id": run_keys_ok(sb, wid), **j}
        wf2.close()
        sc.record("crash_mid_execution_resolved_from_ledger",
                  "the process dies after payments were committed but before the workflow recorded completion: on restart the workflow is resolved from the ledger "
                  "(completed), the payments are not repeated, and executing again replays",
                  observed, isinstance(crash, _Crash) and state_at_crash == "executing" and rows_at_crash == planned and wid in wf2.recovered
                  and after["state"] == "completed" and len(sb.ledger_rows()) == planned and replay["replayed"] is True
                  and observed["run_key_equals_workflow_id"] and valid(j))


WORKFLOW_HOOKS: dict[str, Callable[[Ctx, Scenario], None]] = {
    "duplicate_invoices": duplicate_invoices,
    "duplicate_business_events": duplicate_business_events,
    "duplicate_execution_requests": duplicate_execution_requests,
    "missing_evidence": missing_evidence,
    "conflicting_source_evidence": conflicting_evidence,
    "unexpected_payroll_obligations": payroll,
    "delayed_customer_receipts": receipts,
    "stale_payment_plans": lambda ctx, sc: (event_matrix(ctx, sc, approved=False), out_of_band(ctx, sc)),
    "invalidated_approvals": lambda ctx, sc: (event_matrix(ctx, sc, approved=True), closed_workflow_approvals(ctx, sc)),
    "llm_timeout_api_failure": llm_failures,
}


def run_hook(scenario_id: str, ctx: Ctx, sc: Scenario) -> None:
    """Run the Workflow-dependent cases of one scenario, or record them as not applicable if the Workflow is absent."""
    hook = WORKFLOW_HOOKS.get(scenario_id)
    if hook is None:
        return
    if workflow_class() is None:
        sc.na(f"workflow_cases_{scenario_id}", "cashpilot.workflow.WorkflowEngine")
        return
    missing = [n for n in TREASURY_METHODS if not callable(getattr(CashPilotService, n, None))]
    if missing:
        sc.na(f"workflow_cases_{scenario_id}", "Treasury." + ", Treasury.".join(missing),
              "the WorkflowEngine refuses a service without these methods")
        return
    hook(ctx, sc)
