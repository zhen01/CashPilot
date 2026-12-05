"""BYOK: connection test, error classification, and key-leak guarantees. Fully offline."""

import json
import logging

import httpx
import openai
import pytest

from cashpilot.agent import (SUPPORTED_MODELS, ConnectionResult, LLMAgent, ReplayAgent, build_agent,
                             classify_error, test_connection)
from cashpilot.agent import connection
from test_agent_support import FakeClient, make_env, reply, tool_call

SECRET = "sk-test-SECRET123"
OTHER_SECRET = "sk-test-OTHER456"
REQUEST = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


def status_error(cls, status, body=None, message="boom"):
    # Provider error text can echo (part of) the key; it must never be surfaced.
    return cls(f"{message} for key {SECRET}", response=httpx.Response(status, request=REQUEST), body=body)


def api_errors():
    return {
        "invalid_key": status_error(openai.AuthenticationError, 401),
        "permission_denied": status_error(openai.PermissionDeniedError, 403),
        "model_not_found": status_error(openai.NotFoundError, 404),
        "rate_limited": status_error(openai.RateLimitError, 429),
        "timeout": openai.APITimeoutError(request=REQUEST),
        "network": openai.APIConnectionError(message=f"down {SECRET}", request=REQUEST),
        "unknown": status_error(openai.InternalServerError, 500),
    }


def test_supported_models():
    assert SUPPORTED_MODELS == ("gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1")


def test_ok_makes_one_minimal_call():
    client = FakeClient([reply("pong")])
    result = test_connection(SECRET, "gpt-4o", client=client)
    assert result == ConnectionResult(True, "ok", "Connected. This key works with gpt-4o.")
    assert len(client.requests) == 1
    request = client.requests[0]
    assert request["model"] == "gpt-4o" and request["max_tokens"] == 1 and "tools" not in request


@pytest.mark.parametrize("key", ["", "   ", None])
def test_empty_key_makes_no_call(key):
    client = FakeClient([])
    result = test_connection(key, "gpt-4o", client=client)
    assert (result.ok, result.code) == (False, "empty_key") and client.requests == []


@pytest.mark.parametrize("code", sorted(api_errors()))
def test_every_error_code(code):
    result = test_connection(SECRET, "gpt-4o", client=FakeClient([api_errors()[code]]))
    assert (result.ok, result.code) == (False, code)
    assert result.message and SECRET not in result.message and SECRET not in repr(result)
    assert len(result.message) < 140


def test_insufficient_quota_message_mentions_quota():
    exc = status_error(openai.RateLimitError, 429, body={"error": {"code": "insufficient_quota", "message": "x"}})
    result = test_connection(SECRET, "gpt-4o", client=FakeClient([exc]))
    assert result.code == "rate_limited" and "quota" in result.message.lower()
    plain = test_connection(SECRET, "gpt-4o", client=FakeClient([api_errors()["rate_limited"]]))
    assert "quota" not in plain.message.lower()


@pytest.mark.parametrize("exc,code", [
    (TimeoutError("t"), "timeout"), (ConnectionError("c"), "network"), (ConnectionResetError("r"), "network"),
    (RuntimeError(SECRET), "unknown"), (ValueError(SECRET), "unknown"), (ImportError(SECRET), "unknown"),
])
def test_non_sdk_exceptions_are_classified_and_never_raise(exc, code):
    result = test_connection(SECRET, "gpt-4o", client=FakeClient([exc]))
    assert result.code == code and SECRET not in result.message


def test_missing_sdk_is_graceful(monkeypatch):
    def boom(*a, **k):
        raise ImportError(f"No module named 'openai' ({SECRET})")

    monkeypatch.setattr(connection, "make_client", boom)
    result = test_connection(SECRET, "gpt-4o")
    assert (result.ok, result.code) == (False, "unknown") and "not installed" in result.message
    assert SECRET not in result.message


def test_real_client_construction_offline_never_raises_or_calls_network(caplog):
    caplog.set_level(logging.DEBUG)
    # An unroutable key against the real SDK client path with a fast failure: still a ConnectionResult.
    result = test_connection(SECRET, "gpt-4o", client=openai.OpenAI(api_key=SECRET, base_url="http://127.0.0.1:9", max_retries=0, timeout=1))
    assert not result.ok and result.code in {"network", "timeout"} and SECRET not in result.message
    assert SECRET not in caplog.text


def test_classify_error_returns_pair():
    code, message = classify_error(status_error(openai.AuthenticationError, 401))
    assert code == "invalid_key" and SECRET not in message


# ---- agent runs ----

def run_with_error(tmp_path, exc, secret=SECRET, caplog=None):
    _, tools = make_env(tmp_path)
    client = FakeClient([exc])
    client.api_key = secret  # the real SDK client exposes its key like this
    events = []
    result = LLMAgent(client=client, fallback=ReplayAgent()).run(tools, events.append)
    return result, events


