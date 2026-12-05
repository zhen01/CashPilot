"""BYOK (bring your own OpenAI key) UI behaviour, offline, with fakes injected through wiring.

AppTest drives the script in-process; it is not a browser.
"""

from __future__ import annotations

import logging

import pytest

from test_app_support import banner_text, click, everything, frames, metrics, new_app, texts  # noqa: I001  (adds app/ to sys.path)

import wiring  # noqa: E402
from helpers import connection_message, scrub  # noqa: E402

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import AgentResult, TraceEvent

KEY = "sk-test-SECRET123"
MODELS = ("gpt-4o-mini", "gpt-4o")


class FakeLLM:
    """Pretends to be the live agent: real tool calls via replay, labelled mode 'llm'."""

    def __init__(self, key, model):
        self.key, self.model = key, model

    def run(self, tools, on_event=None):
        r = ReplayAgent().run(tools, on_event)
        return AgentResult(r.requirements, r.trace, "llm", ())


class FailingLLM:
    """Live agent whose API call failed: it falls back to replay and reports why (as the real agent does)."""

    def __init__(self, reason):
        self.reason = reason

    def run(self, tools, on_event=None):
        event = TraceEvent(0, "warning", self.reason)
        if on_event:
            on_event(event)
        r = ReplayAgent().run(tools, on_event)
        return AgentResult(r.requirements, (event, *r.trace), "replay", (self.reason,))


@pytest.fixture
def byok(monkeypatch):
    """BYOK interface present; test_connection codes and agent behaviour are controlled by the test."""
    state = {"code": "ok", "agent": lambda key, model: FakeLLM(key, model), "built": [], "tested": []}
    original = wiring.make_agent

    def make_agent(api_key=None, model=None):
        state["built"].append((api_key, model))
        if api_key:
            return state["agent"](api_key, model), "agent"
        return original(api_key=None, model=model)

    def check_connection(api_key, model):
        state["tested"].append((api_key, model))
        return wiring.Connection(state["code"] == "ok", state["code"], "")

    monkeypatch.setattr(wiring, "byok_available", lambda: True)
    monkeypatch.setattr(wiring, "supported_models", lambda: MODELS)
    monkeypatch.setattr(wiring, "make_agent", make_agent)
    monkeypatch.setattr(wiring, "check_connection", check_connection)
    return state


def start(monkeypatch):
    return new_app(monkeypatch, "real")


def enter_key(app, key=KEY, consent=True):
    app.text_input(key=f"api_key_{app.session_state.key_version}").input(key).run()
    if consent:
        app.checkbox(key="ai_consent").check().run()
    assert not app.exception
    return app


def session_dump(app) -> str:
    """repr of every value in the session's state (what the server holds for this user)."""
    return repr({k: app.session_state[k] for k in list(app.session_state)})


def sidebar_text(app) -> str:
    return "\n".join(m.value for g in (app.sidebar.markdown, app.sidebar.caption, app.sidebar.success,
                                       app.sidebar.error, app.sidebar.warning, app.sidebar.info) for m in g)


def test_no_key_means_offline_replay_end_to_end(monkeypatch, byok):
    app = start(monkeypatch)
    assert "Offline replay mode" in sidebar_text(app) and "Live LLM mode" not in sidebar_text(app)
    assert "deterministic" in sidebar_text(app) and "no key" in sidebar_text(app)
    assert app.sidebar.selectbox(key="ai_provider").options == ["OpenAI"]
    assert list(app.sidebar.selectbox(key="ai_model").options) == list(MODELS)
    assert app.button(key="test_connection").disabled and app.button(key="clear_credentials").disabled
    click(app, "run_agent")
    assert "OFFLINE REPLAY" in banner_text(app)
    assert byok["built"] == [(None, "gpt-4o-mini")]
    click(app, "create_plan")
    click(app, "approve")
    click(app, "execute")
    assert metrics(app)["Cash"] == "$11,650.00"


