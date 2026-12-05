"""The single swap point between stubs and the real Engine/Agent streams.

The app imports only ``make_service`` and ``make_agent`` from here. Real classes
are used when importable; otherwise (or when ``CASHPILOT_FORCE_STUBS=1``) the
stubs in ``app/stubs.py`` are used.
"""

from __future__ import annotations

import os
from typing import Any

import stubs


def _force_stubs() -> bool:
    return os.environ.get("CASHPILOT_FORCE_STUBS", "").lower() in {"1", "true", "yes"}


def make_service() -> tuple[Any, str]:
    """Return ``(service, backend)`` where backend is ``"engine"`` or ``"stub"``."""
    if not _force_stubs():
        try:
            from cashpilot.service import CashPilotService  # type: ignore[import-not-found]
        except ImportError:
            pass
        else:
            return CashPilotService(), "engine"
    return stubs.StubService(), "stub"


def make_agent() -> tuple[Any, str]:
    """Return ``(agent, backend)`` where backend is ``"agent"`` or ``"stub"``."""
    if not _force_stubs():
        try:
            from cashpilot.agent import build_agent  # type: ignore[import-not-found]
        except ImportError:
            pass
        else:
            return build_agent(), "agent"
    delay = float(os.environ.get("CASHPILOT_TRACE_DELAY", "0.12"))
    return stubs.StubAgent(delay_seconds=delay), "stub"
