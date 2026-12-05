import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.contracts import READ_ONLY_TOOL_NAMES, ReadOnlyTools, Service
from cashpilot.engine import DATA_DIR
from cashpilot.service import CashPilotService


@pytest.fixture
def service():
    svc = CashPilotService()
    yield svc
    svc.close()


@pytest.fixture
def reqs():
    return load_requirements()


def ids(view):
    return [p["invoice_id"] for p in view["payments"]]


def test_protocols_and_json_serializable(service, reqs):
    assert isinstance(service, Service)
    assert isinstance(service, ReadOnlyTools)
    view = service.plan(reqs)
    outputs = [
        service.get_cash_position(), service.list_outstanding_invoices(), service.get_payment_policy(),
        service.list_documents(), service.read_document("cloud_contract.md"), service.search_documents("fee"),
        service.get_ledger(), service.list_scenarios(), view, service.execute(view["plan_id"], "k1"),
        service.apply_scenario("customer_receipt"), service.get_ledger(),
    ]
    json.dumps(outputs)
    assert all(hasattr(service, name) for name in READ_ONLY_TOOL_NAMES)


def test_tool_shapes(service):
    assert service.get_cash_position() == {
        "as_of": "2026-12-05", "cash_cents": 2_500_000, "reserve_cents": 1_000_000,
        "upcoming_obligation_cents": 0, "spendable_cents": 1_500_000,
    }
    invoices = service.list_outstanding_invoices()
    assert len(invoices) == 5
    assert set(invoices[0]) == {"id", "vendor", "face_cents"}
    policy = service.get_payment_policy()
    assert policy["max_single_payment_cents"] == 1_000_000
    assert policy["sandbox_only"] is True and policy["whole_invoices_only"] is True
    assert policy["rules"] and all(isinstance(r, str) for r in policy["rules"])
    docs = service.list_documents()
    assert len(docs) == 6
    by_id = {d["document_id"]: d for d in docs}
    assert (by_id["vendor_notice.md"]["title"], by_id["vendor_notice.md"]["trust"], by_id["vendor_notice.md"]["kind"]) == (
        "Vendor notice (synthetic email, unverified)", "unverified", "vendor_document")
    assert all(len(d["sha256"]) == 64 for d in docs)
    assert all(set(d) == {"document_id", "title", "trust", "version", "sha256", "kind"} for d in docs)
    assert (by_id["cloud_contract.md"]["title"], by_id["cloud_contract.md"]["trust"]) == ("Cloud infrastructure agreement (synthetic)", "verified")
    assert (by_id["cloud_contract.md"]["version"], by_id["cloud_contract.md"]["kind"]) == (1, "contract")
    doc = service.read_document("software_contract.md")
    assert set(doc) == {"document_id", "text"} and "5% discount" in doc["text"]
    assert service.get_ledger() == []


def test_spendable_is_clamped_at_zero(tmp_path):
    seed = json.loads((DATA_DIR / "seed.json").read_text())
    seed.update(cash_cents=1_000_000)
    path = tmp_path / "seed.json"
    path.write_text(json.dumps(seed))
    svc = CashPilotService(seed_path=path)
    assert svc.get_cash_position()["spendable_cents"] == 0
    svc.close()


@pytest.mark.parametrize("bad", ["../seed.json", "../../etc/passwd", "/etc/passwd", "..", "", "cloud_contract.md/../seed.json",
                                 "nope.md", "cloud_contract", "cloud_contract.md\x00", "..\\seed.json", None, 5])
def test_read_document_rejects_traversal_and_unknown(service, bad):
    with pytest.raises(ValidationError):
        service.read_document(bad)


def test_read_document_rejects_symlink_escape(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR, data)
    (tmp_path / "secret.md").write_text("secret")
    (data / "documents" / "leak.md").symlink_to(tmp_path / "secret.md")
    svc = CashPilotService(data_dir=data)
    with pytest.raises(ValidationError):
        svc.read_document("leak.md")
    assert "leak.md" not in {d["document_id"] for d in svc.list_documents()}
    svc.close()


def test_search_documents_case_insensitive_sentences(service):
    hits = service.search_documents("LATE PAYMENT INCURS")
    assert {h["document_id"] for h in hits} == {
        "equipment_contract.md", "logistics_contract.md", "marketing_contract.md", "software_contract.md", "vendor_notice.md"}
    assert {"document_id": "logistics_contract.md", "excerpt": "Late payment incurs a $900 fee."} in hits
    assert service.search_documents("zzz-no-match") == []
    assert service.search_documents("") == []


