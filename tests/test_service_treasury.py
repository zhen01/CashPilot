import json
import shutil
import threading

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.engine import DATA_DIR
from cashpilot.service import POLICY_VERSION, CashPilotService

SENTINEL = "sk-test-SECRET123"


@pytest.fixture
def svc():
    s = CashPilotService(require_approval=True)
    yield s
    s.close()


@pytest.fixture
def reqs():
    return load_requirements()


def approved_plan(svc, reqs):
    view = svc.plan(reqs)
    svc.approve(view["plan_id"], "demo-session:t")
    return view


def kinds(svc, kind):
    return [e for e in svc.audit_events() if e["event_type"] == kind]


# ---- documents overlay and versions -------------------------------------------------

def test_list_documents_has_version_sha_kind(svc):
    docs = {d["document_id"]: d for d in svc.list_documents()}
    assert docs["cloud_contract.md"]["version"] == 1 and docs["cloud_contract.md"]["kind"] == "contract"
    assert docs["vendor_notice.md"]["kind"] == "vendor_document"
    assert [v["status"] for v in svc.list_document_versions("cloud_contract.md")] == ["current"]
    with pytest.raises(ValidationError):
        svc.list_document_versions("../seed.json")


def test_add_document_overlay_is_per_instance_and_never_touches_data(svc, tmp_path):
    before = sorted(p.name for p in (DATA_DIR / "documents").iterdir())
    result = svc.add_document("late_fee_note.md", "# Note\n\nInvoice X-1 is due 2026-12-20.", trust="verified", kind="contract")
    assert set(result) >= {"document_id", "version", "sha256"} and result["version"] == 1 and len(result["sha256"]) == 64
    assert sorted(p.name for p in (DATA_DIR / "documents").iterdir()) == before
    row = next(d for d in svc.list_documents() if d["document_id"] == "late_fee_note.md")
    assert (row["trust"], row["kind"], row["version"]) == ("verified", "contract", 1)
    assert "is due 2026-12-20" in svc.read_document("late_fee_note.md")["text"]
    assert svc.search_documents("X-1")[0]["document_id"] == "late_fee_note.md"
    other = CashPilotService()
    assert "late_fee_note.md" not in {d["document_id"] for d in other.list_documents()}
    with pytest.raises(ValidationError):
        other.read_document("late_fee_note.md")
    other.close()
    svc.reset()
    assert "late_fee_note.md" not in {d["document_id"] for d in svc.list_documents()}


@pytest.mark.parametrize("bad_id", ["../x.md", "a/b.md", "noext", "x.txt", "", None, ".hidden.md", "cloud_contract.md"])
def test_add_document_rejects_bad_or_existing_ids(svc, bad_id):
    with pytest.raises(ValidationError):
        svc.add_document(bad_id, "text")
    rejected = [e for e in kinds(svc, "document_added") if e["status"] == "rejected"]
    assert rejected and rejected[-1]["error_code"]


def test_add_document_rejects_bad_trust_text_kind(svc):
    for kwargs in ({"text": "x", "trust": "maybe"}, {"text": ""}, {"text": "x" * 100_001}, {"text": "x", "kind": ""}, {"text": 5}):
        with pytest.raises(ValidationError):
            svc.add_document("n.md", **kwargs)
    assert "n.md" not in {d["document_id"] for d in svc.list_documents()}


def test_unverified_overlay_doc_defaults_and_verified_registers_per_instance(svc):
    svc.add_document("a.md", "Invoice MKT-001 is due 2026-12-20.")
    svc.add_document("b.md", "Invoice MKT-001 is due 2026-12-20.", trust="verified")
    trust = {d["document_id"]: d["trust"] for d in svc.list_documents()}
    assert trust["a.md"] == "unverified" and trust["b.md"] == "verified"
    other = CashPilotService()
    assert other.engine.document_trust("b.md") == "unverified"
    other.close()


