"""Trace collection shared by both agents."""

from __future__ import annotations

from typing import Callable

from ..contracts import JsonDict, TraceEvent, TraceKind
from .connection import scrub


def _scrub_value(value, secrets):
    if isinstance(value, str):
        return scrub(value, secrets)
    if isinstance(value, dict):
        return {k: _scrub_value(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_value(v, secrets) for v in value]
    return value


class Tracer:
    """Numbers events, stores them, and forwards each one synchronously to the UI."""

    def __init__(self, on_event: Callable[[TraceEvent], None] | None = None):
        self._on_event = on_event
        self.events: list[TraceEvent] = []
        self.warnings: list[str] = []
        self._calls = 0
        self.secrets: tuple[str, ...] = ()  # strings that must never reach an event or warning

    def new_call_id(self) -> str:
        """Deterministic id, unique within this run, shared by a tool_call and its result or error."""
        self._calls += 1
        return f"call-{self._calls}"

    def emit(self, kind: TraceKind, content: str, tool: str | None = None,
             arguments: JsonDict | None = None, call_id: str | None = None) -> TraceEvent:
        event = TraceEvent(step=len(self.events) + 1, kind=kind, content=scrub(content, self.secrets),
                           tool=tool, arguments=_scrub_value(dict(arguments or {}), self.secrets), call_id=call_id)
        self.events.append(event)
        if self._on_event is not None:
            self._on_event(event)
        return event

    def warn(self, message: str, call_id: str | None = None) -> None:
        """Record a warning; pass call_id when it reports a failed tool call."""
        message = scrub(message, self.secrets)
        self.warnings.append(message)
        self.emit("warning", message, call_id=call_id)
