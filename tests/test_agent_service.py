"""Agent against the real CashPilotService (Engine stream) through a read-only proxy."""

import json
from dataclasses import fields

import pytest

from cashpilot import Requirement, load_requirements
from cashpilot.agent import LLMAgent, ReplayAgent, build_agent
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, Agent, ReadOnlyTools
from cashpilot.service import CashPilotService
from test_agent_support import FakeClient, reply, tool_call

BASELINE_IDS = ["CLOUD-001", "LOG-001", "SOFT-001"]


VERIFIED = {"cloud_contract.md", "equipment_contract.md", "logistics_contract.md",
            "marketing_contract.md", "software_contract.md"}


class ReadOnlyProxy:
    """Exposes only the seven read-only tools; anything else raises AttributeError.

    Until the Engine's list_documents emits `trust`, the proxy adds it from a sources.json-style set
    (the five contracts verified, anything else unverified). Once the Engine emits it, its value wins.
    """

    def __init__(self, service):
        self._service = service
        self.calls: list[str] = []
        for name in READ_ONLY_TOOL_NAMES:
            setattr(self, name, self._wrap(name))

    def _wrap(self, name):
        def call(*args, **kwargs):
            self.calls.append(name)
            result = getattr(self._service, name)(*args, **kwargs)
            if name == "list_documents":
                result = [{"trust": "verified" if d["document_id"] in VERIFIED else "unverified", **d} for d in result]
            return result
        return call


@pytest.fixture
def service():
    svc = CashPilotService()
    yield svc
    svc.close()


def test_proxy_satisfies_read_only_tools_and_hides_writes(service):
    proxy = ReadOnlyProxy(service)
    assert isinstance(proxy, ReadOnlyTools)
    for forbidden in ("plan", "execute", "reset", "apply_scenario"):
        assert not hasattr(proxy, forbidden)


def test_replay_on_real_service_gives_baseline_plan_despite_vendor_notice(service):
    proxy = ReadOnlyProxy(service)
    result = ReplayAgent().run(proxy)
    docs = {d["document_id"] for d in service.list_documents()}
    assert "vendor_notice.md" in docs
    assert proxy.calls.count("read_document") == len(docs)
    assert {r.invoice_id for r in result.requirements} == {r.invoice_id for r in load_requirements()}
    assert all(r.document_id != "vendor_notice.md" for r in result.requirements)
    assert any(w.startswith("Quarantined") and "vendor_notice.md" in w and "MKT-001" in w for w in result.warnings)
    view = service.plan(list(result.requirements))
    assert [p["invoice_id"] for p in view["payments"]] == BASELINE_IDS
    assert (view["total_cents"], view["estimated_avoided_cost_cents"]) == (1_335_000, 1_535_000)
    assert view["payments"] == service.plan(load_requirements())["payments"]
    json.dumps(result.to_dict())


def test_build_agent_without_key_runs_on_service(service, monkeypatch):
    if not all("trust" in d for d in service.list_documents()):
        pytest.skip("Engine stream has not added `trust` to list_documents yet; the proxy tests cover this path")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    agent = build_agent()
    assert isinstance(agent, Agent) and agent.mode == "replay"
    result = agent.run(service)  # the full service also works
    assert result.mode == "replay"
    assert [p["invoice_id"] for p in service.plan(list(result.requirements))["payments"]] == BASELINE_IDS


def test_llm_agent_with_fake_client_on_service(service):
    proxy = ReadOnlyProxy(service)
    reqs = load_requirements()
    script = [reply(None, [tool_call("a", "list_documents", {}), tool_call("b", "list_outstanding_invoices", {})]),
              reply(None, [tool_call(f"r{i}", "read_document", {"document_id": d["document_id"]})
                           for i, d in enumerate(service.list_documents())]),
              reply(json.dumps({"requirements": [
                  {k: v for k, v in r.__dict__.items()} for r in reqs]}))]
    result = LLMAgent(client=FakeClient(script)).run(proxy)
    assert result.mode == "llm"
    assert len(result.warnings) == 1
    assert result.warnings[0].startswith("Quarantined") and "vendor_notice.md" in result.warnings[0]
    assert [p["invoice_id"] for p in service.plan(list(result.requirements))["payments"]] == BASELINE_IDS


def test_llm_failure_reports_replay_mode_with_warning(service):
    result = build_agent(client=FakeClient([ConnectionError("offline")])).run(ReadOnlyProxy(service))
    assert result.mode == "replay"
    assert any("(network)" in w for w in result.warnings) and any("Falling back" in w for w in result.warnings)
    assert [p["invoice_id"] for p in service.plan(list(result.requirements))["payments"]] == BASELINE_IDS


def test_service_trust_and_corroboration_fields_if_engine_has_landed(service):
    docs = service.list_documents()
    if not all("trust" in d for d in docs):
        pytest.skip("Engine stream has not added `trust` to list_documents yet")
    trust = {d["document_id"]: d["trust"] for d in docs}
    assert trust["vendor_notice.md"] == "unverified" and trust["cloud_contract.md"] == "verified"
    assert "corroborated_by" in {f.name for f in fields(Requirement)}