def test_server_env_key_is_never_used(monkeypatch, byok):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-server-ENVKEY999")
    app = start(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-server-ENVKEY999")
    click(app, "run_agent")
    assert "OFFLINE REPLAY" in banner_text(app)
    assert all(k is None for k, _ in byok["built"])
    assert "ENVKEY999" not in everything(app)


def test_key_without_consent_stays_offline(monkeypatch, byok):
    app = enter_key(start(monkeypatch), consent=False)
    assert "Offline replay mode" in sidebar_text(app)
    click(app, "run_agent")
    assert "OFFLINE REPLAY" in banner_text(app) and byok["built"][-1][0] is None


@pytest.mark.parametrize("code", ["ok", "invalid_key", "rate_limited", "network", "model_not_found", "timeout",
                                  "permission_denied", "empty_key", "something_new"])
def test_test_connection_shows_friendly_message(monkeypatch, byok, code):
    byok["code"] = code
    app = enter_key(start(monkeypatch))
    click(app, "test_connection")
    assert byok["tested"] == [(KEY, "gpt-4o-mini")]
    level, text = connection_message(code)
    shown = getattr(app.sidebar, level)
    assert any(text == m.value for m in shown)
    assert KEY not in everything(app) and "Traceback" not in everything(app)


def test_test_connection_never_leaks_exception_text(monkeypatch, byok):
    def boom(api_key, model):
        raise RuntimeError(f"401 for key {api_key}")

    monkeypatch.setattr(wiring, "check_connection", boom)
    app = enter_key(start(monkeypatch))
    click(app, "test_connection")
    assert any("unexpected reason" in m.value for m in app.sidebar.error)
    assert KEY not in everything(app)


def test_live_mode_banner_and_run(monkeypatch, byok):
    app = enter_key(start(monkeypatch))
    assert "Live LLM mode" in sidebar_text(app) and "sends the synthetic vendor documents" in sidebar_text(app)
    assert "LIVE LLM" in banner_text(app) and "(before the first run)" in banner_text(app)
    click(app, "run_agent")
    assert byok["built"][-1] == (KEY, "gpt-4o-mini")
    assert "LIVE LLM" in banner_text(app) and "fell back" not in banner_text(app)
    click(app, "create_plan")
    assert metrics(app)["Total to pay"] == "$13,350.00"
    assert KEY not in everything(app)


@pytest.mark.parametrize("reason", [
    "LLM unavailable (invalid_key): falling back to offline replay",
    "LLM rate limit reached; falling back to offline replay",
])
def test_live_failure_falls_back_and_says_so(monkeypatch, byok, reason):
    byok["agent"] = lambda key, model: FailingLLM(reason + f" [{key}]")  # a leaky message must be redacted
    app = enter_key(start(monkeypatch))
    click(app, "run_agent")
    banner = banner_text(app)
    assert "Live LLM requested but fell back to Offline Replay" in banner and reason in banner
    assert "LIVE LLM" not in banner.replace("Live LLM requested", "")
    assert any(reason in w.value for w in app.warning)
    assert KEY not in everything(app) and "[redacted]" in everything(app)
    # the offline replay result is still usable end to end
    click(app, "create_plan")
    assert metrics(app)["Total to pay"] == "$13,350.00"


def test_agent_crash_in_live_mode_is_a_message_not_a_traceback(monkeypatch, byok):
    class Crash:
        def run(self, tools, on_event=None):
            raise RuntimeError(f"boom with {KEY}")

    byok["agent"] = lambda key, model: Crash()
    app = enter_key(start(monkeypatch))
    click(app, "run_agent")
    assert not app.exception
    assert any("Agent run failed" in e.value for e in app.error)
    assert "fell back to Offline Replay" in banner_text(app)
    assert KEY not in everything(app)


def test_clear_credentials_removes_key_everywhere(monkeypatch, byok, caplog):
    caplog.set_level(logging.DEBUG)
    app = enter_key(start(monkeypatch))
    click(app, "run_agent")
    click(app, "test_connection")
    assert "LIVE LLM" in banner_text(app)
    click(app, "clear_credentials")
    assert app.session_state.key_version == 1
    assert app.text_input(key="api_key_1").value == ""
    state_dump = session_dump(app)
    assert KEY not in state_dump and "SECRET123" not in state_dump
    assert "api_key_0" not in app.session_state
    assert KEY not in everything(app) and KEY not in texts(app)
    assert "Offline replay mode" in sidebar_text(app)
    assert "OFFLINE REPLAY" in banner_text(app) and "LIVE LLM" not in banner_text(app)
    click(app, "run_agent")
    assert byok["built"][-1][0] is None
    assert KEY not in caplog.text


def test_key_never_rendered_while_set(monkeypatch, byok, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    app = enter_key(start(monkeypatch))
    click(app, "run_agent")
    click(app, "create_plan")
    click(app, "approve")
    click(app, "execute")
    assert "CashPilot" in everything(app) and "Ledger" in everything(app)  # control: the scan sees rendered content
    assert KEY not in everything(app)
    assert KEY not in texts(app)
    assert KEY not in caplog.text
    captured = capsys.readouterr()
    assert KEY not in captured.out + captured.err
    assert KEY not in repr(app.session_state.service.get_ledger())


def test_two_sessions_have_separate_keys_and_finances(monkeypatch, byok):
    a, b = start(monkeypatch), start(monkeypatch)
    enter_key(a)
    assert "Live LLM mode" in sidebar_text(a) and "Offline replay mode" in sidebar_text(b)
    assert b.text_input(key="api_key_0").value == ""
    click(a, "run_agent")
    click(a, "create_plan")
    click(a, "approve")
    click(a, "execute")
    assert metrics(a)["Cash"] == "$11,650.00" and metrics(b)["Cash"] == "$25,000.00"
    assert len(frames(a)[-1]) == 3 and "No sandbox payments yet." in texts(b)
    b.run()
    assert KEY not in everything(b) and "Live LLM mode" not in sidebar_text(b)


def test_without_byok_interface_live_mode_is_unavailable(monkeypatch):
    app = start(monkeypatch)  # real wiring; the current agent package may or may not offer BYOK
    if wiring.byok_available():
        pytest.skip("BYOK interface present; covered by the other tests")
    assert app.text_input(key="api_key_0").proto.disabled
    assert "not available in this build" in sidebar_text(app)
    click(app, "run_agent")
    assert "OFFLINE REPLAY" in banner_text(app)


def test_scrub_redacts_key_shaped_strings():
    assert KEY not in scrub(f"bad key {KEY}!", KEY)
    assert "sk-proj-abcDEF123456" not in scrub("error for sk-proj-abcDEF123456")
    assert scrub("nothing secret") == "nothing secret"
