import json

import pytest

from cashpilot import ValidationError, load_requirements
from cashpilot.service import CashPilotService


@pytest.fixture
def svc():
    s = CashPilotService(require_approval=True)
    yield s
    s.close()


@pytest.fixture
def reqs():
    return load_requirements()


def kinds(svc, kind):
    return [e for e in svc.audit_events() if e["event_type"] == kind]


def approved(svc, reqs):
    view = svc.plan(reqs)
    svc.approve(view["plan_id"], "demo-session:t")
    return view["plan_id"]


def test_revoke_makes_approval_invalid_and_blocks_execution(svc, reqs):
    plan_id = approved(svc, reqs)
    assert svc.is_approval_valid(plan_id)
    cash = svc.engine.state()["cash_cents"]
    result = svc.revoke_approval(plan_id, "rejected by approver")
    assert result == {"plan_id": plan_id, "revoked": True}
    assert svc.is_approval_valid(plan_id) is False
    with pytest.raises(ValidationError, match="approval revoked: rejected by approver"):
        svc.execute(plan_id, "run-1")
    assert svc.engine.state()["cash_cents"] == cash and svc.engine.ledger() == []
    rejected = kinds(svc, "execution_rejected")[-1]
    assert rejected["error_code"] == "approval_revoked" and rejected["status"] == "rejected"
    json.dumps(result)


def test_revoke_records_a_chained_audit_event_and_passes_verify(svc, reqs):
    plan_id = approved(svc, reqs)
    svc.revoke_approval(plan_id, "workflow superseded")
    (event,) = kinds(svc, "approval_revoked")
    approval = kinds(svc, "plan_approved")[-1]
    assert event["plan_id"] == plan_id and event["parent_event_id"] == approval["event_id"]
    assert event["inputs"]["reason"] == "workflow superseded" and event["outputs"]["approver"] == "demo-session:t"
    assert svc.verify_audit()["ok"]


def test_revoke_is_idempotent_and_records_one_event(svc, reqs):
    plan_id = approved(svc, reqs)
    assert svc.revoke_approval(plan_id, "first")["revoked"] is True
    assert svc.revoke_approval(plan_id, "second") == {"plan_id": plan_id, "revoked": True}
    assert len(kinds(svc, "approval_revoked")) == 1
    with pytest.raises(ValidationError, match="approval revoked: first"):
        svc.execute(plan_id, "run-1")


def test_revoke_without_a_live_approval_is_a_noop(svc, reqs):
    view = svc.plan(reqs)
    assert svc.revoke_approval(view["plan_id"], "nothing to revoke") == {"plan_id": view["plan_id"], "revoked": False}
    assert kinds(svc, "approval_revoked") == []


def test_unknown_plan_and_bad_arguments_raise(svc, reqs):
    for bad in ("nope", None, 7):
        with pytest.raises(ValidationError, match="unknown plan_id"):
            svc.revoke_approval(bad, "why")
    plan_id = approved(svc, reqs)
    for reason in ("", "   ", None, 3):
        with pytest.raises(ValidationError, match="reason"):
            svc.revoke_approval(plan_id, reason)
    assert svc.is_approval_valid(plan_id) and kinds(svc, "approval_revoked") == []


def test_explicit_reapproval_authorizes_a_revoked_plan_again(svc, reqs):
    plan_id = approved(svc, reqs)
    svc.revoke_approval(plan_id, "changed my mind")
    # replanning identical content does not resurrect the approval
    assert svc.plan(reqs)["plan_id"] == plan_id and not svc.is_approval_valid(plan_id)
    with pytest.raises(ValidationError, match="approval revoked"):
        svc.execute(plan_id, "run-1")
    svc.approve(plan_id, "demo-session:t2")
    assert svc.is_approval_valid(plan_id)
    assert svc.revoke_approval(plan_id, "again") == {"plan_id": plan_id, "revoked": True}
    assert len(kinds(svc, "approval_revoked")) == 2
    svc.approve(plan_id, "demo-session:t3")
    assert svc.execute(plan_id, "run-2")["cash_after_cents"] == 1_165_000


def test_revoking_after_execution_changes_nothing(svc, reqs):
    plan_id = approved(svc, reqs)
    svc.execute(plan_id, "run-1")
    assert svc.revoke_approval(plan_id, "too late") == {"plan_id": plan_id, "revoked": False}
    assert kinds(svc, "approval_revoked") == []
    assert svc.execute(plan_id, "run-1")["replayed"] is True  # idempotent replay is unaffected


def test_revoked_plan_not_invalidated_twice_by_state_change(svc, reqs):
    plan_id = approved(svc, reqs)
    svc.revoke_approval(plan_id, "no")
    svc.receive_customer_payment(100_000, "ACME")
    assert kinds(svc, "approval_invalidated") == [] and not svc.is_approval_valid(plan_id)
    with pytest.raises(ValidationError, match="approval revoked"):
        svc.execute(plan_id, "run-1")


def test_revocation_appears_in_the_passport_invalidations(svc, reqs):
    plan_id = approved(svc, reqs)
    svc.revoke_approval(plan_id, "oops")
    svc.approve(plan_id, "demo-session:t2")
    svc.execute(plan_id, "run-1")
    passport = svc.decision_passport(1)
    assert [e["event_type"] for e in passport["recorded"]["invalidations"]] == ["approval_revoked"]
    assert passport["recorded"]["approval"]["actor"] == "demo-session:t2"
