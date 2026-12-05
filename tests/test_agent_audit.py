"""call_id pairing and compatibility with a recording ReadOnlyTools wrapper (as the service's tools_for_run)."""

import json
from collections import Counter

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.agent import LLMAgent, ReplayAgent, build_agent
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, ReadOnlyTools
from test_agent_support import FakeClient, make_env, reply, tool_call
from test_agent_llm import final_json

SECRET = "sk-test-SECRET123"


class RecordingTools:
    """Implements exactly the seven ReadOnlyTools methods, recording every call (success or failure)."""

    def __init__(self, inner):
        self._inner = inner
        self.records: list[tuple[str, tuple, str]] = []  # (tool, args, "ok" | "error")
        for name in READ_ONLY_TOOL_NAMES:
            setattr(self, name, self._wrap(name))

    def _wrap(self, name):
        def call(*args, **kwargs):
            key = (*args, *kwargs.values())
            try:
                result = getattr(self._inner, name)(*args, **kwargs)
            except Exception:
                self.records.append((name, key, "error"))
                raise
            self.records.append((name, key, "ok"))
            return result
        return call


def recorder(tmp_path, **kwargs):
    engine, tools = make_env(tmp_path, **kwargs)
    return engine, RecordingTools(tools)


def assert_paired(trace):
    calls = [e for e in trace if e.kind == "tool_call"]
    ids = [e.call_id for e in calls]
    assert all(ids) and len(set(ids)) == len(ids)
    results = Counter(e.call_id for e in trace if e.kind == "tool_result")
    errors = Counter(e.call_id for e in trace if e.kind == "warning" and e.call_id)
    for call in calls:
        assert results[call.call_id] <= 1
        assert results[call.call_id] + (errors[call.call_id] > 0) >= 1, call  # a result or an error for every call
        for e in trace:
            if e.call_id == call.call_id:
                assert e.tool in (call.tool, None)
    assert set(results) | set(errors) <= set(ids)
    assert all(e.call_id is None for e in trace if e.kind not in {"tool_call", "tool_result", "warning"})
    return calls


def test_recorder_is_exactly_the_read_only_surface(tmp_path):
    _, tools = recorder(tmp_path)
    assert isinstance(tools, ReadOnlyTools)
    public = {n for n in dir(tools) if not n.startswith("_") and callable(getattr(tools, n))}
    assert public == set(READ_ONLY_TOOL_NAMES)


def test_replay_pairs_call_ids_and_runs_unchanged_on_recorder(tmp_path):
    engine, tools = recorder(tmp_path)
    result = ReplayAgent().run(tools)
    calls = assert_paired(result.trace)
    assert [e.tool for e in calls] == [r[0] for r in tools.records]  # one wrapped call per traced call, same order
    assert all(e.call_id == f"call-{i}" for i, e in enumerate(calls, 1))  # deterministic
    for call in calls:
        assert [e.kind for e in result.trace if e.call_id == call.call_id] == ["tool_call", "tool_result"]
    assert dict(engine.plan(list(result.requirements)).payments) == {
        "CLOUD-001": 600_000, "LOG-001": 450_000, "SOFT-001": 285_000}
    assert ReplayAgent().run(recorder(tmp_path / "again")[1]).trace == result.trace  # same ids every run


def test_failing_tool_yields_warning_with_matching_call_id_not_a_crash(tmp_path):
    _, tools = recorder(tmp_path)
    inner = tools._inner
    original = inner.read_document

    def bad(document_id):
        if document_id == "cloud_contract.md":
            raise ValidationError("unknown document ID")
        return original(document_id)

    inner.read_document = bad
    result = ReplayAgent().run(tools)
    calls = assert_paired(result.trace)
    failed = next(e for e in calls if e.arguments.get("document_id") == "cloud_contract.md")
    warning = next(e for e in result.trace if e.kind == "warning" and e.call_id == failed.call_id)
    assert "read_document failed" in warning.content
    assert not any(e.kind == "tool_result" and e.call_id == failed.call_id for e in result.trace)
    assert ("read_document", ("cloud_contract.md",), "error") in tools.records
    assert "CLOUD-001" not in {r.invoice_id for r in result.requirements}


def test_llm_pairs_call_ids_including_tool_errors_and_bad_arguments(tmp_path):
    _, tools = recorder(tmp_path)
    script = [
        reply("looking", [tool_call("p1", "list_documents", {}), tool_call("p2", "read_document", {"document_id": "../x"}),
                          tool_call("p3", "read_document", "{broken"), tool_call("p4", "execute_payment", {})]),
        reply(None, [tool_call("p5", "read_document", {"document_id": "cloud_contract.md"})]),
        final_json(load_requirements()),
    ]
    result = LLMAgent(client=FakeClient(script)).run(tools)
    calls = assert_paired(result.trace)
    assert len(calls) == 5 and len({e.call_id for e in calls}) == 5
    # provider ids are not reused; every error warning carries its call's id
    assert not any(e.call_id and e.call_id.startswith("p") for e in result.trace)
    by_id = {e.call_id: e for e in calls}
    failed = [e for e in result.trace if e.kind == "warning" and e.call_id]
    assert {by_id[w.call_id].arguments.get("document_id") for w in failed if w.call_id in by_id} >= {"../x"}
    assert {by_id[w.call_id].tool for w in failed} >= {"read_document", "execute_payment"}
    # the forbidden tool and the unparseable call never reached the wrapped tools
    assert [r[0] for r in tools.records] == ["list_documents", "read_document", "read_document"]


def test_llm_trust_check_call_is_paired(tmp_path):
    _, tools = recorder(tmp_path)
    result = LLMAgent(client=FakeClient([final_json(load_requirements())])).run(tools)
    calls = assert_paired(result.trace)
    assert [e.tool for e in calls] == ["list_documents"] and calls[0].content.endswith("(trust check)")


def test_fallback_after_llm_failure_keeps_call_ids_unique(tmp_path):
    _, tools = recorder(tmp_path)
    script = [reply(None, [tool_call("p1", "get_cash_position", {})]), ConnectionError("down")]
    result = build_agent(client=FakeClient(script)).run(tools)
    assert result.mode == "replay"
    calls = assert_paired(result.trace)
    assert len(calls) > 7 and calls[0].tool == "get_cash_position"


def test_to_dict_shape_is_unchanged_and_json_safe(tmp_path):
    _, tools = recorder(tmp_path)
    data = ReplayAgent().run(tools).to_dict()
    assert set(data) == {"requirements", "trace", "mode", "warnings"}
    assert set(data["trace"][0]) == {"step", "kind", "content", "tool", "arguments", "call_id"}
    assert data["trace"][0]["call_id"] is None  # first event is a thought
    json.dumps(data)


@pytest.mark.parametrize("agent_factory", [
    lambda: LLMAgent(client=_keyed(FakeClient([reply(f"key {SECRET}", [tool_call("p", "search_documents", {"query": SECRET})]),
                                               ConnectionError(SECRET)])), fallback=ReplayAgent()),
    lambda: ReplayAgent(),
])
def test_sentinel_key_never_appears_in_events_or_warnings(tmp_path, agent_factory):
    _, tools = recorder(tmp_path)
    events = []
    result = agent_factory().run(tools, events.append)
    blob = json.dumps([e.to_dict() for e in events]) + json.dumps(result.to_dict())
    assert SECRET not in blob and SECRET not in repr(result)


def _keyed(client):
    client.api_key = SECRET
    return client