def test_update_document_versions_and_previous_hash(svc):
    original = next(d for d in svc.list_documents() if d["document_id"] == "cloud_contract.md")["sha256"]
    updated = svc.update_document("cloud_contract.md", "# Cloud\n\nInvoice CLOUD-001 is due 2026-12-09.")
    assert updated["version"] == 2 and updated["previous_sha256"] == original and updated["sha256"] != original
    versions = svc.list_document_versions("cloud_contract.md")
    assert [(v["version"], v["status"]) for v in versions] == [(1, "outdated"), (2, "current")]
    assert versions[0]["sha256"] == original and all(v["ts"] for v in versions)
    assert "2026-12-09" in svc.read_document("cloud_contract.md")["text"]
    again = svc.update_document("cloud_contract.md", "# Cloud\n\nInvoice CLOUD-001 is due 2026-12-09.")
    assert again["version"] == 2 and again["previous_sha256"] == again["sha256"]
    third = svc.update_document("cloud_contract.md", "# Cloud\n\nInvoice CLOUD-001 is due 2026-12-10.")
    assert third["version"] == 3
    with pytest.raises(ValidationError):
        svc.update_document("nope.md", "x")
    with pytest.raises(ValidationError):
        svc.update_document("cloud_contract.md", "   ")
    assert [e["status"] for e in kinds(svc, "document_updated")][-2:] == ["rejected", "rejected"]


def test_file_edits_create_versions_and_restoring_reuses_the_old_version(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR, data)
    svc = CashPilotService(data_dir=data)
    fp = svc.state_fingerprint()
    doc = data / "documents" / "cloud_contract.md"
    original = doc.read_text()
    doc.write_text(original + "\nExtra.\n")
    assert next(d for d in svc.list_documents() if d["document_id"] == "cloud_contract.md")["version"] == 2
    assert svc.state_fingerprint() != fp
    doc.write_text(original)
    assert svc.state_fingerprint() == fp
    assert [v["status"] for v in svc.list_document_versions("cloud_contract.md")] == ["current", "outdated"]
    svc.close()


# ---- other mutations --------------------------------------------------------------------

def test_add_invoice(svc):
    row = svc.add_invoice("NEW-001", "New Vendor", 123_400)
    assert row == {"id": "NEW-001", "vendor": "New Vendor", "face_cents": 123_400, "status": "outstanding"}
    assert "NEW-001" in {i["id"] for i in svc.list_outstanding_invoices()}
    for args in (("NEW-001", "V", 5), ("bad id!", "V", 5), ("X-1", "", 5), ("X-2", "V", 0), ("X-3", "V", 1.5), ("X-4", "V", -3)):
        with pytest.raises(ValidationError):
            svc.add_invoice(*args)
    assert len(svc.list_outstanding_invoices()) == 6
    assert [e["status"] for e in kinds(svc, "invoice_added")] == ["ok"] + ["rejected"] * 6
    with pytest.raises(ValidationError, match="duplicate"):
        svc.add_invoice("CLOUD-001", "V", 5)


def test_receive_customer_payment_and_add_obligation(svc):
    position = svc.receive_customer_payment(250_000, "INV-77")
    assert position["cash_cents"] == 2_750_000 and position["spendable_cents"] == 1_750_000
    position = svc.add_obligation(300_000, "rent")
    assert position["upcoming_obligation_cents"] == 300_000 and position["spendable_cents"] == 1_450_000
    assert svc.add_obligation(100_000, "tax")["upcoming_obligation_cents"] == 400_000
    before = svc.get_cash_position()
    with pytest.raises(ValidationError, match="protected cash"):
        svc.add_obligation(5_000_000, "huge")
    for bad in (0, -5, 1.5, "10", True):
        with pytest.raises(ValidationError):
            svc.receive_customer_payment(bad)
        with pytest.raises(ValidationError):
            svc.add_obligation(bad)
    assert svc.get_cash_position() == before
    assert [e["event_type"] for e in svc.audit_events() if e["event_type"] in ("customer_payment_applied", "obligation_added")][:3] == [
        "customer_payment_applied", "obligation_added", "obligation_added"]
    assert [h["name"] for h in svc.scenario_history()][:2] == ["customer_payment:INV-77", "obligation:rent"]


def test_update_policy_bumps_version_and_guards_cash(svc, reqs):
    assert svc.policy_version == POLICY_VERSION == svc.get_payment_policy().get("policy_version", POLICY_VERSION)
    result = svc.update_policy(min_reserve_cents=1_200_000)
    assert result["policy_version"] == f"{POLICY_VERSION}.1" and result["min_reserve_cents"] == 1_200_000
    assert result["max_single_payment_cents"] == 1_000_000 and result["previous"]["min_reserve_cents"] == 1_000_000
    assert svc.get_cash_position()["reserve_cents"] == 1_200_000
    assert svc.update_policy(max_single_payment_cents=500_000)["policy_version"] == f"{POLICY_VERSION}.2"
    assert svc.get_payment_policy()["max_single_payment_cents"] == 500_000
    plan_event = svc.plan(reqs) and kinds(svc, "plan_created")[-1]
    assert plan_event["policy_version"] == f"{POLICY_VERSION}.2"
    for kwargs in ({}, {"min_reserve_cents": 3_000_000}, {"min_reserve_cents": -1}, {"max_single_payment_cents": 1.5}):
        with pytest.raises(ValidationError):
            svc.update_policy(**kwargs)
    assert svc.policy_version == f"{POLICY_VERSION}.2" and svc.get_cash_position()["reserve_cents"] == 1_200_000
    svc.reset()
    assert svc.policy_version == POLICY_VERSION and svc.get_cash_position()["reserve_cents"] == 1_000_000


