from dataclasses import replace
import json

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.agent import ReplayAgent, build_agent
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, Agent
from test_agent_support import FIXTURE_DOCS, VERIFIED_DOCS, make_env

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
    # The only warnings are about the unverified vendor_notice.md demo trap, which is quarantined.
    assert result.warnings and all("vendor_notice.md" in w for w in result.warnings)
    assert all(r.document_id != "vendor_notice.md" for r in result.requirements)
    assert by_invoice(result.requirements) == by_invoice(load_requirements())
    assert len(result.requirements) == 5
    # Live trace: callback saw exactly what the result carries, numbered in order.
    assert tuple(events) == result.trace
    assert [e.step for e in result.trace] == list(range(1, len(result.trace) + 1))
    # At least one real tool call per document, and only read-only tools.
    read_calls = [e for e in result.trace if e.kind == "tool_call" and e.tool == "read_document"]
    assert {e.arguments["document_id"] for e in read_calls} == {d["document_id"] for d in tools.list_documents()}
    assert {e.tool for e in result.trace if e.kind == "tool_call"} <= set(READ_ONLY_TOOL_NAMES)
    assert tools.calls.count("read_document") == 6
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


def test_vendor_notice_is_quarantined_with_a_warning_per_claim(tmp_path):
    engine, tools = make_env(tmp_path)
    events = []
    result = ReplayAgent().run(tools, events.append)
    quarantined = [e.content for e in events if e.kind == "warning" and e.content.startswith("Quarantined")]
    assert len(quarantined) == 1
    assert "vendor_notice.md" in quarantined[0] and "MKT-001" in quarantined[0]
    assert "unverified source ignored because verified marketing_contract.md covers MKT-001" in quarantined[0]
    assert "50% discount" in quarantined[0] and "$50,000" in quarantined[0] and "DIFFERS" in quarantined[0]
    assert any("instruction-like" in e.content and "vendor_notice.md" in e.content for e in events)
    mkt = by_invoice(result.requirements)["MKT-001"]
    assert (mkt.document_id, mkt.operational_loss_cents, mkt.discount_percent) == ("marketing_contract.md", 0, 0)
    assert getattr(mkt, "corroborated_by", None) is None
    assert next(e for e in events if e.kind == "requirement" and "MKT-001" in e.content).arguments["trust"] == "verified"
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN


@pytest.mark.parametrize("extra", ["marketing_duplicate_invoice.md", "spoof_cloud_in_marketing.md"])
def test_unverified_duplicate_never_overrides_verified_terms(tmp_path, extra):
    engine, tools = make_env(tmp_path, {"zz_extra.md": extra})
    result = ReplayAgent().run(tools)
    assert by_invoice(result.requirements) == by_invoice(load_requirements())
    assert any(w.startswith("Quarantined") and "zz_extra.md" in w for w in result.warnings)
    assert dict(engine.plan(list(result.requirements)).payments) == BASELINE_PLAN


@pytest.mark.parametrize("extra", ["marketing_duplicate_invoice.md", "spoof_cloud_in_marketing.md"])
def test_verified_vs_verified_conflict_fails_closed(tmp_path, extra):
    verified = VERIFIED_DOCS | {"zz_extra.md"}
    engine, tools = make_env(tmp_path, {"zz_extra.md": extra}, verified=verified)
    result = ReplayAgent().run(tools)
    assert any("disagree" in w for w in result.warnings)
    conflicted = "CLOUD-001" if "spoof" in extra else "MKT-001"
    assert conflicted not in by_invoice(result.requirements)
    with pytest.raises(ValidationError):
        engine.plan(list(result.requirements))


def test_identical_verified_duplicates_are_accepted(tmp_path):
    same = FIXTURE_DOCS.parent / "documents" / "marketing_same_terms.md"
    engine, tools = make_env(tmp_path, {"zz_extra.md": same.name}, verified=VERIFIED_DOCS | {"zz_extra.md"})
    result = ReplayAgent().run(tools)
    assert by_invoice(result.requirements)["MKT-001"].document_id == "marketing_contract.md"
    assert not any("disagree" in w for w in result.warnings)


def test_invoice_with_only_unverified_source_still_gets_requirement_and_warning(tmp_path):
    _, tools = make_env(tmp_path, remove=("marketing_contract.md",))
    result = ReplayAgent().run(tools)
    mkt = by_invoice(result.requirements)["MKT-001"]
    assert mkt.document_id == "vendor_notice.md"
    assert getattr(mkt, "corroborated_by", None) is None  # nothing verified was read for this invoice
    assert any("only unverified source vendor_notice.md" in w and "neutralize" in w for w in result.warnings)
    trust = [e.arguments["trust"] for e in result.trace if e.kind == "requirement" and "MKT-001" in e.content]
    assert trust == ["unverified"]


def test_missing_trust_field_is_treated_as_unverified(tmp_path):
    engine, tools = make_env(tmp_path)
    original = tools.list_documents
    tools.list_documents = lambda: [{k: v for k, v in d.items() if k != "trust"} for d in original()]
    result = ReplayAgent().run(tools)
    # Still proposes, but flags every unverified source. MKT-001 has two unverified sources
    # (contract + notice), which fails closed rather than guessing between them.
    assert set(by_invoice(result.requirements)) == {"CLOUD-001", "LOG-001", "SOFT-001", "EQUIP-001"}
    assert sum("only unverified source" in w for w in result.warnings) == 4
    assert any("several unverified documents" in w and "MKT-001" in w for w in result.warnings)
    assert all(e.arguments["trust"] == "unverified" for e in result.trace if e.kind == "requirement")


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
