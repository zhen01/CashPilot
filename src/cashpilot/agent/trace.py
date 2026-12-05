"""Trace collection shared by both agents."""

from __future__ import annotations

from typing import Callable

from ..contracts import JsonDict, TraceEvent, TraceKind


class Tracer:
    """Numbers events, stores them, and forwards each one synchronously to the UI."""

    def __init__(self, on_event: Callable[[TraceEvent], None] | None = None):
        self._on_event = on_event
        self.events: list[TraceEvent] = []
        self.warnings: list[str] = []

    def emit(self, kind: TraceKind, content: str, tool: str | None = None,
             arguments: JsonDict | None = None) -> TraceEvent:
        event = TraceEvent(step=len(self.events) + 1, kind=kind, content=content,
                           tool=tool, arguments=dict(arguments or {}))
        self.events.append(event)
        if self._on_event is not None:
            self._on_event(event)
        return event

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        self.emit("warning", message)