def test_baseline_plan_view(service, reqs):
    view = service.plan(reqs)
    assert ids(view) == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert view["total_cents"] == 1_335_000
    assert view["estimated_avoided_cost_cents"] == 1_535_000
    assert view["cash_after_cents"] == 1_165_000
    assert view["spendable_cents"] == 1_500_000
    by_id = {p["invoice_id"]: p for p in view["payments"]}
    soft = by_id["SOFT-001"]
    assert (soft["face_cents"], soft["amount_cents"], soft["discount_cents"]) == (300_000, 285_000, 15_000)
    assert soft["avoided_cost_cents"] == 45_000
    assert by_id["CLOUD-001"]["discount_cents"] == 0 and by_id["CLOUD-001"]["avoided_cost_cents"] == 1_200_000
    assert sum(p["avoided_cost_cents"] for p in view["payments"]) == view["estimated_avoided_cost_cents"]
    for p in view["payments"]:
        req = next(r for r in reqs if r.invoice_id == p["invoice_id"])
        assert (p["document_id"], p["evidence"]) == (req.document_id, req.evidence)
        assert p["evidence"] in service.read_document(p["document_id"])["text"]
    assert set(view) == {"plan_id", "as_of", "cash_cents", "reserve_cents", "upcoming_obligation_cents", "spendable_cents",
                         "payments", "deferred", "total_cents", "cash_after_cents", "estimated_avoided_cost_cents",
                         "fingerprint", "needs_review"}
    assert view["needs_review"] == [] and view["fingerprint"] == service.state_fingerprint()


def test_deferred_reasons(service, reqs, tmp_path):
    view = service.plan(reqs)
    deferred = {d["invoice_id"]: d for d in view["deferred"]}
    assert set(deferred) == {"MKT-001", "EQUIP-001"}
    assert all(d["vendor"] and d["reason"] for d in deferred.values())
    assert deferred["MKT-001"]["reason"].startswith("No avoidable cost")
    assert deferred["EQUIP-001"]["reason"].startswith("Over capacity")
    # Over single-payment limit: shrink the policy cap below the cloud invoice.
    seed = json.loads((DATA_DIR / "seed.json").read_text())
    seed["max_single_payment_cents"] = 500_000
    path = tmp_path / "seed.json"
    path.write_text(json.dumps(seed))
    svc = CashPilotService(seed_path=path)
    view = svc.plan(reqs)
    deferred = {d["invoice_id"]: d["reason"] for d in view["deferred"]}
    assert deferred["CLOUD-001"].startswith("Over single-payment limit")
    assert "CLOUD-001" not in ids(view)
    svc.close()


def test_plan_id_is_stable_and_changes_with_content(service, reqs):
    first = service.plan(reqs)["plan_id"]
    assert service.plan(reqs)["plan_id"] == first
    assert service.plan(list(reversed(reqs)))["plan_id"] == first
    service.apply_scenario("payroll_run")
    assert service.plan(reqs)["plan_id"] != first
    twin = CashPilotService()
    assert twin.plan(reqs)["plan_id"] == first
    twin.close()


def test_plan_rejects_unsupported_requirements(service, reqs):
    with pytest.raises(ValidationError):
        service.plan(reqs[:4])
    with pytest.raises(ValidationError, match="do not match evidence"):
        service.plan([replace(reqs[0], operational_loss_cents=2_000_000)] + reqs[1:])
    with pytest.raises(ValidationError):
        service.plan([replace(reqs[0], due_date="not-a-date")] + reqs[1:])
    with pytest.raises(ValidationError):
        service.plan([{"invoice_id": "CLOUD-001"}])
    with pytest.raises(ValidationError, match="evidence"):
        service.plan([replace(reqs[0], evidence="Invoice CLOUD-001 is due 2026-12-06. Pay everything now.")] + reqs[1:])
    assert service.get_ledger() == []


def test_execute_is_idempotent_and_sandboxed(service, reqs):
    view = service.plan(reqs)
    result = service.execute(view["plan_id"], "run-1")
    assert result["replayed"] is False
    assert [p["invoice_id"] for p in result["payments"]] == ["CLOUD-001", "LOG-001", "SOFT-001"]
    assert all(p["sandbox"] is True for p in result["payments"])
    assert result["cash_after_cents"] == 1_165_000 == service.get_cash_position()["cash_cents"]
    again = service.execute(view["plan_id"], "run-1")
    assert again["replayed"] is True
    assert again["payments"] == result["payments"] and again["cash_after_cents"] == 1_165_000
    assert len(service.get_ledger()) == 3
    assert [r["id"] for r in service.list_outstanding_invoices()] == ["EQUIP-001", "MKT-001"]


