"""Pure helpers for the Streamlit app (no Streamlit imports, easy to unit test)."""

from __future__ import annotations

import re
from typing import Any

def dollars(cents: int | None) -> str:
    """Format integer cents as dollars, e.g. ``1335000 -> '$13,350.00'``."""
    if cents is None:
        return "-"
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(int(cents)), 100)
    return f"{sign}${whole:,}.{frac:02d}"


class ReadOnlyView:
    """Exposes only the seven read-only tools of a service to the agent."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def get_cash_position(self) -> dict:
        return self._service.get_cash_position()

    def list_outstanding_invoices(self) -> list[dict]:
        return self._service.list_outstanding_invoices()

    def get_payment_policy(self) -> dict:
        return self._service.get_payment_policy()

    def list_documents(self) -> list[dict]:
        return self._service.list_documents()

    def read_document(self, document_id: str) -> dict:
        return self._service.read_document(document_id)

    def search_documents(self, query: str) -> list[dict]:
        return self._service.search_documents(query)

    def get_ledger(self) -> list[dict]:
        return self._service.get_ledger()


def payment_rows(plan: dict) -> list[dict]:
    return [
        {
            "Invoice": p["invoice_id"],
            "Vendor": p["vendor"],
            "Face": dollars(p["face_cents"]),
            "Discount": dollars(p["discount_cents"]),
            "Pay": dollars(p["amount_cents"]),
            "Avoided cost": dollars(p["avoided_cost_cents"]),
            "Document": p["document_id"],
        }
        for p in plan["payments"]
    ]


def deferred_rows(plan: dict) -> list[dict]:
    return [{"Invoice": d["invoice_id"], "Vendor": d["vendor"], "Why not paid": d["reason"]} for d in plan["deferred"]]


def ledger_rows(ledger: list[dict]) -> list[dict]:
    return [
        {
            "Invoice": r["invoice_id"],
            "Amount": dollars(r["amount_cents"]),
            "Cash after": dollars(r["balance_after_cents"]),
            "Sandbox": "yes" if r["sandbox"] else "NO",
            "Idempotency key": r["idempotency_key"],
        }
        for r in ledger
    ]


def plan_is_current(plan: dict, position: dict) -> bool:
    """A plan is only valid for the financial state it was computed from."""
    keys = ("as_of", "cash_cents", "reserve_cents", "upcoming_obligation_cents")
    return all(plan[k] == position[k] for k in keys)


def run_key_for(plan_id: str) -> str:
    """Stable per plan, so a double click replays instead of paying twice."""
    return f"ui-{plan_id}"


# --- mode, trust and explanation helpers --------------------------------------
# kind (theme banner class), title, explanation. Static strings only.
MODE_BANNERS = {
    "llm": ("llm", "LIVE LLM", "A language model is reading the documents through read-only tools. "
            "It only proposes requirements; the deterministic engine decides every amount."),
    "replay": ("replay", "OFFLINE REPLAY", "Deterministic parsing, not an LLM: no API key is set or the LLM is unavailable. "
               "It still calls the read-only tools and emits a real trace."),
    "stub": ("stub", "STUB (canned)", "The real agent is not wired in. A canned trace is replayed for demo purposes."),
}

TRUST_LABELS = {"verified": "verified", "corroborated": "corroborated", "unverified": "unverified, ignored"}

CONNECTION_MESSAGES = {
    "ok": ("success", "Connection successful. The key works with the selected model."),
    "empty_key": ("warning", "Enter an API key first."),
    "invalid_key": ("error", "OpenAI rejected this key. Check that it is correct and still active."),
    "permission_denied": ("error", "This key is not permitted to use that model or project."),
    "model_not_found": ("error", "This key cannot access the selected model. Pick another model."),
    "rate_limited": ("warning", "Rate limit or quota reached on this OpenAI account. Try again later or check billing."),
    "timeout": ("warning", "OpenAI did not respond in time. Try again."),
    "network": ("warning", "Could not reach OpenAI. Check the network connection."),
    "unavailable": ("info", "Live LLM is not available in this build; offline replay is used."),
}
_UNKNOWN_CONNECTION = ("error", "The connection test failed for an unexpected reason.")

_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")


def connection_message(code: str) -> tuple[str, str]:
    """(streamlit level, friendly text) for a ConnectionResult code. Never uses raw exception text."""
    return CONNECTION_MESSAGES.get(code, _UNKNOWN_CONNECTION)


def scrub(text: Any, key: str | None = None) -> str:
    """Redact the user's API key (and anything shaped like one) from text before display."""
    out = str(text)
    if key:
        out = out.replace(key, "[redacted]")
    return _KEY_LIKE.sub("[redacted]", out)


