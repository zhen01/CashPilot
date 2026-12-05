"""Test support for the Workflow stream: self-contained data worlds, test agents and audit helpers.

Everything runs against the REAL ``CashPilotService`` (the Treasury shim used before the Engine merge is gone).
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import AgentResult
from cashpilot.engine import DATA_DIR
from cashpilot.service import CashPilotService

SENTINEL = "sk-test-SECRET123"


# ----- world builders -----------------------------------------------------------------------------------------

def contract(invoice_id: str, due: str, fee: int = 100, loss: int = 0, discount: tuple[str, int] | None = None) -> str:
    """A document sentence set in the format the engine and the agents parse."""
    parts = [f"Invoice {invoice_id} is due {due}.", f"Late payment incurs a ${fee} fee."]
    if loss:
        parts.append(f"Skipping this payment is estimated to cause ${loss:,} in operational loss.")
    if discount:
        parts.append(f"Payment by {discount[0]} receives a {discount[1]}% discount.")
    return f"# Contract for {invoice_id} (synthetic)\n\n" + " ".join(parts) + "\n"


def build_world(root: Path, *, documents: dict[str, str] | None = None, verified: set[str] | None = None,
                invoices: list[tuple[str, str, int]] | None = None, cash_cents: int = 2_500_000,
                reserve_cents: int = 1_000_000, max_single_cents: int = 1_000_000) -> Path:
    """Write a self-contained data dir (documents, sources.json, seed.json). No arguments => copy of data/."""
    root.mkdir(parents=True, exist_ok=True)
    if documents is None and invoices is None:
        shutil.copytree(DATA_DIR / "documents", root / "documents", dirs_exist_ok=True)
        shutil.copy(DATA_DIR / "sources.json", root / "sources.json")
        shutil.copy(DATA_DIR / "seed.json", root / "seed.json")
        return root
    (root / "documents").mkdir(exist_ok=True)
    for name, text in (documents or {}).items():
        (root / "documents" / name).write_text(text)
    sources = {name: {"trust": "verified", "kind": "contract"} for name in (verified or set())}
    (root / "sources.json").write_text(json.dumps(sources))
    seed = {"as_of": "2026-12-05", "cash_cents": cash_cents, "minimum_reserve_cents": reserve_cents,
            "max_single_payment_cents": max_single_cents, "upcoming_obligation_cents": 0,
            "invoices": [{"id": i, "vendor": v, "face_cents": f} for i, v, f in (invoices or [])]}
    (root / "seed.json").write_text(json.dumps(seed))
    return root


def make_service(tmp_path: Path, *, db_path: str | None = None, **world) -> CashPilotService:
    """Real service (approval required) over a self-contained test world; ``data/`` is never written."""
    return CashPilotService(db_path or ":memory:", data_dir=build_world(tmp_path / "data", **world), require_approval=True)


# ----- agents -------------------------------------------------------------------------------------------------

class RecordingAgent(ReplayAgent):
    """Replay agent that records the Phase 6 ``context`` of every call and can fail on demand."""

    def __init__(self, fail_times: int = 0, exc: BaseException | None = None):
        super().__init__()
        self.contexts: list = []
        self.fail_times = fail_times
        self.exc = exc or RuntimeError("agent exploded")

    def run(self, tools, on_event=None, context=None):
        self.contexts.append(context)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.exc
        return super().run(tools, on_event, context)


class TamperingAgent(RecordingAgent):
    """Proposes a late fee that its cited document does not support for one invoice."""

    def __init__(self, invoice_id: str = "SOFT-001"):
        super().__init__()
        self.invoice_id = invoice_id

    def run(self, tools, on_event=None, context=None):
        result = super().run(tools, on_event, context)
        reqs = tuple(replace(r, late_fee_cents=r.late_fee_cents + 100) if r.invoice_id == self.invoice_id else r
                     for r in result.requirements)
        return AgentResult(reqs, result.trace, result.mode, result.warnings)


class NoContextAgent:
    """An agent from before Phase 6: run(tools, on_event) only."""

    def __init__(self):
        self._inner = ReplayAgent()

    def run(self, tools, on_event=None):
        return self._inner.run(tools, on_event)


class FakeLLMAgent(ReplayAgent):
    """Requested as live (mode attribute 'llm'); either answers as llm or falls back to replay with a warning."""

    mode = "llm"

    def __init__(self, fallback: str | None = None):
        super().__init__()
        self.fallback = fallback

    def run(self, tools, on_event=None, context=None):
        result = ReplayAgent.run(self, tools, on_event, context)
        if self.fallback is None:
            return AgentResult(result.requirements, result.trace, "llm", result.warnings)
        return AgentResult(result.requirements, result.trace, "replay",
                           (f"LLM unavailable (timeout): {self.fallback}", *result.warnings))


class EmptyAgent:
    """An agent whose run produced nothing (e.g. it failed internally and returned no requirements)."""

    def __init__(self, warning: str = "Replay agent stopped: RuntimeError: boom"):
        self.warning = warning

    def run(self, tools, on_event=None, context=None):
        return AgentResult((), (), "replay", (self.warning,))


class Crash(BaseException):
    """Simulates the process dying mid-operation (not an Exception, so nothing in the workflow swallows it)."""


# ----- helpers ------------------------------------------------------------------------------------------------

def transitions_in_audit(service, workflow_id: str) -> list[dict]:
    return [e for e in service.audit_events() if e["event_type"] == "workflow_transition"
            and e["inputs"].get("workflow_id") == workflow_id]


def audit_types(service) -> list[str]:
    return [e["event_type"] for e in service.audit_events()]


def paid_invoice_ids(service) -> list[str]:
    return [row["invoice_id"] for row in service.get_ledger()]
