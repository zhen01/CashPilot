"""Stub adapters honour the frozen contracts, and wiring falls back to them."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import wiring  # noqa: E402
from helpers import ReadOnlyView  # noqa: E402
from stubs import StubAgent, StubService  # noqa: E402

from cashpilot import ValidationError  # noqa: E402
from cashpilot.contracts import Agent, ReadOnlyTools, Service, TraceEvent  # noqa: E402


@pytest.fixture
def service():
    svc = StubService()
    yield svc
    svc.close()


def test_stubs_satisfy_protocols_and_are_json_safe(service):
    assert isinstance(service, Service)
    assert isinstance(StubAgent(), Agent)
    result = StubAgent().run(ReadOnlyView(service))
    plan = service.plan(list(result.requirements))
    json.dumps(plan)
    json.dumps(service.get_cash_position())
    json.dumps(service.list_scenarios())
    assert plan["total_cents"] == 1_335_000
    assert plan["estimated_avoided_cost_cents"] == 1_535_000
    assert {p["invoice_id"] for p in plan["payments"]} == {"CLOUD-001", "LOG-001", "SOFT-001"}


def test_agent_streams_events_and_sees_only_read_only_tools(service):
    seen: list[TraceEvent] = []
    result = StubAgent().run(ReadOnlyView(service), on_event=seen.append)
    assert tuple(seen) == result.trace and len(seen) > 5
    assert result.mode == "stub" and len(result.requirements) == 5
    view = ReadOnlyView(service)
    assert isinstance(view, ReadOnlyTools)
    for name in ("plan", "execute", "reset", "apply_scenario"):
        with pytest.raises(AttributeError):
            getattr(view, name)


def test_service_execute_is_idempotent_and_rejects_stale_and_unknown(service):
    reqs = list(StubAgent().run(ReadOnlyView(service)).requirements)
    plan = service.plan(reqs)
    first = service.execute(plan["plan_id"], "k1")
    assert first["cash_after_cents"] == 1_165_000 and not first["replayed"]
    again = service.execute(plan["plan_id"], "k1")
    assert again["replayed"] and len(service.get_ledger()) == 3
    with pytest.raises(ValidationError):
        service.execute(plan["plan_id"], "k2")  # stale
    with pytest.raises(ValidationError):
        service.execute("nope", "k3")
    with pytest.raises(ValidationError):
        service.read_document("../engine.py")


def test_wiring_falls_back_to_stubs(monkeypatch):
    monkeypatch.setenv("CASHPILOT_FORCE_STUBS", "1")
    service, s_backend = wiring.make_service()
    agent, a_backend = wiring.make_agent()
    assert (s_backend, a_backend) == ("stub", "stub")
    service.close()


def test_stub_explain_plan_and_scenarios_match_real_shapes(service):
    from cashpilot.service import CashPilotService

    real = CashPilotService()
    assert [s["name"] for s in service.list_scenarios()] == [s["name"] for s in real.list_scenarios()]
    for svc in (service, real):
        svc.apply_scenario("payroll_run")
        reqs = list(StubAgent().run(ReadOnlyView(svc)).requirements)
        plan = svc.plan(reqs)
        assert plan["total_cents"] == 1_050_000
        info = svc.explain_plan(plan["plan_id"])
        json.dumps(info)
        assert info["face_total_cents"] == 1_050_000 and info["discount_total_cents"] == 0 and info["discounts"] == []
        assert set(info) >= {"plan_id", "face_total_cents", "discount_total_cents", "total_cents", "discounts", "summary", "provenance"}
        svc.execute(plan["plan_id"], "k")
        assert svc.apply_scenario("customer_receipt")["cash_cents"] == 2_050_000
        again = svc.apply_scenario("customer_receipt")  # inflow applies once
        assert again["cash_cents"] == 2_050_000
        plan = svc.plan([r for r in reqs if r.invoice_id in {i["id"] for i in svc.list_outstanding_invoices()}])
        info = svc.explain_plan(plan["plan_id"])
        assert info["discount_total_cents"] == 15_000 and info["discounts"][0]["invoice_id"] == "SOFT-001"
        with pytest.raises(ValidationError):
            svc.explain_plan("nope")
