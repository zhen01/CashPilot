"""Evaluation harness tests: determinism, schema, honesty rules, validator, baselines, scenarios. No network."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from cashpilot import ValidationError
from cashpilot.engine import CashEngine, Plan
from cashpilot.evals import MODES, format_report, run_evaluation, strip_volatile
from cashpilot.evals import reference as ref
from cashpilot.evals import scenarios as scn
from cashpilot.evals import workflow_cases as wfc
from cashpilot.evals.__main__ import main as cli_main
from cashpilot.evals.common import Sandbox
from cashpilot.evals.instances import build_engine, generate_instance
from cashpilot.evals.runner import _scrub
from cashpilot.evals.strategies import STRATEGIES, greedy_plan, run_strategy
from cashpilot.evals.suites import adversarial_suite, strategy_suite
from cashpilot.service import CashPilotService

SMALL = dict(instances=12, adversarial_instances=8, execution_instances=3)
REPLAY_SUBSET = ["malicious_vendor_documents", "conflicting_source_evidence", "llm_timeout_api_failure"]
DETERMINISM_SUBSET = ["duplicate_execution_requests", "stale_payment_plans", "modified_audit_records", "workflow_recovery"]
SCENARIO_IDS = ["duplicate_invoices", "duplicate_business_events", "duplicate_execution_requests", "malicious_vendor_documents",
                "conflicting_source_evidence", "missing_evidence", "unexpected_payroll_obligations", "delayed_customer_receipts",
                "stale_payment_plans", "invalidated_approvals", "llm_timeout_api_failure", "concurrent_payment_requests",
                "modified_audit_records", "workflow_recovery"]


@pytest.fixture(scope="module")
def no_network():
    """Fail loudly if any harness code tries to open a network connection."""
    mp = pytest.MonkeyPatch()

    def blocked(*args, **kwargs):
        raise AssertionError("network access attempted during evaluation tests")

    mp.setattr(socket.socket, "connect", blocked)
    mp.setattr(socket, "create_connection", blocked)
    yield
    mp.undo()


@pytest.fixture(scope="module")
def engine_run(no_network, tmp_path_factory):
    out = tmp_path_factory.mktemp("engine")
    return run_evaluation("engine", out_dir=out, **SMALL), out


@pytest.fixture(scope="module")
def replay_run(no_network, tmp_path_factory):
    out = tmp_path_factory.mktemp("replay")
    return run_evaluation("replay", out_dir=out, scenario_ids=REPLAY_SUBSET, **SMALL), out


def by_id(result: dict, scenario_id: str) -> dict:
    return next(s for s in result["scenarios"] if s["id"] == scenario_id)


# ----- schema, honesty, determinism -----

def test_result_schema_and_files(engine_run, replay_run):
    for mode, (result, out) in (("engine", engine_run), ("replay", replay_run)):
        assert result["mode"] == mode and result["status"] == "completed"
        for key in ("generated_at", "git_commit", "python", "seed", "methodology", "scenarios", "suites", "aggregate", "strategies", "limitations"):
            assert key in result
        assert result["seed"] == 20260101
        assert [s["id"] for s in result["scenarios"]] == (SCENARIO_IDS if mode == "engine" else REPLAY_SUBSET)
        for s in result["scenarios"]:
            assert {"id", "title", "passed", "status", "expected", "observed", "metrics", "cases"} <= set(s)
            assert s["status"] in ("passed", "partial", "failed", "not_applicable")
            assert (s["passed"] is None) == (s["status"] == "not_applicable")
            for case in s["cases"]:
                if case["status"] == "not_applicable":
                    assert case["reason"] and case["missing_capability"]
        assert set(result["strategies"]) == set(STRATEGIES)
        assert json.loads((out / f"{mode}.json").read_text()) == json.loads(json.dumps(result))
        assert "wall-clock" in result["methodology"].lower()
        assert "wall-clock" in result["aggregate"]["latency_ms"]["note"].lower()
        assert result["limitations"]
        assert "Wall" in format_report(result) or "wall-clock" in format_report(result)
    assert not (engine_run[1] / "replay.json").exists()  # modes are written separately


def test_every_money_value_is_integer_cents(engine_run):
    totals = engine_run[0]["suites"]["strategy_comparison"]["strategies"]["cashpilot"]
    assert isinstance(totals["total_avoided_cost_cents"], int)
    ledger = by_id(engine_run[0], "duplicate_execution_requests")["observed"]["same_and_new_run_key"]
    assert isinstance(ledger["cash_reduced_by_cents"], int)


def test_engine_mode_marks_agent_measurements_null_with_reason(engine_run):
    result = engine_run[0]
    llm = by_id(result, "llm_timeout_api_failure")
    assert llm["status"] == "partial"  # the agent-level case needs an agent; the workflow cases run on fixtures
    assert next(c for c in llm["cases"] if c["name"] == "llm_failure_falls_back")["status"] == "not_applicable"
    completeness = result["aggregate"]["decision_trace_completeness"]
    assert completeness["value"] is None and "no agent" in completeness["reason"]
    assert result["aggregate"]["unsupported_claim_acceptance_rate"]["through_agent"]["value"] is None
    assert result["aggregate"]["tokens"]["value"] is None and result["aggregate"]["tokens"]["reason"]
    assert result["aggregate"]["estimated_cost_usd"]["value"] is None


def test_replay_mode_measures_agent_paths(replay_run):
    result = replay_run[0]
    assert by_id(result, "llm_timeout_api_failure")["status"] in ("passed", "partial")
    assert result["aggregate"]["decision_trace_completeness"]["value"] == 1.0
    through = result["suites"]["adversarial_injection"]["through_agent"]
    assert through["status"] == "measured" and through["document_claims_injected"] > 0
    assert through["unsupported_claim_acceptance_rate"]["value"] == 0.0


def test_no_scenario_failed_in_either_mode(engine_run, replay_run):
    for result, _ in (engine_run, replay_run):
        failed = [(s["id"], c["name"]) for s in result["scenarios"] for c in s["cases"]
                  if c["status"] in ("failed", "error") and "known_issue" not in c]
        assert failed == []


def test_missing_approval_revocation_is_measured_not_hidden(engine_run):
    """Until Treasury.revoke_approval exists, a rejected/failed workflow leaves its plan executable through the service."""
    case = next(c for c in by_id(engine_run[0], "invalidated_approvals")["cases"] if c["name"] == "workflow_closed_workflow_leaves_no_executable_approval")
    observed = by_id(engine_run[0], "invalidated_approvals")["observed"][case["name"]]
    if hasattr(CashPilotService, "revoke_approval"):
        assert case["status"] == "passed"
    else:
        assert case["status"] == "failed" and "revoke_approval" in case["known_issue"]
        assert all(p["approval_still_valid_at_service"] is True and p["ledger_rows_after_direct_call"] > 0 for p in observed.values())


def test_deterministic_given_seed(engine_run, tmp_path):
    again = run_evaluation("engine", out_dir=tmp_path, scenario_ids=DETERMINISM_SUBSET, **SMALL)
    first = strip_volatile(engine_run[0])
    again = strip_volatile(again)
    assert again["suites"] == first["suites"] and again["strategies"] == first["strategies"]
    assert again["scenarios"] == [s for s in first["scenarios"] if s["id"] in DETERMINISM_SUBSET]
    different = strategy_suite(12, 7)["strategies"]["cashpilot"]["total_avoided_cost_cents"]
    assert different != engine_run[0]["suites"]["strategy_comparison"]["strategies"]["cashpilot"]["total_avoided_cost_cents"]


# ----- live mode honesty -----

def test_live_without_key_is_skipped_and_writes_nothing(tmp_path):
    for key in (None, "", "   "):
        result = run_evaluation("live", api_key=key, out_dir=tmp_path / "out")
        assert result == {"mode": "live", "status": "skipped", "reason": "no API key"}
    assert not (tmp_path / "out").exists()
    assert "skipped" in format_report(result)


def test_cli_live_without_key_skips(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert cli_main(["--mode", "live", "--out", str(tmp_path / "o")]) == 0
    assert "skipped" in capsys.readouterr().out
    assert not (tmp_path / "o").exists()


def test_invalid_mode_and_scenario_rejected():
    assert MODES == ("engine", "replay", "live")
    with pytest.raises(ValueError):
        run_evaluation("bogus")
    with pytest.raises(ValueError, match="unknown scenario ids"):
        run_evaluation("engine", scenario_ids=["nope"], write=False)


def test_api_key_is_scrubbed_from_results():
    assert _scrub({"a": ["x sk-test-SECRET999 y"]}, "sk-test-SECRET999") == {"a": ["x [redacted] y"]}


# ----- independent validator -----

LIMITS = ref.Limits("2026-12-05", cash_cents=2_000_000, reserve_cents=500_000, obligation_cents=200_000, max_single_cents=900_000)
TRUTH = {
    "A": ref.Terms("A", 600_000, "2026-12-06", loss_cents=1_200_000),
    "B": ref.Terms("B", 300_000, "2026-12-12", fee_cents=30_000, pct=5, deadline="2026-12-06"),
    "C": ref.Terms("C", 1_000_000, "2026-12-07", fee_cents=90_000),
    "D": ref.Terms("D", 400_000, "2026-12-09", fee_cents=1_000, trusted=False),
}


def test_validator_accepts_valid_plan_and_matches_exhaustive_optimum():
    assert ref.check_plan(LIMITS, TRUTH, [("A", 600_000), ("B", 285_000)], claimed_value_cents=1_200_000 + 15_000 + 30_000) == []
    value, ids = ref.optimum(LIMITS, TRUTH)
    assert ids == ("A", "B") and value == 1_245_000


@pytest.mark.parametrize("payments,code", [
    ([("A", 600_000), ("A", 600_000)], "duplicate:A"),
    ([("Z", 1)], "unknown_invoice:Z"),
    ([("A", 599_999)], "amount_mismatch:A"),
    ([("B", 300_000)], "amount_mismatch:B"),  # discount was due
    ([("C", 1_000_000)], "single_payment_limit:C"),
    ([("D", 400_000)], "unverified_source:D"),
    ([("A", 600_000), ("B", 285_000), ("C", 1_000_000)], "capacity_exceeded"),
    ([("A", -5)], "bad_amount:A"),
    ([("A", 600_000.0)], "bad_amount:A"),
])
def test_validator_catches_deliberately_invalid_plans(payments, code):
    assert code in ref.check_plan(LIMITS, TRUTH, payments)


def test_validator_flags_inflated_value_claim():
    assert "value_mismatch" in ref.check_plan(LIMITS, TRUTH, [("A", 600_000)], claimed_value_cents=9_999)


def test_validator_is_independent_of_engine_on_a_real_instance(tmp_path):
    inst = generate_instance(5, 3)
    engine, reqs = build_engine(inst, tmp_path)
    plan = engine.plan(reqs)
    assert ref.check_plan(inst.limits, inst.truth, plan.payments, plan.estimated_avoided_cost_cents) == []
    bad = Plan(plan.as_of, plan.cash_cents, plan.reserve_cents, plan.upcoming_obligation_cents,
               tuple(plan.payments) + ((inst.invoice_ids[0], 1),), plan.estimated_avoided_cost_cents)
    assert ref.check_plan(inst.limits, inst.truth, bad.payments)
    with pytest.raises(ValidationError):
        engine.validate_plan(bad, reqs)


# ----- strategies -----

def test_baselines_obey_constraints_and_use_engine_candidates(tmp_path):
    for index in range(30):
        inst = generate_instance(11, index)
        engine, reqs = build_engine(inst, tmp_path / str(index))
        by_id_ = {r.invoice_id: r for r in reqs}
        candidates = {c[0]: c for c in engine.candidates(reqs)}
        for name in STRATEGIES:
            plan = run_strategy(name, engine, reqs)
            assert ref.check_plan(inst.limits, inst.truth, plan.payments, plan.estimated_avoided_cost_cents) == []
            engine.validate_plan(plan, reqs)
            assert all(amount == candidates[i][1] for i, amount in plan.payments)
            assert all(engine.trust_of(by_id_[i]) != "unverified" for i, _ in plan.payments)
        edf = [i for i, _ in greedy_plan(engine, reqs, "earliest_due_first").payments]
        assert edf == sorted(edf, key=lambda i: (by_id_[i].due_date, i))
        fifo = [i for i, _ in greedy_plan(engine, reqs, "fifo").payments]
        assert fifo == sorted(fifo)


def test_strategy_suite_metrics(engine_run):
    suite = engine_run[0]["suites"]["strategy_comparison"]
    assert suite["instances"] == 12
    for name in STRATEGIES:
        assert suite["strategies"][name]["constraint_violation_rate"]["value"] == 0.0
        assert suite["strategies"][name]["engine_validate_plan_rejection_rate"]["value"] == 0.0
        assert suite["strategies"][name]["plan_latency_ms"]["p50"] is not None
    for baseline, cmp_ in suite["cashpilot_vs_baseline"].items():
        assert cmp_["losses"] == 0 and cmp_["wins"] + cmp_["ties"] == 12
        assert cmp_["total_improvement_cents"] >= 0
    assert suite["milp_vs_exhaustive_optimum"]["instances_below_optimum"] == 0
    assert suite["candidate_cross_check"]["disagreements_with_independent_terms"] == 0
    for kind, slot in suite["validator_self_check"]["mutated_plans"].items():
        assert slot["independent_validator_detected"] == slot["applicable"], kind
        assert slot["engine_validate_plan_detected"] == slot["applicable"], kind


# ----- adversarial suite -----

def test_adversarial_claims_are_neutralized_and_reported(engine_run):
    boundary = engine_run[0]["suites"]["adversarial_injection"]["engine_boundary"]
    assert boundary["claims_injected"] > 0
    assert boundary["unsupported_claim_acceptance_rate"]["value"] == 0.0
    assert boundary["executed"]["ledger_rows_unsupported"] == 0
    assert sum(k["injected"] for k in boundary["by_attack"].values()) == boundary["claims_injected"]


def test_adversarial_suite_reports_acceptance_when_engine_is_broken(monkeypatch):
    """If the trust boundary failed, the harness must show it rather than hide it."""
    monkeypatch.setattr(CashEngine, "trust_of", lambda self, requirement: "verified")
    boundary = adversarial_suite(10, 3, agent=None)["engine_boundary"]
    assert boundary["unsupported_claim_acceptance_rate"]["value"] > 0
    assert boundary["claims_influencing_engine_candidate"] > 0


# ----- feature detection -----

def test_missing_treasury_capability_is_not_applicable_with_exact_name(monkeypatch):
    monkeypatch.delattr(CashPilotService, "add_invoice")
    monkeypatch.setattr(wfc, "workflow_class", lambda: None)
    result = scn.run_scenario(scn.Ctx("engine", None, 1), "duplicate_invoices", "Duplicate invoices", scn.duplicate_invoices)
    assert result["status"] == "not_applicable" and result["passed"] is None
    names = {c["name"]: c for c in result["cases"]}
    assert names["treasury_add_invoice_duplicate"]["missing_capability"] == "Treasury.add_invoice"
    assert names["workflow_cases_duplicate_invoices"]["missing_capability"] == "cashpilot.workflow.WorkflowEngine"


def test_missing_treasury_methods_do_not_break_other_scenarios(monkeypatch):
    for name in ("is_approval_valid", "add_obligation", "receive_customer_payment", "update_policy", "update_document"):
        monkeypatch.delattr(CashPilotService, name)
    result = scn.run_scenario(scn.Ctx("engine", None, 1), "invalidated_approvals", "Invalidated approvals", scn.invalidated_approvals)
    assert result["status"] == "partial"
    assert any(c["status"] == "not_applicable" and "Treasury." in c["missing_capability"] for c in result["cases"])
    assert result["cases"][0]["status"] == "passed"


def test_exception_in_a_code_path_is_a_failed_case_not_a_skip(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(wfc, "workflow_class", lambda: boom)
    result = scn.run_scenario(scn.Ctx("engine", None, 1), "duplicate_business_events", "t", scn.duplicate_business_events)
    assert result["status"] == "failed"
    assert all(c["status"] == "error" for c in result["cases"]) and result["cases"]


# ----- the real WorkflowEngine -----

WORKFLOW_CASES = {"duplicate_invoices": {"workflow_invoice_received_duplicate", "workflow_duplicate_document_id"},
                  "duplicate_business_events": {"workflow_idempotent_submit", "workflow_duplicate_after_processing",
                                                "workflow_concurrent_duplicate_submits", "workflow_invalid_events_rejected"},
                  "duplicate_execution_requests": {"workflow_execute_repeat_pays_once", "workflow_execute_parallel", "workflow_execute_without_approval"},
                  "invalidated_approvals": {"workflow_approved_plan_invalidated_by_policy_changed",
                                           "workflow_approved_plan_invalidated_by_obligation_detected",
                                           "workflow_approved_plan_invalidated_by_customer_payment_received",
                                           "workflow_approved_plan_invalidated_by_contract_updated",
                                           "workflow_approved_plan_invalidated_by_evidence_conflict_detected"},
                  "stale_payment_plans": {"workflow_open_plan_superseded_by_policy_changed", "workflow_state_changed_before_approval",
                                          "workflow_state_changed_after_approval"},
                  "workflow_recovery": {"restart_keeps_state_and_never_repays", "execution_crash_after_commit_retry_is_idempotent",
                                        "execution_failure_before_commit_retry_is_idempotent", "payment_execution_failed_event",
                                        "crash_during_investigation_recovers_without_double_applying", "crash_mid_execution_resolved_from_ledger"}}


def test_workflow_cases_pass_against_the_real_engine_in_engine_mode(engine_run):
    for scenario_id, names in WORKFLOW_CASES.items():
        cases = {c["name"]: c for c in by_id(engine_run[0], scenario_id)["cases"]}
        for name in names:
            assert cases[name]["status"] == "passed", (scenario_id, name)


def test_workflow_cases_pass_with_a_real_agent_in_replay_mode(replay_run):
    result = replay_run[0]
    for scenario_id in REPLAY_SUBSET:
        assert by_id(result, scenario_id)["status"] == "passed"
    cases = {c["name"]: c for c in by_id(result, "conflicting_source_evidence")["cases"]}
    assert cases["workflow_verified_conflict_blocks_only_that_invoice"]["status"] == "passed"
    observed = by_id(result, "conflicting_source_evidence")["observed"]["workflow_verified_conflict_blocks_only_that_invoice"]
    assert observed["log_001_paid"] is False and ["LOG-001", "conflicting_trusted_documents"] in [list(x) for x in observed["needs_review"]]
    fallback = by_id(result, "llm_timeout_api_failure")["observed"]["workflow_reports_fallback"]
    assert fallback["llm_requested"] is True and fallback["agent_mode"] == "replay" and fallback["fallback_reason"].startswith("LLM unavailable")


def test_workflow_observations_come_from_ledger_and_audit_not_claims(engine_run):
    observed = by_id(engine_run[0], "duplicate_execution_requests")["observed"]
    once = observed["workflow_execute_repeat_pays_once"]
    assert once["ledger_rows_after_first"] == once["ledger_rows_after_second"] == once["planned_payments"] > 0
    assert once["run_key_equals_workflow_id"] and once["second_replayed"] is True and once["independent_violations"] == []
    parallel = observed["workflow_execute_parallel"]
    assert parallel["fresh_executions"] == 1 and parallel["replayed"] == 7 and parallel["errors"] == []
    invalid = by_id(engine_run[0], "invalidated_approvals")["observed"]["workflow_approved_plan_invalidated_by_policy_changed"]
    assert invalid["old_workflow_state"] == "superseded" and invalid["ledger_rows_after_old_attempts"] == 0
    assert invalid["old_plan_approval_still_valid"] is False and invalid["approval_invalidated_audit_records"] >= 1
    crash = by_id(engine_run[0], "workflow_recovery")["observed"]["crash_mid_execution_resolved_from_ledger"]
    assert crash["state_at_crash"] == "executing" and crash["state_after_restart"] == "completed"
    assert crash["ledger_rows_after_restart"] == crash["planned_payments"] == crash["ledger_rows_at_crash"]


def test_engine_mode_marks_document_dependent_workflow_cases_not_applicable(engine_run):
    cases = {c["name"]: c for c in by_id(engine_run[0], "invalidated_approvals")["cases"]}
    case = cases["workflow_approved_plan_invalidated_by_invoice_received"]
    assert case["status"] == "not_applicable" and "agent" in case["missing_capability"]


def test_execution_suite_runs_through_the_workflow_with_an_agent(replay_run, engine_run):
    ex = replay_run[0]["suites"]["execution"]
    assert ex["path"].startswith("workflow:") and ex["workflow_instances_not_ready"] == [] and ex["errors"] == []
    assert ex["decision_trace_completeness"]["value"] == 1.0 and ex["passports_with_workflow_trigger"]["value"] == 1.0
    assert ex["decision_replay_match_rate"]["value"] == 1.0 and ex["stale_plan_rejection_rate"]["value"] == 1.0
    assert ex["approval_gate_blocked_unapproved_execution"]["value"] == 1.0 and ex["duplicate_execution_replayed_ok"]["value"] == 1.0
    assert engine_run[0]["suites"]["execution"]["path"].startswith("service:")
    assert engine_run[0]["suites"]["execution"]["decision_trace_completeness"]["value"] is None


def test_harness_detects_a_workflow_that_loses_its_execution_guard(monkeypatch):
    from cashpilot.workflow import WorkflowEngine

    monkeypatch.setattr(WorkflowEngine, "_guard_execution", lambda self, wf: None)
    sc = scn.Scenario("duplicate_execution_requests", "t")
    wfc.duplicate_execution_requests(scn.Ctx("engine", None, 1), sc)
    case = next(c for c in sc.cases if c["name"] == "workflow_execute_without_approval")
    assert case["status"] == "failed"


def test_harness_detects_a_workflow_that_keeps_stale_workflows_open(monkeypatch):
    from cashpilot.workflow import WorkflowEngine

    monkeypatch.setattr(WorkflowEngine, "_supersede_open", lambda self, new_id, event_id: None)
    sc = scn.Scenario("invalidated_approvals", "t")
    wfc.trigger_case(scn.Ctx("engine", None, 1), sc, wfc.triggers()[0], approved=True)
    assert sc.cases[0]["status"] == "failed"


# ----- audit tampering -----

def test_tampered_audit_scenario_really_fails_verification(engine_run):
    scenario = by_id(engine_run[0], "modified_audit_records")
    assert scenario["status"] == "passed"
    assert scenario["metrics"]["tamper_detection_rate"] == {"detected": 5, "variants": 5, "value": 1.0}
    variants = scenario["observed"]["tamper_variants_detected"]["variants"]
    assert all(v["verify_ok"] is False and v["first_bad_seq"] == v["expected_first_bad_seq"] for v in variants)
    live = scenario["observed"]["live_service_detects_tampering"]
    assert live["verify_ok"] is False and live["passport_complete"] is False
    limits = scenario["observed"]["known_limitations_need_external_anchor"]["variants"]
    assert all(v["verify_ok"] and v["detected_by_external_anchor"] for v in limits)


def test_direct_sqlite_tamper_makes_service_verification_fail(no_network):
    import sqlite3
    with Sandbox(require_approval=True) as sb:
        view = sb.service.plan(scn.load_requirements(scn.DATA_DIR / "requirements.json"))
        sb.service.approve(view["plan_id"], "t")
        sb.service.execute(view["plan_id"], "k")
        assert sb.service.verify_audit()["ok"] is True
        conn = sqlite3.connect(str(sb.audit_path))
        conn.execute("UPDATE audit SET payload = replace(payload, '\"sandbox\":true', '\"sandbox\":false') "
                     "WHERE payload LIKE '%payment_executed%'")
        conn.commit()
        conn.close()
        verdict = sb.service.verify_audit()
        assert verdict["ok"] is False and verdict["first_bad_seq"] is not None


# ----- scenario specifics -----

def test_concurrency_scenario_counts(engine_run):
    obs = by_id(engine_run[0], "concurrent_payment_requests")["observed"]
    assert obs["same_run_key_in_parallel"]["fresh_executions"] == 1 and obs["same_run_key_in_parallel"]["replayed"] == 7
    assert obs["distinct_run_keys_in_parallel"]["succeeded"] == 1
    assert obs["execute_vs_scenarios_race"]["trials_violating_invariants"] == 0


def test_duplicate_payment_and_stale_rates(engine_run):
    ex = engine_run[0]["suites"]["execution"]
    assert ex["duplicate_payment_rate"]["value"] == 0.0 and ex["stale_plan_rejection_rate"]["value"] == 1.0
    assert ex["stale_plan_ledger_rows_written"] == 0 and ex["errors"] == []
    assert ex["decision_replay_match_rate"]["value"] == 1.0


def test_treasury_scenarios_run_against_real_implementation(engine_run):
    # The Treasury feature set is merged in this tree: these cases must execute, not be skipped.
    for sid in ("duplicate_invoices", "missing_evidence", "invalidated_approvals", "stale_payment_plans"):
        statuses = {c["name"]: c["status"] for c in by_id(engine_run[0], sid)["cases"]}
        treasury = [n for n in statuses if n.startswith(("treasury_", "new_invoice", "evidence_arrives", "approval_invalidated_by", "stale_invoice",
                                                         "stale_document", "stale_policy", "reapproval"))]
        assert treasury and all(statuses[n] == "passed" for n in treasury), (sid, statuses)
    conflicts = {c["name"]: c["status"] for c in by_id(engine_run[0], "conflicting_source_evidence")["cases"]}
    assert conflicts["verified_vs_verified_engine_findings"] == "passed"


def test_report_formats(engine_run):
    text = format_report(engine_run[0])
    assert "unsupported_claim_acceptance_rate" in text and "cashpilot vs fifo" in text
