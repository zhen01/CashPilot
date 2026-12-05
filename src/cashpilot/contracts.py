"""Shared interfaces between the three CashPilot workstreams.

LEAD-OWNED. Do not edit from a workstream branch; open a change request in
TASKS.md instead. All values crossing these boundaries are JSON-safe
(dict/list/str/int/bool/None). Money is always integer cents.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Literal, Protocol, runtime_checkable

from .engine import Requirement

JsonDict = dict[str, Any]
TraceKind = Literal["thought", "tool_call", "tool_result", "requirement", "warning", "final"]

READ_ONLY_TOOL_NAMES = (
    "get_cash_position",
    "list_outstanding_invoices",
    "get_payment_policy",
    "list_documents",
    "read_document",
    "search_documents",
    "get_ledger",
)


@dataclass(frozen=True)
class TraceEvent:
    """One step of agent activity, rendered live by the UI."""

    step: int
    kind: TraceKind
    content: str
    tool: str | None = None
    arguments: JsonDict = field(default_factory=dict)
    call_id: str | None = None  # links a tool_call to its tool_result

    def to_dict(self) -> JsonDict:
        return asdict(self)


@dataclass(frozen=True)
class AgentResult:
    """Agent output. Requirements are proposals only; the engine decides."""

    requirements: tuple[Requirement, ...]
    trace: tuple[TraceEvent, ...]
    mode: Literal["llm", "replay"]
    warnings: tuple[str, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> JsonDict:
        return {
            "requirements": [asdict(r) for r in self.requirements],
            "trace": [e.to_dict() for e in self.trace],
            "mode": self.mode,
            "warnings": list(self.warnings),
        }


@runtime_checkable
class ReadOnlyTools(Protocol):
    """The seven tools the agent may call. No method mutates state."""

    def get_cash_position(self) -> JsonDict: ...
    def list_outstanding_invoices(self) -> list[JsonDict]: ...
    def get_payment_policy(self) -> JsonDict: ...
    def list_documents(self) -> list[JsonDict]: ...
    def read_document(self, document_id: str) -> JsonDict: ...
    def search_documents(self, query: str) -> list[JsonDict]: ...
    def get_ledger(self) -> list[JsonDict]: ...


@runtime_checkable
class Service(ReadOnlyTools, Protocol):
    """Facade the UI calls. Implemented by cashpilot.service.CashPilotService."""

    def reset(self) -> None: ...
    def list_scenarios(self) -> list[JsonDict]: ...
    def apply_scenario(self, name: str) -> JsonDict: ...
    def plan(self, requirements: list[Requirement]) -> JsonDict: ...
    def execute(self, plan_id: str, run_key: str) -> JsonDict: ...
    def explain_plan(self, plan_id: str) -> JsonDict: ...


@runtime_checkable
class Agent(Protocol):
    """Implemented by cashpilot.agent.build_agent() (LLM or offline replay)."""

    def run(
        self,
        tools: ReadOnlyTools,
        on_event: Callable[[TraceEvent], None] | None = None,
    ) -> AgentResult: ...


@runtime_checkable
class Auditable(Protocol):
    """Optional audit capability (see AGENTS.md, 'Audit trail contract').

    Implemented by cashpilot.service.CashPilotService. The UI must degrade
    gracefully (hide audit views) when a Service does not implement it.
    """

    def begin_run(self, trigger: str = "manual", actor: str = "demo-session") -> str: ...
    def tools_for_run(self, run_id: str) -> ReadOnlyTools: ...
    def record_agent_result(self, run_id: str, result: AgentResult) -> None: ...
    def approve(self, plan_id: str, approver: str) -> JsonDict: ...
    def audit_events(self, run_id: str | None = None) -> list[JsonDict]: ...
    def verify_audit(self) -> JsonDict: ...
    def export_audit(self) -> str: ...
    def decision_passport(self, payment_id: int) -> JsonDict: ...
