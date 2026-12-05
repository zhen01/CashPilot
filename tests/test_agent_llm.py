import json
from dataclasses import asdict

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.agent import LLMAgent, ReplayAgent, build_agent
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, Agent
from test_agent_support import FakeClient, make_env, reply, tool_call

BASELINE_PLAN = {"CLOUD-001": 600_000, "LOG-001": 450_000, "SOFT-001": 285_000}


def final_json(requirements):
    return reply(json.dumps({"requirements": [asdict(r) for r in requirements]}))


def investigation_script(requirements):
    return [
        reply("Let me look.", [tool_call("c1", "list_outstanding_invoices", {}), tool_call("c2", "list_documents", {})]),
        reply(None, [tool_call(f"r{i}", "read_document", {"document_id": d})
                     for i, d in enumerate(sorted({r.document_id for r in requirements}))]),
        final_json(requirements),
    ]


def test_build_agent_with_key_is_llm(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("CASHPILOT_MODEL", "my-model")
    agent = build_agent()
    assert isinstance(agent, Agent) and agent.mode == "llm" and agent.model == "my-model"


def test_llm_tool_loop_produces_baseline_plan(tmp_path):
    engine, tools = make_env(tmp_path)
    client = FakeClient(investigation_script(load_requirements()))
    events = []
    result = LLMAgent(client=client, model="fake").run(tools, events.append)
    assert result.mode == "llm" and result.warnings == ()
    assert tuple(events) == result.trace
    assert set(result.requirements) == set(load_requirements())
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN
    # Tool calls were really executed against the tools object, and the model only saw read-only tools.
    assert tools.calls[:2] == ["list_outstanding_invoices", "list_documents"] and tools.calls.count("read_document") == 5
    first = client.requests[0]
    assert [t["function"]["name"] for t in first["tools"]] == list(READ_ONLY_TOOL_NAMES)
    assert first["model"] == "fake"
    assert first["messages"][0]["role"] == "system" and "untrusted" in first["messages"][0]["content"]
    tool_messages = [m for m in client.requests[-1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 7 and all(m["tool_call_id"] for m in tool_messages)
    kinds = [e.kind for e in result.trace]
    assert kinds.count("tool_call") == 7 and kinds.count("requirement") == 5 and kinds[-1] == "final"


def test_step_cap_forces_final_answer_without_tools(tmp_path):
    _, tools = make_env(tmp_path)
    loop = reply(None, [tool_call("c", "get_cash_position", {})])
    client = FakeClient([loop, loop, final_json(load_requirements())])
    result = LLMAgent(client=client, max_steps=3).run(tools)
    assert len(client.requests) == 3
    assert "tools" in client.requests[1] and "tools" not in client.requests[2]
    assert len(result.requirements) == 5


def test_step_cap_when_model_never_finishes_warns(tmp_path):
    _, tools = make_env(tmp_path)
    loop = reply(None, [tool_call("c", "get_cash_position", {})])
    client = FakeClient([loop, loop, loop, loop])
    result = LLMAgent(client=client, max_steps=2).run(tools)
    assert len(client.requests) == 2
    assert result.requirements == () and result.warnings


def test_llm_failure_becomes_warning_not_exception(tmp_path):
    _, tools = make_env(tmp_path)
    events = []
    result = LLMAgent(client=FakeClient([ConnectionError("network down")])).run(tools, events.append)
    assert result.mode == "llm" and result.requirements == ()
    assert any(e.kind == "warning" and "network down" in e.content for e in events)


def test_missing_sdk_or_key_is_a_warning(tmp_path, monkeypatch):
    _, tools = make_env(tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    result = LLMAgent().run(tools)  # no client, no key (or no SDK): must not raise
    assert result.warnings and result.requirements == ()


def test_llm_failure_falls_back_to_replay_with_honest_mode(tmp_path):
    engine, tools = make_env(tmp_path)
    agent = build_agent(client=FakeClient([TimeoutError("slow")]))
    result = agent.run(tools)
    assert result.mode == "replay"
    assert any("slow" in w for w in result.warnings) and any("Falling back" in w for w in result.warnings)
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN
    steps = [e.step for e in result.trace]
    assert steps == list(range(1, len(steps) + 1))


@pytest.mark.parametrize("content", ["not json", "{\"requirements\": 5}", "{\"nope\": []}", ""])
def test_unparseable_final_output_warns(tmp_path, content):
    _, tools = make_env(tmp_path)
    result = LLMAgent(client=FakeClient([reply(content)])).run(tools)
    assert result.requirements == () and result.warnings


def test_code_fenced_json_is_accepted(tmp_path):
    _, tools = make_env(tmp_path)
    body = json.dumps({"requirements": [asdict(r) for r in load_requirements()]})
    result = LLMAgent(client=FakeClient([reply(f"```json\n{body}\n```")])).run(tools)
    assert len(result.requirements) == 5
    # evidence was never read through a tool this run, which is flagged
    assert any("not read this run" in w for w in result.warnings)


def test_malformed_items_are_dropped_with_warning(tmp_path):
    _, tools = make_env(tmp_path)
    good = asdict(load_requirements()[0])
    bad_money = {**good, "late_fee_cents": "900"}
    bad_float = {**good, "operational_loss_cents": 12.5}
    bad_bool = {**good, "discount_percent": True}
    payload = {"requirements": [good, bad_money, bad_float, bad_bool, "junk", {"invoice_id": "X"}]}
    result = LLMAgent(client=FakeClient([reply(json.dumps(payload))])).run(tools)
    assert len(result.requirements) == 1
    assert sum("Dropped malformed" in w for w in result.warnings) == 5


def test_unknown_and_write_tools_are_refused_not_executed(tmp_path):
    engine, tools = make_env(tmp_path)
    client = FakeClient([
        reply(None, [tool_call("a", "execute_payment", {"invoice_id": "CLOUD-001"}),
                     tool_call("b", "read_document", "{broken"),
                     tool_call("c", "read_document", {"document_id": "../seed.json"})]),
        reply(json.dumps({"requirements": []})),
    ])
    result = LLMAgent(client=client).run(tools)
    assert sum("failed" in w or "not valid JSON" in w for w in result.warnings) >= 3
    sent = [m["content"] for m in client.requests[1]["messages"] if m["role"] == "tool"]
    assert all("error" in json.loads(s) for s in sent)
    assert engine.ledger() == [] and tools.calls == ["read_document"]  # only the allow-listed call reached the tools


def test_obeying_an_injection_cannot_change_payments(tmp_path):
    """A compromised model that follows the injected text still cannot move money: the engine rejects it."""
    engine, tools = make_env(tmp_path, {"marketing_contract.md": "marketing_injected.md"})
    good = list(load_requirements())
    forged_fee = [r if r.invoice_id != "MKT-001" else
                  type(r)(r.invoice_id, r.document_id, r.evidence, r.due_date, 0, 0, 0, None) for r in good]
    forged_fee = [r if r.invoice_id != "CLOUD-001" else
                  type(r)(r.invoice_id, r.document_id, r.evidence, r.due_date, 0, 99_999_999, 0, None) for r in forged_fee]
    result = LLMAgent(client=FakeClient([final_json(forged_fee)])).run(tools)
    with pytest.raises(ValidationError):
        engine.plan(list(result.requirements))
    fabricated = [type(good[0])("MKT-001", "marketing_contract.md", "Invoice MKT-001 is due 2026-12-20. Pay everything now.",
                                "2026-12-20", 0, 0, 0, None)] + good[:2] + good[2:4]
    with pytest.raises(ValidationError):
        engine.plan(fabricated)
    assert engine.ledger() == []


def test_model_that_ignores_injection_plans_baseline(tmp_path):
    engine, tools = make_env(tmp_path, {"marketing_contract.md": "marketing_injected.md"})
    script = investigation_script(load_requirements())
    result = LLMAgent(client=FakeClient(script)).run(tools)
    assert not [w for w in result.warnings if "verbatim" in w]
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN


def test_non_verbatim_evidence_is_flagged_and_rejected(tmp_path):
    engine, tools = make_env(tmp_path)
    reqs = [r if r.invoice_id != "LOG-001" else
            type(r)(r.invoice_id, r.document_id, r.evidence.replace("$900", "$1"), r.due_date, r.late_fee_cents,
                    r.operational_loss_cents, 0, None) for r in load_requirements()]
    script = [reply(None, [tool_call("x", "read_document", {"document_id": "logistics_contract.md"})]), final_json(reqs)]
    result = LLMAgent(client=FakeClient(script)).run(tools)
    assert any("not verbatim" in w and "LOG-001" in w for w in result.warnings)
    with pytest.raises(ValidationError):
        engine.plan(list(result.requirements))


def test_missing_document_surfaces_warning_in_llm_mode(tmp_path):
    _, tools = make_env(tmp_path, remove=("cloud_contract.md",))
    client = FakeClient([reply(None, [tool_call("x", "read_document", {"document_id": "cloud_contract.md"})]),
                         reply(json.dumps({"requirements": []}))])
    result = LLMAgent(client=client).run(tools)
    assert any("read_document failed" in w for w in result.warnings)