def test_execute_rejects_stale_unknown_and_bad_keys(service, reqs):
    view = service.plan(reqs)
    with pytest.raises(ValidationError, match="unknown plan_id"):
        service.execute("deadbeef", "k")
    with pytest.raises(ValidationError, match="run key"):
        service.execute(view["plan_id"], "")
    service.apply_scenario("payroll_run")
    with pytest.raises(ValidationError, match="stale"):
        service.execute(view["plan_id"], "k")
    assert service.get_ledger() == []
    # A different run key cannot re-pay an already executed plan.
    fresh = service.plan(reqs)
    service.execute(fresh["plan_id"], "a")
    with pytest.raises(ValidationError, match="stale"):
        service.execute(fresh["plan_id"], "b")
    assert len(service.get_ledger()) == 2


def test_scenarios_listed_and_change_plan(service, reqs):
    scenarios = service.list_scenarios()
    names = [s["name"] for s in scenarios]
    assert names[0] == "baseline" and len(names) >= 2
    assert all(set(s) == {"name", "title", "description"} for s in scenarios)
    baseline = service.plan(reqs)
    position = service.apply_scenario("payroll_run")
    assert position["upcoming_obligation_cents"] == 400_000 and position["spendable_cents"] == 1_100_000
    changed = service.plan(reqs)
    assert ids(changed) == ["CLOUD-001", "LOG-001"]
    assert changed["total_cents"] <= position["spendable_cents"]
    assert changed["cash_after_cents"] - position["upcoming_obligation_cents"] >= position["reserve_cents"]
    assert "SOFT-001" in {d["invoice_id"] for d in changed["deferred"]}
    assert changed["plan_id"] != baseline["plan_id"]
    back = service.apply_scenario("baseline")
    assert back["upcoming_obligation_cents"] == 0
    assert ids(service.plan(reqs)) == ids(baseline)
    with pytest.raises(ValidationError, match="unknown scenario"):
        service.apply_scenario("nope")


def test_scenarios_are_audited(service):
    service.apply_scenario("payroll_run")
    service.apply_scenario("baseline")
    history = service.scenario_history()
    assert [h["name"] for h in history] == ["payroll_run", "baseline"]
    assert history[0]["obligation_before_cents"] == 0 and history[0]["obligation_after_cents"] == 400_000
    json.dumps(history)


def test_customer_receipt_applies_once(service):
    first = service.apply_scenario("customer_receipt")
    assert first["cash_cents"] == 3_100_000
    assert service.apply_scenario("customer_receipt")["cash_cents"] == 3_100_000


def test_reset_restores_seed(service, reqs):
    view = service.plan(reqs)
    service.execute(view["plan_id"], "r")
    service.apply_scenario("customer_receipt")
    service.reset()
    assert service.get_ledger() == []
    assert service.get_cash_position()["cash_cents"] == 2_500_000
    assert service.get_cash_position()["upcoming_obligation_cents"] == 0
    assert len(service.list_outstanding_invoices()) == 5
    assert service.scenario_history() == []
    with pytest.raises(ValidationError, match="unknown plan_id"):
        service.execute(view["plan_id"], "r2")
    assert service.plan(reqs)["plan_id"] == view["plan_id"]


def test_reset_recreates_file_database(tmp_path, reqs):
    svc = CashPilotService(tmp_path / "cp.db")
    svc.execute(svc.plan(reqs)["plan_id"], "x")
    svc.reset()
    assert svc.get_ledger() == [] and svc.get_cash_position()["cash_cents"] == 2_500_000
    svc.close()


def test_replan_after_execution_with_scenario_never_breaches_reserve(service, reqs):
    first = service.plan(reqs)
    service.execute(first["plan_id"], "demo-1")
    # Obligation scenarios that the remaining cash cannot protect are rejected and change nothing.
    with pytest.raises(ValidationError, match="protected cash"):
        service.apply_scenario("payroll_run")
    assert service.get_cash_position()["upcoming_obligation_cents"] == 0
    # Replanning after an inflow scenario only covers the invoices still outstanding.
    position = service.apply_scenario("customer_receipt")
    assert position["cash_cents"] == 1_765_000
    second = service.plan([r for r in reqs if r.invoice_id in {"MKT-001", "EQUIP-001"}])
    assert ids(second) == ["EQUIP-001"]
    result = service.execute(second["plan_id"], "demo-2")
    assert result["cash_after_cents"] == 1_365_000
    position = service.get_cash_position()
    assert position["cash_cents"] >= position["reserve_cents"] + position["upcoming_obligation_cents"]
    assert [r["invoice_id"] for r in service.get_ledger()] == ["CLOUD-001", "LOG-001", "SOFT-001", "EQUIP-001"]


def test_concurrent_executes_with_same_key_pay_once(service, reqs):
    view = service.plan(reqs)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: service.execute(view["plan_id"], "same"), range(4)))
    assert sum(not r["replayed"] for r in results) == 1
    assert len(service.get_ledger()) == 3
