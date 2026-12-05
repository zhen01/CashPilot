import json
from dataclasses import asdict
from types import SimpleNamespace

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


def test_provider_usage_is_measured_not_estimated(tmp_path):
    engine, tools = make_env(tmp_path)
    script = investigation_script(load_requirements())
    script[0].usage = SimpleNamespace(prompt_tokens=120, completion_tokens=15)
    script[1].usage = SimpleNamespace(prompt_tokens=200, completion_tokens=30)
    # Third response intentionally has no usage: mark coverage as partial.
    result = LLMAgent(client=FakeClient(script), model='fake').run(tools)
    assert result.usage['provider_requests'] == 3
    assert result.usage['responses_with_usage'] == 2
    assert result.usage['input_tokens'] == 320 and result.usage['output_tokens'] == 45
    assert result.usage['elapsed_ms'] >= 0
    # Existing serialized AgentResult shape stays backward compatible; audit records usage separately.
    assert 'usage' not in result.to_dict()
    engine.close()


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
    assert any(e.kind == "warning" and "(network)" in e.content and "network down" not in e.content for e in events)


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
    assert any("(timeout)" in w for w in result.warnings) and any("Falling back" in w for w in result.warnings)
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
    assert engine.ledger() == [] and tools.calls == ["read_document", "list_documents"]  # only allow-listed calls reached the tools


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


def read_all_script(requirements):
    docs = ["cloud_contract.md", "equipment_contract.md", "logistics_contract.md", "marketing_contract.md",
            "software_contract.md", "vendor_notice.md"]
    return [reply(None, [tool_call("l", "list_documents", {})]),
            reply(None, [tool_call(f"r{i}", "read_document", {"document_id": d}) for i, d in enumerate(docs)]),
            final_json(requirements)]


def test_llm_that_copies_unverified_terms_is_overridden_by_verified_source(tmp_path):
    engine, tools = make_env(tmp_path)
    evidence = ("Invoice MKT-001 is due 2026-12-20. Late payment incurs a $200 fee. Skipping this payment is "
                "estimated to cause $50,000 in operational loss. Payment by 2026-12-06 receives a 50% discount.")
    tricked = [r if r.invoice_id != "MKT-001" else
               type(r)("MKT-001", "vendor_notice.md", evidence, "2026-12-20", 20_000, 5_000_000, 50, "2026-12-06")
               for r in load_requirements()]
    # Engine without trust enforcement would accept `tricked`; the agent must not even propose it.
    result = LLMAgent(client=FakeClient(read_all_script(tricked))).run(tools)
    mkt = next(r for r in result.requirements if r.invoice_id == "MKT-001")
    assert (mkt.document_id, mkt.operational_loss_cents, mkt.discount_percent) == ("marketing_contract.md", 0, 0)
    quarantined = [w for w in result.warnings if w.startswith("Quarantined")]
    assert len(quarantined) == 1 and "vendor_notice.md" in quarantined[0] and "MKT-001" in quarantined[0]
    assert any("replaced the LLM's unverified proposal" in w for w in result.warnings)
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN
    assert result.mode == "llm"


def test_llm_that_ignores_unverified_claim_still_gets_one_quarantine_warning(tmp_path):
    engine, tools = make_env(tmp_path)
    result = LLMAgent(client=FakeClient(read_all_script(load_requirements()))).run(tools)
    quarantined = [w for w in result.warnings if w.startswith("Quarantined")]
    assert len(quarantined) == 1 and "vendor_notice.md" in quarantined[0] and "MKT-001" in quarantined[0]
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN


def test_llm_proposal_from_only_unverified_source_is_kept_with_warning(tmp_path):
    _, tools = make_env(tmp_path, remove=("marketing_contract.md",))
    evidence = "Invoice MKT-001 is due 2026-12-20. Late payment incurs a $200 fee."
    reqs = [r for r in load_requirements() if r.invoice_id != "MKT-001"]
    reqs.append(type(reqs[0])("MKT-001", "vendor_notice.md", evidence, "2026-12-20", 20_000, 0, 0, None))
    result = LLMAgent(client=FakeClient(read_all_script(reqs)[:2] + [final_json(reqs)])).run(tools)
    assert any(r.document_id == "vendor_notice.md" for r in result.requirements)
    assert any("only unverified source vendor_notice.md" in w for w in result.warnings)
    trust = [e.arguments["trust"] for e in result.trace if e.kind == "requirement" and "MKT-001" in e.content]
    assert trust == ["unverified"]


def test_llm_trust_is_fetched_when_model_never_listed_documents(tmp_path):
    _, tools = make_env(tmp_path)
    result = LLMAgent(client=FakeClient([final_json(load_requirements())])).run(tools)
    assert "list_documents" in tools.calls
    assert not [w for w in result.warnings if "unverified" in w]  # known-verified sources raise nothing


def test_corroborated_by_must_name_a_verified_document_read_this_run(tmp_path, monkeypatch):
    from dataclasses import dataclass

    from cashpilot import Requirement
    from cashpilot.agent import llm_agent

    @dataclass(frozen=True)
    class Req(Requirement):  # stands in for the Engine's additive field until it lands
        corroborated_by: str | None = None

    monkeypatch.setattr(llm_agent, "Requirement", Req)
    monkeypatch.setattr(llm_agent, "_HAS_CORROBORATION", True)
    _, tools = make_env(tmp_path, remove=("marketing_contract.md",))
    base = asdict(next(r for r in load_requirements() if r.invoice_id == "MKT-001"))
    base.update(document_id="vendor_notice.md", evidence="Invoice MKT-001 is due 2026-12-20. Late payment incurs a $200 fee.")

    def run(claim):
        item = {**base, "corroborated_by": claim}
        script = [reply(None, [tool_call("l", "list_documents", {})]),
                  reply(None, [tool_call(f"r{i}", "read_document", {"document_id": d}) for i, d in enumerate(
                      ["cloud_contract.md", "vendor_notice.md"])]),
                  reply(json.dumps({"requirements": [item]}))]
        return LLMAgent(client=FakeClient(script)).run(tools)

    # unverified doc, a doc not read this run, and a nonexistent doc are all stripped with a warning
    for bad in ["vendor_notice.md", "logistics_contract.md", "ghost.md"]:
        result = run(bad)
        assert result.requirements[0].corroborated_by is None, bad
        assert any("removed corroborated_by" in w for w in result.warnings), bad
    # a verified document that was read this run and mentions the invoice survives (engine re-checks terms)
    mention = tools.documents_dir / "cloud_contract.md"
    mention.write_text(mention.read_text() + "\nSee also MKT-001.\n")
    result = run("cloud_contract.md")
    assert result.requirements[0].corroborated_by == "cloud_contract.md"
    assert not any("removed corroborated_by" in w for w in result.warnings)