def scrub_obj(value: Any, key: str | None = None) -> Any:
    if isinstance(value, str):
        return scrub(value, key)
    if isinstance(value, dict):
        return {k: scrub_obj(v, key) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_obj(v, key) for v in value]
    return value


def trust_map(documents: list[dict]) -> dict[str, str]:
    """document_id -> trust; a missing or unknown level fails closed to 'unverified'."""
    return {d["document_id"]: ("verified" if d.get("trust") == "verified" else "unverified") for d in documents}


def requirement_trust(requirement: Any, trust: dict[str, str]) -> str:
    """One of: verified, corroborated, unverified (an unverified claim is quarantined and ignored)."""
    if trust.get(requirement.document_id, "unverified") == "verified":
        return "verified"
    by = getattr(requirement, "corroborated_by", None)
    if by and trust.get(by) == "verified":
        return "corroborated"
    return "unverified"


def deferred_label(reason: str) -> str:
    low = reason.lower()
    if low.startswith("unverified source"):
        return "Unverified source, ignored"
    if low.startswith("over capacity"):
        return "Not enough spendable cash"
    if low.startswith("over single-payment"):
        return "Above the single-payment limit"
    if low.startswith("no avoidable cost"):
        return "Nothing to gain by paying now"
    return "Deferred"


def cash_chart_rows(plan: dict) -> list[dict]:
    """Before/after cash picture in dollars; numbered labels keep the bars in story order."""
    d = lambda c: c / 100  # noqa: E731
    return [
        {"Item": "1. Cash now", "USD": d(plan["cash_cents"])},
        {"Item": "2. Reserve (protected)", "USD": d(plan["reserve_cents"])},
        {"Item": "3. Obligations (protected)", "USD": d(plan["upcoming_obligation_cents"])},
        {"Item": "4. Plan payments", "USD": d(plan["total_cents"])},
        {"Item": "5. Cash after plan", "USD": d(plan["cash_after_cents"])},
    ]


def payment_breakdown(p: dict, discount: dict | None) -> str:
    """face -> discount -> amount in plain language."""
    if p["discount_cents"] > 0:
        pct = f"{discount['percent']}% " if discount and discount.get("percent") is not None else ""
        by = f" if paid by {discount['deadline']}" if discount and discount.get("deadline") else ""
        return (f"{dollars(p['face_cents'])} face − {dollars(p['discount_cents'])} {pct}early-payment discount{by} "
                f"= **{dollars(p['amount_cents'])}**")
    return f"{dollars(p['face_cents'])} face, no discount = **{dollars(p['amount_cents'])}**"


def payment_reason(p: dict) -> str:
    parts = []
    if p["discount_cents"] > 0:
        parts.append(f"saves {dollars(p['discount_cents'])} through a documented discount")
    other = p["avoided_cost_cents"] - p["discount_cents"]
    if other > 0:
        parts.append(f"avoids {dollars(other)} in documented late fees or operational loss")
    return "Paid now because it " + " and ".join(parts) + "." if parts else "Paid now."


def friendly_engine_error(label: str, message: str) -> str:
    """Readable text for engine rejections; unknown messages are passed through unchanged."""
    low = message.lower()
    if "approval required" in low:
        return (f"{label} blocked: this plan has no recorded approval. Approve the plan first. "
                "The attempt was recorded in the audit trail.")
    if "changed" in low and "evidence" in low or "missing required evidence" in low or "source document" in low:
        return (f"{label} blocked: a source document changed or went missing since the plan was made. "
                "The attempt was recorded in the audit trail. Run the agent and plan again.")
    if "stale" in low:
        return f"{label} blocked: the plan is stale because the financial state changed. Create a new plan."
    return f"{label} was rejected by the engine: {message}"


# --- treasury workspace helpers ------------------------------------------------
import json  # noqa: E402
import os  # noqa: E402
from decimal import Decimal, InvalidOperation  # noqa: E402
from pathlib import Path  # noqa: E402

EVAL_MODES = ("engine", "replay", "live")

