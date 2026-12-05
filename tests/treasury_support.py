"""Test-only shim for the one Phase 6 backend that is not in this tree yet: Evals (ws/evals).

Treasury (Engine) and Workflow are REAL. ``install`` adds a ``cashpilot.evals.run_evaluation`` stand-in that writes a small
result file after really planning the seed books, and only if the real module is absent. Drop it once ws/evals merges.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

from cashpilot.agent import ReplayAgent
from cashpilot.engine import load_requirements
from cashpilot.service import CashPilotService as RealService


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _spec_present(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ValueError, ImportError):  # a shim module injected into sys.modules has no spec
        return False


# Decided once at import, before any shim is injected.
_REAL_EVALS = _spec_present("cashpilot.evals")


def real_evals_available() -> bool:
    return _REAL_EVALS


# --------------------------------------------------------------------------------------------
def shim_run_evaluation(mode, *, api_key=None, model=None, out_dir="eval_results", seed=20260101):
    """Writes a tiny result file after really planning the baseline books (shim for the Evals stream)."""
    if mode == "live" and not api_key:
        return {"status": "skipped", "reason": "no API key"}

    service = RealService()
    requirements = load_requirements()
    if mode == "replay":
        requirements = list(ReplayAgent().run(service).requirements)
    view = service.plan(requirements)
    observed = sorted(p["invoice_id"] for p in view["payments"])
    expected = ["CLOUD-001", "LOG-001", "SOFT-001"]
    result = {"mode": mode, "status": "completed", "generated_at": _now(), "git_commit": "test-shim", "python": sys.version.split()[0],
              "seed": seed, "methodology": "Test shim: plans the seed books and compares with the documented baseline plan.",
              "scenarios": [{"id": "baseline_plan", "title": "Baseline plan", "passed": observed == expected, "expected": expected,
                             "observed": observed, "metrics": {"total_cents": view["total_cents"]}}],
              "aggregate": {"scenarios": 1}, "limitations": ["Test shim, not the real evaluation harness."]}
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{mode}.json").write_text(json.dumps(result))
    return result


def install(monkeypatch, tmp_path) -> dict:
    """Install the evals shim only if the real ``cashpilot.evals`` is absent. Returns which parts are shimmed."""
    shimmed = {"evals": False}
    if not real_evals_available():
        module = types.ModuleType("cashpilot.evals")
        module.run_evaluation = shim_run_evaluation
        monkeypatch.setitem(sys.modules, "cashpilot.evals", module)
        shimmed["evals"] = True
    monkeypatch.setenv("CASHPILOT_EVAL_DIR", str(tmp_path / "eval_results"))
    return shimmed


# --------------------------------------------------------------------------------------------
# AppTest helpers for the treasury workspace (AppTest is an in-process harness, not a browser).
WS_FILE = str(Path(__file__).resolve().parents[1] / "app" / "treasury_workspace.py")
PAGES = ("Overview", "Payments", "Agent Activity", "Trust Center", "Documents", "Settings")


def open_workspace(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CASHPILOT_FORCE_STUBS", raising=False)
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    shimmed = install(monkeypatch, tmp_path)
    at = AppTest.from_file(WS_FILE, default_timeout=90).run()
    assert not at.exception, [e.value for e in at.exception]
    at.shimmed = shimmed
    return at


def go(at, page):
    at.sidebar.radio(key="workspace_page").set_value(page).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def press(at, key):
    at.button(key=key).click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def submit_preset(at, event_type, preset=None):
    """Open Agent Activity, load a sample for the event type and submit it through the form."""
    go(at, "Agent Activity")
    at.selectbox(key="event_type").select(event_type).run()
    if preset is not None:
        at.selectbox(key=f"preset_{event_type}").select(preset).run()
    press(at, "ws_load_preset")
    return press(at, "ws_submit_event")


def workflows(at):
    return at.session_state.workflow.list_workflows()
