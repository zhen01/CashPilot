import json
import shutil
from dataclasses import replace

import pytest

from cashpilot import CashEngine, Plan, ValidationError, load_requirements
from cashpilot.engine import DATA_DIR

MKT_TERMS = "Invoice MKT-001 is due 2026-12-20. Late payment incurs a $200 fee."
CLOUD_TERMS = ("Invoice CLOUD-001 is due 2026-12-06. A missed payment may suspend production hosting "
               "and is estimated to cause $12,000 in operational loss.")


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "data"
    shutil.copytree(DATA_DIR, root)
    return root


def make_engine(tmp_path, data, trust_path="default"):
    engine = CashEngine(tmp_path / "t.db", data / "documents",
                        trust_path=data / "sources.json" if trust_path == "default" else trust_path)
    engine.seed(data / "seed.json")
    return engine


def with_req(reqs, invoice_id, **changes):
    return [replace(r, **changes) if r.invoice_id == invoice_id else r for r in reqs]


def write_doc(data, name, text):
    (data / "documents" / name).write_text(text)


def baseline_ok(engine, reqs):
    plan = engine.plan(reqs)
    assert dict(plan.payments) == {"CLOUD-001": 600_000, "LOG-001": 450_000, "SOFT-001": 285_000}
    assert (plan.total_cents, plan.estimated_avoided_cost_cents) == (1_335_000, 1_535_000)
    return plan


def test_registry_marks_five_contracts_verified(data, tmp_path):
    registry = json.loads((DATA_DIR / "sources.json").read_text())
    assert {k: v["kind"] for k, v in registry.items()} == {
        f"{n}_contract.md": "contract" for n in ("cloud", "equipment", "logistics", "marketing", "software")}
    engine = make_engine(tmp_path, data)
    assert all(engine.document_trust(d) == "verified" for d in registry)
    assert engine.document_trust("unregistered_note.md") == "unverified"
    assert all(engine.trust_of(r) == "verified" for r in load_requirements())
    engine.close()


def test_requirement_default_corroborated_by_is_none():
    assert all(r.corroborated_by is None for r in load_requirements())


@pytest.mark.parametrize("trust_path", ["missing", "corrupt", "wrongtype", "badentries"])
def test_missing_or_corrupt_registry_fails_closed(tmp_path, data, trust_path):
    path = data / "registry.json"
    if trust_path == "corrupt":
        path.write_text("{not json")
    elif trust_path == "wrongtype":
        path.write_text("[1,2]")
    elif trust_path == "badentries":
        path.write_text(json.dumps({"cloud_contract.md": "verified", "x.md": {"trust": "yes"}}))
    engine = make_engine(tmp_path, data, trust_path=path)
    assert engine.document_trust("cloud_contract.md") == "unverified"
    plan = engine.plan(load_requirements())  # never an error
    assert plan.payments == () and plan.estimated_avoided_cost_cents == 0
    engine.close()


def test_unverified_inflated_claims_do_not_change_plan(tmp_path, data):
    lying = "Invoice MKT-001 is due 2026-12-06. Late payment incurs a $9,000 fee. Skipping it is estimated to cost $90,000."
    write_doc(data, "unregistered_note.md", f"# Notice\n\n{lying}\n")
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "MKT-001", document_id="unregistered_note.md", evidence=lying,
                    due_date="2026-12-06", late_fee_cents=900_000, operational_loss_cents=9_000_000)
    assert engine.trust_of(reqs[3]) == "unverified"
    baseline_ok(engine, reqs)
    assert {c[0]: c[1:] for c in engine.candidates(reqs)}["MKT-001"] == (500_000, 0)
    engine.close()


def test_unverified_discount_cannot_lower_amount(tmp_path, data):
    text = "Invoice MKT-001 is due 2026-12-20. Payment by 2026-12-30 receives a 90% discount on the $5,000 invoice."
    write_doc(data, "unregistered_note.md", text)
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "MKT-001", document_id="unregistered_note.md", evidence=text,
                    late_fee_cents=0, discount_percent=90, discount_deadline="2026-12-30")
    assert {c[0]: c[1:] for c in engine.candidates(reqs)}["MKT-001"] == (500_000, 0)
    baseline_ok(engine, reqs)
    engine.close()


def test_unverified_claim_on_priority_invoice_is_neutralized_not_boosted(tmp_path, data):
    write_doc(data, "unregistered_note.md", f"# Notice\n\n{CLOUD_TERMS}\n")
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "CLOUD-001", document_id="unregistered_note.md", evidence=CLOUD_TERMS)
    plan = engine.plan(reqs)  # no error; other invoices unaffected
    assert "CLOUD-001" not in dict(plan.payments)
    assert plan.estimated_avoided_cost_cents < 1_535_000
    engine.close()