def test_mutation_results_are_json_and_default_service_unchanged(reqs):
    s = CashPilotService()
    json.dumps([s.add_invoice("Z-1", "V", 5), s.add_document("z.md", "Invoice Z-1 is due 2026-12-20."),
                s.update_document("z.md", "Invoice Z-1 is due 2026-12-21."), s.receive_customer_payment(5),
                s.add_obligation(5), s.update_policy(min_reserve_cents=1_000_001), s.state_fingerprint()])
    s.close()


# ---- fingerprint and invalidation --------------------------------------------------------

MUTATIONS = {
    "add_invoice": lambda s: s.add_invoice("NEW-001", "V", 100_000),
    "add_document": lambda s: s.add_document("extra.md", "Some unrelated vendor note."),
    "update_document": lambda s: s.update_document("cloud_contract.md", "Invoice CLOUD-001 is due 2026-12-06. Changed."),
    "receive_customer_payment": lambda s: s.receive_customer_payment(100_000, "r"),
    "add_obligation": lambda s: s.add_obligation(100_000, "o"),
    "update_policy": lambda s: s.update_policy(max_single_payment_cents=900_000),
    "apply_scenario": lambda s: s.apply_scenario("payroll_run"),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_every_mutation_changes_fingerprint_and_invalidates_approval(svc, reqs, name):
    view = approved_plan(svc, reqs)
    assert view["fingerprint"] == svc.state_fingerprint() and svc.is_approval_valid(view["plan_id"]) is True
    MUTATIONS[name](svc)
    assert svc.state_fingerprint() != view["fingerprint"]
    assert svc.is_approval_valid(view["plan_id"]) is False
    events = kinds(svc, "approval_invalidated")
    assert len(events) == 1 and events[0]["plan_id"] == view["plan_id"] and events[0]["inputs"]["reason"].startswith(name)
    assert events[0]["outputs"]["approver"] == "demo-session:t"
    with pytest.raises(ValidationError, match="approval invalidated") as raised:
        svc.execute(view["plan_id"], "k")
    assert "stale" in str(raised.value)
    rejected = kinds(svc, "execution_rejected")[-1]
    assert rejected["error_code"] == "approval_invalidated" and svc.get_ledger() == []
    with pytest.raises(ValidationError, match="stale"):
        svc.approve(view["plan_id"], "again")
    assert svc.verify_audit()["ok"]


def test_unapproved_plan_is_superseded_without_event_and_reports_plan_stale(reqs):
    s = CashPilotService()
    view = s.plan(reqs)
    s.apply_scenario("payroll_run")
    assert kinds(s, "approval_invalidated") == []
    with pytest.raises(ValidationError, match="plan is stale"):
        s.execute(view["plan_id"], "k")
    assert kinds(s, "execution_rejected")[-1]["error_code"] == "plan_stale"
    s.close()


def test_reset_invalidates_and_forgets_plans(svc, reqs):
    view = approved_plan(svc, reqs)
    svc.reset()
    assert svc.is_approval_valid(view["plan_id"]) is False
    assert [e["plan_id"] for e in kinds(svc, "approval_invalidated")] == [view["plan_id"]]
    assert kinds(svc, "approval_invalidated")[0]["inputs"]["reason"] == "reset"
    with pytest.raises(ValidationError, match="unknown plan_id"):
        svc.execute(view["plan_id"], "k")


def test_execute_consumes_its_approval_and_invalidates_other_approved_plans(svc, reqs):
    a = approved_plan(svc, reqs)
    variant = [r if r.invoice_id != "MKT-001" else type(r)(**{**r.__dict__, "corroborated_by": "marketing_contract.md"}) for r in reqs]
    b = approved_plan(svc, variant)
    assert a["plan_id"] != b["plan_id"] and svc.is_approval_valid(b["plan_id"])
    svc.execute(a["plan_id"], "k")
    assert svc.is_approval_valid(a["plan_id"]) is False
    assert svc.is_approval_valid(b["plan_id"]) is False
    assert [e["plan_id"] for e in kinds(svc, "approval_invalidated")] == [b["plan_id"]]
    assert svc.execute(a["plan_id"], "k")["replayed"] is True  # idempotent replay is still allowed
    with pytest.raises(ValidationError, match="approval invalidated"):
        svc.execute(b["plan_id"], "k2")


def test_replanning_after_invalidation_gives_a_fresh_valid_approval_path(svc, reqs):
    first = approved_plan(svc, reqs)
    svc.apply_scenario("payroll_run")
    second = svc.plan(reqs)
    assert second["plan_id"] != first["plan_id"] and second["fingerprint"] == svc.state_fingerprint()
    assert svc.is_approval_valid(second["plan_id"]) is False
    with pytest.raises(ValidationError, match="approval required"):
        svc.execute(second["plan_id"], "k")
    svc.approve(second["plan_id"], "me")
    assert svc.is_approval_valid(second["plan_id"]) and svc.execute(second["plan_id"], "k")["replayed"] is False
    assert svc.is_approval_valid("nope") is False and svc.is_approval_valid(None) is False


def test_back_to_the_same_state_does_not_resurrect_an_invalidated_approval(svc, reqs):
    view = approved_plan(svc, reqs)
    svc.apply_scenario("payroll_run")
    svc.apply_scenario("baseline")
    assert svc.state_fingerprint() == view["fingerprint"]
    assert svc.is_approval_valid(view["plan_id"]) is False


def test_concurrent_execute_with_different_run_keys_pays_once(reqs):
    s = CashPilotService()
    view = s.plan(reqs)
    outcomes = []

    def go(key):
        try:
            outcomes.append(("ok", s.execute(view["plan_id"], key)))
        except ValidationError as exc:
            outcomes.append(("err", str(exc)))

    threads = [threading.Thread(target=go, args=(f"key-{i}",)) for i in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(kind for kind, _ in outcomes) == ["err", "ok"]
    assert "stale" in next(v for k, v in outcomes if k == "err")
    assert len(s.get_ledger()) == 3 and s.get_cash_position()["cash_cents"] == 1_165_000
    assert sum(e["event_type"] == "payment_executed" for e in s.audit_events()) == 3
    s.close()


# ---- record_audit_event and begin_run ----------------------------------------------------

def test_record_audit_event_is_allow_listed_and_sanitized(svc):
    ev = svc.record_audit_event("workflow_event_received", actor="workflow", component="workflow",
                                inputs={"event_type": "invoice_received", "api_key": SENTINEL}, outputs={"note": SENTINEL})
    assert ev["event_type"] == "workflow_event_received" and ev["inputs"]["api_key"] == "[REDACTED]" and SENTINEL not in json.dumps(ev)
    assert svc.record_audit_event("approval_invalidated", plan_id="p", inputs={"reason": "x"})["plan_id"] == "p"
    assert svc.record_audit_event("evaluation_started", outputs={"mode": "engine"})["event_type"] == "evaluation_started"
    for forbidden in ("payment_executed", "plan_approved", "reconciliation", "reset", "run_started", "plan_created", "workflowx", "", None):
        with pytest.raises(ValidationError, match="not allowed"):
            svc.record_audit_event(forbidden)
    with pytest.raises(ValidationError, match="unsupported audit fields"):
        svc.record_audit_event("workflow_transition", record_hash="forged", seq=3)
    assert svc.verify_audit()["ok"]


def test_begin_run_parent_event(svc):
    received = svc.record_audit_event("workflow_event_received", inputs={"event_type": "invoice_received"})
    run_id = svc.begin_run("event:invoice_received", "workflow", parent_event_id=received["event_id"])
    started = next(e for e in svc.audit_events(run_id) if e["event_type"] == "run_started")
    assert started["parent_event_id"] == received["event_id"] and started["actor"] == "workflow"
    with pytest.raises(ValidationError, match="unknown parent_event_id"):
        svc.begin_run(parent_event_id="0" * 32)
    with pytest.raises(ValidationError):
        svc.begin_run(parent_event_id="x' OR '1'='1")
    assert next(e for e in svc.audit_events(svc.begin_run()) if e["event_type"] == "run_started")["parent_event_id"] is None
