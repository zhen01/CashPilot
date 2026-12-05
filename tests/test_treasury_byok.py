"""BYOK behaviour and key hygiene across the six treasury pages (offline, fakes injected through wiring).
AppTest is an in-process harness, not a browser."""
from __future__ import annotations

import logging

import pytest

from test_app_support import banner_text, everything  # noqa: I001  (puts app/ on sys.path)
from test_app_byok import KEY, MODELS, FailingLLM, FakeLLM

import wiring  # noqa: E402
from treasury_support import PAGES, go, open_workspace, press, quick_evals, submit_preset, workflows


class LiveFake(FakeLLM):
    mode = "llm"  # how the workflow engine recognises an agent that was asked to go live


class LiveFailing(FailingLLM):
    mode = "llm"


@pytest.fixture
def byok(monkeypatch):
    state = {"agent": lambda key, model: LiveFake(key, model), "built": []}
    original = wiring.make_agent

    def make_agent(api_key=None, model=None):
        state["built"].append((api_key, model))
        if api_key:
            return state["agent"](api_key, model), "agent"
        return original(api_key=None, model=model)

    monkeypatch.setattr(wiring, "byok_available", lambda: True)
    monkeypatch.setattr(wiring, "supported_models", lambda: MODELS)
    monkeypatch.setattr(wiring, "make_agent", make_agent)
    monkeypatch.setattr(wiring, "check_connection", lambda key, model: wiring.Connection(True, "ok", ""))
    return state


def enter_key(at):
    at.text_input(key=f"api_key_{at.session_state.key_version}").input(KEY).run()
    at.checkbox(key="ai_consent").check().run()
    assert not at.exception
    return at


def test_live_agent_is_labelled_live_only_when_it_really_ran_live(monkeypatch, tmp_path, byok):
    at = enter_key(open_workspace(monkeypatch, tmp_path))
    submit_preset(at, "obligation_detected", "Payroll run")
    assert byok["built"][-1] == (KEY, "gpt-4o-mini")
    (wf,) = workflows(at)
    assert wf["agent_mode"] == "llm" and wf["llm_requested"] is True
    assert "LIVE LLM" in banner_text(at)
    go(at, "Payments")
    assert "Live LLM" in everything(at)


@pytest.mark.parametrize("reason", ["LLM unavailable (invalid_key): falling back to offline replay"])
def test_live_requested_but_replay_ran_says_so_with_the_reason(monkeypatch, tmp_path, byok, reason):
    byok["agent"] = lambda key, model: LiveFailing(reason + f" [{key}]")
    at = enter_key(open_workspace(monkeypatch, tmp_path))
    submit_preset(at, "obligation_detected", "Payroll run")
    (wf,) = workflows(at)
    assert wf["agent_mode"] == "replay" and wf["llm_requested"] is True
    assert "Live LLM requested but fell back to Offline Replay" in banner_text(at)
    go(at, "Payments")
    shown = everything(at)
    assert "Live LLM requested, ran offline replay" in shown and "invalid_key" in shown
    assert KEY not in shown


def test_without_a_key_the_workflow_is_labelled_offline_replay(monkeypatch, tmp_path, byok):
    at = open_workspace(monkeypatch, tmp_path)
    submit_preset(at, "obligation_detected", "Payroll run")
    (wf,) = workflows(at)
    assert wf["agent_mode"] == "replay" and not wf["llm_requested"]
    assert all(k is None for k, _ in byok["built"])
    assert "OFFLINE REPLAY" in banner_text(at)


def test_live_evaluation_is_enabled_only_with_key_and_acknowledgement(monkeypatch, tmp_path, byok):
    at = open_workspace(monkeypatch, tmp_path)
    go(at, "Trust Center")
    assert at.button(key="ws_eval_live").disabled
    enter_key(at)
    go(at, "Trust Center")
    assert not at.button(key="ws_eval_live").disabled


def test_key_never_reaches_any_page_state_log_or_audit(monkeypatch, tmp_path, byok, caplog):
    caplog.set_level(logging.DEBUG)
    at = enter_key(open_workspace(monkeypatch, tmp_path))
    submit_preset(at, "obligation_detected", "Payroll run")
    go(at, "Payments")
    press(at, "ws_approve")
    press(at, "ws_execute")
    for page in PAGES:
        go(at, page)
        rendered = everything(at)
        assert KEY not in rendered, page
    go(at, "Trust Center")
    press(at, "ws_replay")
    quick_evals(monkeypatch)
    press(at, "ws_eval_engine")
    assert KEY not in everything(at)
    state_dump = repr({k: at.session_state[k] for k in list(at.session_state) if not k.startswith("api_key_")})
    assert KEY not in state_dump
    assert KEY not in repr(at.session_state.service.audit_events())
    assert KEY not in repr(at.session_state.workflow.list_events())
    assert KEY not in repr(at.session_state.workflow.list_workflows())
    assert KEY not in at.session_state.service.export_audit()
    assert KEY not in caplog.text


def test_key_is_not_shared_with_a_second_session(monkeypatch, tmp_path, byok):
    a = enter_key(open_workspace(monkeypatch, tmp_path))
    b = open_workspace(monkeypatch, tmp_path)
    submit_preset(b, "obligation_detected", "Payroll run")
    assert byok["built"][-1][0] is None
    assert KEY not in everything(b)
    assert a.session_state.service is not b.session_state.service


def test_live_evaluation_without_a_real_key_is_skipped_by_the_harness_and_writes_nothing(monkeypatch, tmp_path, byok):
    from helpers import load_eval_results

    at = enter_key(open_workspace(monkeypatch, tmp_path))
    calls = []

    def runner(mode, **kwargs):
        calls.append((mode, kwargs.get("api_key")))
        return {"mode": "live", "status": "skipped", "reason": "no API key"}

    monkeypatch.setattr(wiring, "eval_runner", lambda: runner)
    go(at, "Trust Center")
    press(at, "ws_eval_live")
    assert calls == [("live", KEY)]
    assert any("skipped" in w.value and "Nothing was written" in w.value for w in at.warning)
    assert load_eval_results()["live"]["status"] == "not_run"
    assert KEY not in everything(at)
