"""The single swap point between stubs and the real Engine/Agent streams.

The app imports only the functions below. Real classes are used when importable;
otherwise (or when ``CASHPILOT_FORCE_STUBS=1``) the stubs in ``app/stubs.py`` are
used. Nothing here keeps state: credentials are passed per call and never stored.

BYOK safety: the server environment's ``OPENAI_API_KEY`` is never used. Live mode
only ever receives the key a user typed into their own session.
"""

from __future__ import annotations

import importlib
import inspect
import os
from dataclasses import dataclass
from typing import Any

import stubs


@dataclass(frozen=True)
class Connection:
    """Outcome of a connection test (mirrors ``cashpilot.agent.ConnectionResult``)."""

    ok: bool
    code: str
    message: str = ""


def _force_stubs() -> bool:
    return os.environ.get("CASHPILOT_FORCE_STUBS", "").lower() in {"1", "true", "yes"}


def _agent_module() -> Any | None:
    if _force_stubs():
        return None
    try:
        return importlib.import_module("cashpilot.agent")
    except ImportError:
        return None


def _has_byok(module: Any | None) -> bool:
    return module is not None and all(hasattr(module, n) for n in ("build_agent", "test_connection", "SUPPORTED_MODELS"))


def _service_kwargs(cls: Any) -> dict[str, Any]:
    """Ask for approval enforcement when this Engine version supports it (audit contract)."""
    try:
        params = inspect.signature(cls).parameters
    except (TypeError, ValueError):
        return {}
    return {"require_approval": True} if "require_approval" in params else {}


def make_service() -> tuple[Any, str]:
    """Return ``(service, backend)`` where backend is ``"engine"`` or ``"stub"``."""
    if not _force_stubs():
        try:
            from cashpilot.service import CashPilotService  # type: ignore[import-not-found]
        except ImportError:
            pass
        else:
            return CashPilotService(**_service_kwargs(CashPilotService)), "engine"
    return stubs.StubService(), "stub"


def agent_kind() -> str:
    """``"agent"`` when the real agent package is importable, else ``"stub"``."""
    return "agent" if _agent_module() is not None else "stub"


def byok_available() -> bool:
    """True when the real agent exposes the BYOK interface (build_agent kwargs, test_connection, SUPPORTED_MODELS)."""
    return _has_byok(_agent_module())


def supported_models() -> tuple[str, ...]:
    module = _agent_module()
    return tuple(module.SUPPORTED_MODELS) if _has_byok(module) else ()


def make_agent(api_key: str | None = None, model: str | None = None) -> tuple[Any, str]:
    """Return ``(agent, backend)``. Without ``api_key`` this is always the offline replay agent."""
    module = _agent_module()
    if module is None:
        delay = float(os.environ.get("CASHPILOT_TRACE_DELAY", "0.12"))
        return stubs.StubAgent(delay_seconds=delay), "stub"
    if _has_byok(module):
        if api_key:
            return module.build_agent(api_key=api_key, model=model, allow_env=False), "agent"
        return module.build_agent(allow_env=False), "agent"
    # Older agent without BYOK: build_agent() would read the server env, so use replay directly.
    return module.ReplayAgent(), "agent"


def check_connection(api_key: str, model: str) -> Connection:
    """Test an OpenAI key. Never raises and never echoes the key."""
    module = _agent_module()
    if not _has_byok(module):
        return Connection(False, "unavailable", "Live LLM is not available in this build.")
    try:
        result = module.test_connection(api_key, model)
    except Exception:  # noqa: BLE001 - never leak exception text that might carry the key
        return Connection(False, "unknown", "")
    return Connection(bool(getattr(result, "ok", False)), str(getattr(result, "code", "unknown")), "")


def make_workflow(service: Any, agent: Any) -> tuple[Any | None, str]:
    """Create this session's workflow engine, or ``(None, reason)`` when the build lacks it.

    The reason is one of ``"stubs"``, ``"no_workflow_module"`` or ``"no_treasury"`` so the UI can say so
    honestly instead of showing mock data.
    """
    if _force_stubs():
        return None, "stubs"
    try:
        engine_cls = importlib.import_module("cashpilot.workflow").WorkflowEngine
    except (ImportError, AttributeError):
        return None, "no_workflow_module"
    from cashpilot.contracts import Treasury

    if not isinstance(service, Treasury):
        return None, "no_treasury"
    return engine_cls(service, agent), "engine"


def eval_runner() -> Any | None:
    """``cashpilot.evals.run_evaluation`` when available, else None."""
    if _force_stubs():
        return None
    try:
        return importlib.import_module("cashpilot.evals").run_evaluation
    except (ImportError, AttributeError):
        return None
