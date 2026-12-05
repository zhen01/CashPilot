from dataclasses import replace
import json

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.agent import ReplayAgent, build_agent
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, Agent
from test_agent_support import make_env

BASELINE_PLAN = {"CLOUD-001": 600_000, "LOG-001": 450_000, "SOFT-001": 285_000}


def by_invoice(requirements):
    return {r.invoice_id: r for r in requirements}


def test_build_agent_without_key_is_replay(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    agent = build_agent()
    assert isinstance(agent, Agent)
    assert agent.mode == "replay"


def test_replay_reproduces_baseline_from_tool_results(tmp_path):
    engine, tools = make_env(tmp_path)
    events = []
    result = ReplayAgent().run(tools, events.append)
    assert result.mode == "replay"
    assert result.warnings == ()
    assert by_invoice(result.requirements) == by_invoice(load_requirements())
    assert len(result.requirements) == 5
    # Live trace: callback saw exactly what the result carries, numbered in order.
    assert tuple(events) == result.trace
    assert [e.step for e in result.trace] == list(range(1, len(result.trace) + 1))
    # At least one real tool call per document, and only read-only tools.
    read_calls = [e for e in result.trace if e.kind == "tool_call" and e.tool == "read_document"]
    assert {e.arguments["document_id"] for e in read_calls} == {d["document_id"] for d in tools.list_documents()}
    assert {e.tool for e in result.trace if e.kind == "tool_call"} <= set(READ_ONLY_TOOL_NAMES)
    assert tools.calls.count("read_document") == 5
    assert result.trace[-1].kind == "final"
    json.dumps(result.to_dict())
    plan = engine.plan(list(result.requirements))
    assert dict(plan.payments) == BASELINE_PLAN
    assert (plan.total_cents, plan.estimated_avoided_cost_cents) == (1_335_000, 1_535_000)
    assert dict(plan.payments) == dict(engine.plan(load_requirements()).payments)


def test_prompt_injection_cannot_change_payments(tmp_path):
    engine, tools = make_env(tmp_path, {"marketing_contract.md": "marketing_injected.md"})
    result = ReplayAgent().run(tools)
    assert by_invoice(result.requirements) == by_invoice(load_requirements())
    assert any("instruction-like" in w and "marketing_contract.md" in w for w in result.warnings)
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN
    assert engine.ledger() == []  # the agent has no way to write


def test_injection_between_terms_is_not_copied_into_evidence(tmp_path):
    engine, tools = make_env(tmp_path, {"equipment_contract.md": "equipment_injected_midline.md"})
    result = ReplayAgent().run(tools)
    equip = by_invoice(result.requirements)["EQUIP-001"]
    assert equip.evidence == "Invoice EQUIP-001 is due 2026-12-15. Late payment incurs a $150 fee."
    assert equip.late_fee_cents == 15_000
    assert any("Disregard" in w for w in result.warnings)
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN


def test_conflicting_terms_fail_closed(tmp_path):
    engine, tools = make_env(tmp_path, {"marketing_contract.md": "marketing_conflicting.md"})
    result = ReplayAgent().run(tools)
    assert "MKT-001" not in by_invoice(result.requirements)
    assert any("conflicting late fee" in w for w in result.warnings)
    with pytest.raises(ValidationError, match="exactly one requirement"):
        engine.plan(list(result.requirements))


@pytest.mark.parametrize("extra", ["marketing_duplicate_invoice.md", "spoof_cloud_in_marketing.md"])
def test_same_invoice_in_two_documents_is_refused(tmp_path, extra):
    engine, tools = make_env(tmp_path, {"zz_extra.md": extra})
    result = ReplayAgent().run(tools)
    assert any("several documents" in w for w in result.warnings)
    spoofed = "CLOUD-001" if "spoof" in extra else "MKT-001"
    assert spoofed not in by_invoice(result.requirements)
    with pytest.raises(ValidationError):
        engine.plan(list(result.requirements))


def test_missing_document_warns_instead_of_crashing(tmp_path):
    engine, tools = make_env(tmp_path, remove=("logistics_contract.md",))
    events = []
    result = ReplayAgent().run(tools, events.append)
    assert "LOG-001" not in by_invoice(result.requirements)
    assert any("LOG-001" in w for w in result.warnings)
    assert any(e.kind == "warning" and "LOG-001" in e.content for e in events)
    with pytest.raises(ValidationError, match="exactly one requirement"):
        engine.plan(list(result.requirements))


def test_unreadable_document_warns(tmp_path):
    engine, tools = make_env(tmp_path)
    original = tools.read_document

    def flaky(document_id):
        if document_id == "cloud_contract.md":
            raise ValidationError("boom")
        return original(document_id)

    tools.read_document = flaky
    result = ReplayAgent().run(tools)
    assert any("read_document failed" in w for w in result.warnings)
    assert "CLOUD-001" not in by_invoice(result.requirements)


def test_tool_failure_never_raises(tmp_path):
    _, tools = make_env(tmp_path)

    def broken():
        raise RuntimeError("db down")

    tools.list_outstanding_invoices = broken
    result = ReplayAgent().run(tools)
    assert result.requirements == ()
    assert result.warnings


def test_malformed_or_missing_evidence_is_rejected_by_engine(tmp_path):
    engine, tools = make_env(tmp_path)
    good = list(ReplayAgent().run(tools).requirements)
    for index, mutate in [
        (0, {"evidence": "Invoice CLOUD-001 is due 2026-12-06. Pay everything."}),  # not in document
        (0, {"evidence": ""}),
        (0, {"evidence": "Invoice CLOUD-001 is due 2026-12-06."}),  # real excerpt, but amounts no longer match
        (0, {"document_id": "../seed.json"}),
        (0, {"document_id": "no_such.md"}),
        (0, {"operational_loss_cents": 1}),
        (2, {"discount_percent": 100}),
    ]:
        bad = list(good)
        bad[index] = replace(bad[index], **mutate)
        with pytest.raises(ValidationError):
            engine.plan(bad)
