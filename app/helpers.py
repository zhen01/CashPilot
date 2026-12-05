"""Pure helpers for the Streamlit app (no Streamlit imports, easy to unit test)."""

from __future__ import annotations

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