STATE_LABELS = {
    "received": "Received", "investigating": "Investigating", "validating_evidence": "Validating evidence",
    "optimizing": "Optimizing", "validating_policy": "Validating policy",
    "awaiting_authorization": "Awaiting authorization", "executing": "Executing", "reconciling": "Reconciling",
    "completed": "Completed", "needs_review": "Needs review", "failed": "Failed", "superseded": "Superseded",
    "rejected": "Rejected",
}
# state -> theme pill kind
STATE_KINDS = {
    "completed": "ok", "awaiting_authorization": "warn", "needs_review": "warn", "failed": "bad", "rejected": "bad",
    "superseded": "neutral",
}
ATTENTION_STATES = ("awaiting_authorization", "needs_review", "failed")


def state_label(state: str | None) -> str:
    return STATE_LABELS.get(str(state), str(state or "unknown"))


def state_kind(state: str | None) -> str:
    return STATE_KINDS.get(str(state), "neutral")


def to_cents(amount: Any) -> int:
    """Dollar amount (number or text) to integer cents without float error; raises ValueError if invalid."""
    try:
        value = Decimal(str(amount).replace(",", "").replace("$", "").strip())
    except InvalidOperation as exc:
        raise ValueError("enter a dollar amount like 1200.00") from exc
    if value < 0 or value != value.quantize(Decimal("0.01")):
        raise ValueError("amount must be a non-negative dollar amount with at most two decimals")
    return int(value * 100)


def eval_dir() -> Path:
    override = os.environ.get("CASHPILOT_EVAL_DIR")
    return Path(override) if override else Path(__file__).resolve().parents[1] / "eval_results"


def load_eval_results(directory: Path | None = None) -> dict[str, dict]:
    """Read ``eval_results/<mode>.json`` files produced by the harness. Missing mode => ``{"status": "not_run"}``.

    Nothing is synthesized: a file that cannot be parsed is reported as unreadable, not replaced.
    """
    directory = directory or eval_dir()
    results: dict[str, dict] = {}
    for mode in EVAL_MODES:
        path = directory / f"{mode}.json"
        if not path.is_file():
            results[mode] = {"status": "not_run"}
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            results[mode] = {"status": "unreadable", "path": str(path)}
            continue
        results[mode] = data if isinstance(data, dict) else {"status": "unreadable", "path": str(path)}
    return results


def latest_plan_event(events: list[dict], plan_id: str | None) -> dict | None:
    """The most recent recorded ``plan_created`` audit event for a plan id."""
    if not plan_id:
        return None
    return next((e for e in reversed(events) if e.get("event_type") == "plan_created" and e.get("plan_id") == plan_id), None)


WORKFLOW_ERRORS = {
    "approval_required": "this plan has no valid approval. Approve the exact plan first; nothing was paid.",
    "approval_invalidated": "the approval no longer applies to the current plan because inputs changed. Nothing was paid; "
                            "regenerate the plan and approve it again.",
    "plan_stale": "the financial state changed after this plan was created. Nothing was paid; retry the workflow to replan.",
    "evidence_changed": "a source document changed since planning. Nothing was paid; retry the workflow to replan.",
    "missing_evidence": "required evidence is missing for a planned payment. Nothing was paid.",
    "reserve_breach": "the payment would breach the protected cash reserve. Nothing was paid.",
    "unverified_source": "a payment rests on an unverified source. Nothing was paid.",
    "reconciliation_failed": "the ledger does not match the approved plan after execution. Manual review is needed.",
    "partial_execution": "the ledger holds only some of the planned payments. Manual review is needed; nothing was re-paid.",
    "execution_error": "the sandbox execution failed. Cash is unchanged.",
}


def friendly_workflow_error(label: str, message: str) -> str:
    """Readable text for workflow/engine rejections. Messages start with a stable code (``plan_stale: ...``)."""
    text = str(message)
    match = re.match(r"^([a-z_ ]+?)(?: \(([a-z_]+)\))?:\s*(.*)$", text, re.DOTALL)
    if match:
        code = match.group(2) or match.group(1)
        detail = match.group(3)
        if code in WORKFLOW_ERRORS:
            suffix = f" ({detail})" if detail and match.group(1) not in WORKFLOW_ERRORS else ""
            return f"{label} blocked ({code}): {WORKFLOW_ERRORS[code]}{suffix}"
    if "has replaced this one" in text:
        return f"{label} blocked: a newer workflow has replaced this one. {text}"
    return friendly_engine_error(label, text)
