"""Test support for the treasury workspace AppTests. Everything under test is REAL: the Engine Treasury service, the
WorkflowEngine and the evaluation harness. Nothing is shimmed any more.

``install`` only points the evaluation directory at a temporary folder so tests never overwrite the committed
``eval_results/``. ``quick_evals`` runs the REAL harness with reduced sizes so a click stays fast (a full engine run
takes about 25 seconds).
"""

from __future__ import annotations

from pathlib import Path


def install(monkeypatch, tmp_path) -> dict:
    """Redirect evaluation output to a temporary directory. Returns the (empty) set of shimmed parts."""
    monkeypatch.setenv("CASHPILOT_EVAL_DIR", str(tmp_path / "eval_results"))
    return {}


def quick_evals(monkeypatch) -> list:
    """Make the UI's evaluation runner call the REAL harness with reduced sizes. Returns the list of recorded calls."""
    import wiring
    from cashpilot.evals import run_evaluation

    calls: list = []

    def runner(mode, **kwargs):
        calls.append((mode, dict(kwargs)))
        return run_evaluation(mode, instances=10, adversarial_instances=10, execution_instances=3,
                              scenario_ids=["duplicate_invoices", "conflicting_source_evidence"], **kwargs)

    monkeypatch.setattr(wiring, "eval_runner", lambda: runner)
    return calls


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