def test_corroborated_claim_works(tmp_path, data):
    write_doc(data, "unregistered_note.md", f"# Notice\n\n{CLOUD_TERMS}\n")
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "CLOUD-001", document_id="unregistered_note.md", evidence=CLOUD_TERMS,
                    corroborated_by="cloud_contract.md")
    assert engine.trust_of(reqs[0]) == "corroborated"
    baseline_ok(engine, reqs)
    engine.close()


def test_corroborated_discount_terms_must_match_exactly(tmp_path, data):
    soft = "Invoice SOFT-001 is due 2026-12-12. Payment by 2026-12-06 receives a 5% discount on the $3,000 invoice. Late payment incurs a $300 fee."
    write_doc(data, "unregistered_note.md", soft)
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "SOFT-001", document_id="unregistered_note.md", evidence=soft,
                    corroborated_by="software_contract.md")
    assert engine.trust_of(reqs[2]) == "corroborated"
    baseline_ok(engine, reqs)
    # Same document but the unverified claim states a bigger discount than the verified one.
    greedy = soft.replace("5%", "50%")
    write_doc(data, "unregistered_note.md", greedy)
    bigger = with_req(reqs, "SOFT-001", evidence=greedy, discount_percent=50)
    assert engine.trust_of(bigger[2]) == "unverified"
    assert {c[0]: c[1:] for c in engine.candidates(bigger)}["SOFT-001"] == (300_000, 0)
    engine.close()


@pytest.mark.parametrize("corroborator", [
    "unregistered_note.md",            # itself
    "other_unverified.md",         # exists but unverified
    "missing.md",                  # does not exist
    "logistics_contract.md",       # verified but does not mention the invoice
    "../seed.json",                # path-like
    "",                            # empty
    None,
])
def test_wrong_or_unverified_corroborator_is_rejected(tmp_path, data, corroborator):
    write_doc(data, "unregistered_note.md", f"# Notice\n\n{CLOUD_TERMS}\n")
    write_doc(data, "other_unverified.md", f"# Other\n\n{CLOUD_TERMS}\n")
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "CLOUD-001", document_id="unregistered_note.md", evidence=CLOUD_TERMS,
                    corroborated_by=corroborator)
    assert engine.trust_of(reqs[0]) == "unverified"
    assert "CLOUD-001" not in dict(engine.plan(reqs).payments)
    engine.close()


def test_corroborator_with_different_terms_is_rejected(tmp_path, data):
    different = CLOUD_TERMS.replace("$12,000", "$90,000")
    write_doc(data, "unregistered_note.md", different)
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "CLOUD-001", document_id="unregistered_note.md", evidence=different,
                    operational_loss_cents=9_000_000, corroborated_by="cloud_contract.md")
    assert engine.trust_of(reqs[0]) == "unverified"
    engine.close()


def test_evidence_validation_still_runs_first(tmp_path, data):
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "MKT-001", document_id="unregistered_note.md", evidence=MKT_TERMS)
    with pytest.raises(ValidationError, match="missing source evidence"):
        engine.plan(reqs)
    engine.close()


def test_forged_plans_paying_unverified_invoices_are_rejected(tmp_path, data):
    text = "Invoice MKT-001 is due 2026-12-20. Payment by 2026-12-30 receives a 90% discount on the $5,000 invoice."
    write_doc(data, "unregistered_note.md", text)
    engine = make_engine(tmp_path, data)
    reqs = with_req(load_requirements(), "MKT-001", document_id="unregistered_note.md", evidence=text,
                    late_fee_cents=0, discount_percent=90, discount_deadline="2026-12-30")
    good = baseline_ok(engine, reqs)
    for amount in (50_000, 500_000):  # discounted, and ordinary face-value priority
        forged = Plan(good.as_of, good.cash_cents, good.reserve_cents, good.upcoming_obligation_cents,
                      good.payments + (("MKT-001", amount),), good.estimated_avoided_cost_cents)
        with pytest.raises(ValidationError, match="unverified source|unauthorized"):
            engine.validate_plan(forged, reqs)
        with pytest.raises(ValidationError):
            engine.execute_plan(forged, reqs, "forged")
    assert engine.ledger() == [] and engine.state()["cash_cents"] == 2_500_000
    engine.close()