@pytest.mark.parametrize("code", sorted(api_errors()))
def test_run_errors_become_warnings_then_replay_fallback(tmp_path, caplog, code):
    caplog.set_level(logging.DEBUG)
    result, events = run_with_error(tmp_path, api_errors()[code])
    assert result.mode == "replay" and len(result.requirements) == 5
    assert any(e.kind == "warning" and f"({code})" in e.content for e in events)
    assert any("Falling back" in w for w in result.warnings)
    assert tuple(events) == result.trace
    blob = json.dumps(result.to_dict()) + repr(result) + str(result) + caplog.text
    assert SECRET not in blob


def test_run_without_fallback_is_warning_only(tmp_path):
    _, tools = make_env(tmp_path)
    result = LLMAgent(client=FakeClient([api_errors()["invalid_key"]])).run(tools)
    assert result.mode == "llm" and result.requirements == ()
    assert "rejected this API key" in result.warnings[0]


def test_key_echoed_by_a_tool_or_the_model_is_scrubbed(tmp_path):
    _, tools = make_env(tmp_path)
    client = FakeClient([reply(f"my key is {SECRET}", [tool_call("c", "search_documents", {"query": SECRET})]),
                         reply(f"done {SECRET}")])
    client.api_key = SECRET
    result = LLMAgent(client=client).run(tools)
    assert SECRET not in json.dumps(result.to_dict())
    assert any("[redacted]" in e.content for e in result.trace)


# ---- BYOK construction ----

def test_api_key_builds_client_and_ignores_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-ENVKEY999")
    agent = build_agent(api_key=SECRET, model="gpt-4.1")
    assert isinstance(agent, LLMAgent) and agent.model == "gpt-4.1" and agent.mode == "llm"
    assert agent._client.api_key == SECRET and agent._allow_env is False
    assert SECRET not in repr(agent) and SECRET not in str(agent) and "ENVKEY999" not in repr(agent)
    assert not any(isinstance(v, str) and SECRET in v for k, v in vars(agent).items())


def test_allow_env_false_is_always_replay_even_with_env_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-ENVKEY999")
    assert isinstance(build_agent(allow_env=False), ReplayAgent)
    assert isinstance(build_agent(api_key="  ", allow_env=False), ReplayAgent)
    assert isinstance(build_agent(), LLMAgent)  # today's behavior
    monkeypatch.delenv("OPENAI_API_KEY")
    assert isinstance(build_agent(), ReplayAgent)


def test_explicit_key_never_reads_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-ENVKEY999")
    seen = []
    monkeypatch.setattr("cashpilot.agent.llm_agent.make_client", lambda key, **kw: seen.append(key) or FakeClient([]))
    build_agent(api_key=SECRET)
    LLMAgent()._get_client()  # env path is separate
    assert seen == [SECRET, "sk-env-ENVKEY999"]
    agent = LLMAgent(api_key=SECRET, allow_env=True)
    assert agent._allow_env is False


def test_llm_agent_without_key_and_no_env_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    _, tools = make_env(tmp_path)
    result = LLMAgent(allow_env=False, fallback=ReplayAgent()).run(tools)
    assert result.mode == "replay" and any("No OpenAI API key" in w for w in result.warnings)


def test_missing_sdk_with_key_falls_back_with_warning(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise ImportError(f"no openai {SECRET}")

    monkeypatch.setattr("cashpilot.agent.llm_agent.make_client", boom)
    agent = build_agent(api_key=SECRET)  # construction never raises
    _, tools = make_env(tmp_path)
    result = agent.run(tools)
    assert result.mode == "replay" and len(result.requirements) == 5
    assert any("not installed" in w for w in result.warnings)
    assert SECRET not in json.dumps(result.to_dict()) + repr(agent)


def test_two_agents_with_different_keys_do_not_leak(tmp_path):
    _, tools = make_env(tmp_path)
    a = LLMAgent(api_key=SECRET, fallback=ReplayAgent())
    b = LLMAgent(api_key=OTHER_SECRET, fallback=ReplayAgent())
    assert a._client.api_key == SECRET and b._client.api_key == OTHER_SECRET and a._client is not b._client
    a._client = FakeClient([status_error(openai.AuthenticationError, 401)])
    a._client.api_key = SECRET
    b._client = FakeClient([status_error(openai.AuthenticationError, 401, message=OTHER_SECRET)])
    b._client.api_key = OTHER_SECRET
    ra, rb = a.run(tools), b.run(tools)
    for result, own, foreign in ((ra, SECRET, OTHER_SECRET), (rb, OTHER_SECRET, SECRET)):
        blob = json.dumps(result.to_dict())
        assert own not in blob and foreign not in blob
    assert OTHER_SECRET not in repr(a) + str(a) and SECRET not in repr(b) + str(b)
