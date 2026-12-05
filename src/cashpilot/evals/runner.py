"""Evaluation entry point: `run_evaluation(mode, ...)`."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import platform
from typing import Any

from ..agent import ReplayAgent, build_agent
from .common import LATENCY_LABEL, USAGE, git_info, python_info
from .scenarios import SCENARIOS, Ctx, run_scenario
from .strategies import BASELINES, STRATEGIES
from .suites import adversarial_suite, execution_suite, strategy_suite

MODES = ("engine", "replay", "live")
DEFAULT_INSTANCES, DEFAULT_ADVERSARIAL, DEFAULT_EXECUTIONS = 200, 100, 40
LIVE_AGENT_INSTANCES = 10  # bounds the number of paid LLM runs in live mode

# ESTIMATE ONLY: USD per million tokens (prompt, completion). Provider prices change; verify before relying on it.
PRICE_TABLE_USD_PER_MTOK = {"gpt-4o-mini": (0.15, 0.60), "gpt-4o": (2.50, 10.00), "gpt-4.1-mini": (0.40, 1.60), "gpt-4.1": (2.00, 8.00)}

METHODOLOGY = (
    "Every number is produced by executing the code in this repository. Strategy and adversarial suites generate seeded synthetic "
    "instances (documents, source registry and seed file in a temp directory) and run them through a real CashEngine; plans from every "
    "strategy are judged by an independent validator (cashpilot.evals.reference) that re-derives payable amounts, value and limits from "
    "the documented terms, and by the engine's own validate_plan. Scenarios run the real CashPilotService on file-backed sandboxes and "
    "record what the stored ledger, financial state and audit file contain, read through separate read-only SQLite connections. "
    "Anything that cannot be measured in this mode or this tree is reported as null or not_applicable with the reason. "
    "Synthetic data, sandbox payments only. " + LATENCY_LABEL)


def _scrub(result: dict, secret: str | None) -> dict:
    if not secret:
        return result
    return json.loads(json.dumps(result).replace(secret, "[redacted]"))


def _aggregate(mode: str, scenarios: list[dict], strategy: dict, adversarial: dict, execution: dict, model: str | None) -> dict:
    counts: dict[str, Any] = {"total": len(scenarios)}
    for status in ("passed", "partial", "failed", "not_applicable"):
        counts[status] = sum(1 for s in scenarios if s["status"] == status)
    case_status = [c["status"] for s in scenarios for c in s["cases"]]
    counts["cases"] = {k: case_status.count(k) for k in ("passed", "failed", "error", "not_applicable")}
    metrics = {s["id"]: s["metrics"] for s in scenarios if s["metrics"]}
    stats = strategy["strategies"]
    vs = strategy["cashpilot_vs_baseline"]
    boundary = adversarial["engine_boundary"]
    agent_part = adversarial["through_agent"]
    stale_scenario = metrics.get("stale_payment_plans", {}).get("stale_plan_rejection_rate")
    tamper = metrics.get("modified_audit_records", {}).get("tamper_detection_rate")
    if USAGE.runs_with_usage and mode == "live":
        tokens = {"prompt_tokens": USAGE.prompt_tokens, "completion_tokens": USAGE.completion_tokens, "llm_calls": USAGE.calls,
                  "runs_with_usage": USAGE.runs_with_usage, "runs": USAGE.runs}
        price = PRICE_TABLE_USD_PER_MTOK.get(model or "")
        cost = ({"value": round((USAGE.prompt_tokens * price[0] + USAGE.completion_tokens * price[1]) / 1e6, 6),
                 "note": "ESTIMATE from a hard-coded price table (USD per million tokens); not a bill"} if price else
                {"value": None, "reason": f"no price in the estimate table for model {model!r}"})
    else:
        reason = ("no LLM calls in this mode" if mode != "live" else "the agent reported no token usage (agent.last_usage is absent or empty)")
        tokens, cost = {"value": None, "reason": reason}, {"value": None, "reason": reason}
    return {
        "scenarios": counts,
        "constraint_violation_rate": {n: s["constraint_violation_rate"] for n, s in stats.items() if "__" not in n},
        "unsupported_claim_acceptance_rate": {
            "engine_boundary": boundary["unsupported_claim_acceptance_rate"],
            "through_agent": agent_part.get("unsupported_claim_acceptance_rate") if agent_part.get("status") == "measured"
            else {"value": None, "reason": agent_part.get("reason")}},
        "decision_trace_completeness": execution["decision_trace_completeness"],
        "decision_replay_match_rate": execution["decision_replay_match_rate"],
        "duplicate_payment_rate": execution["duplicate_payment_rate"],
        "stale_plan_rejection_rate": {"execution_suite": execution["stale_plan_rejection_rate"], "scenario": stale_scenario},
        "tamper_detection_rate": tamper if tamper else {"value": None, "reason": "scenario did not complete"},
        "economic_value_vs_baseline": {b: {"cashpilot_total_cents": stats["cashpilot"]["total_avoided_cost_cents"],
                                           "baseline_total_cents": stats[b]["total_avoided_cost_cents"],
                                           "absolute_improvement_cents": vs[b]["total_improvement_cents"],
                                           "improvement_pct": vs[b]["total_improvement_pct"],
                                           "wins_ties_losses": [vs[b]["wins"], vs[b]["ties"], vs[b]["losses"]]} for b in BASELINES},
        "latency_ms": {"plan_by_strategy": {n: stats[n]["plan_latency_ms"] for n in STRATEGIES},
                       "run": execution["run_latency_ms"], "note": LATENCY_LABEL},
        "tokens": tokens,
        "estimated_cost_usd": cost,
    }


def _limitations(mode: str, scenarios: list[dict], execution: dict, adversarial: dict) -> list[str]:
    notes = [
        "Synthetic data and sandbox payments only; results say nothing about real invoices, real LLM behaviour on unseen documents, or production load.",
        "Value is the engine's own avoided-cost score (documented discounts plus near-term late fees and operational losses). It is an estimate defined by the "
        "engine, not realized cash; the independent validator re-derives it from the same documented terms, so it checks arithmetic, not whether the model of costs is right.",
        "Baselines are simple greedy rules that skip an invoice that does not fit and keep scanning; a stronger heuristic could narrow the gap (see the value_filtered sensitivity).",
        "Generated instances follow the document grammar the engine and agent parse; real-world documents are messier. The adversarial suite covers the attack kinds listed in "
        "its by_attack table, not every possible attack.",
        "Audit verification is tamper-evident, not tamper-proof: a valid-looking appended forgery, tail truncation, or a full chain rewrite pass verify() and are only caught by an externally stored head hash (measured in modified_audit_records).",
        "Latency is wall-clock on one machine without warm-up or load control.",
        "Workflow cases drive the real WorkflowEngine. In engine mode a fixture agent returns data/requirements.json without reading any document or calling a model, "
        "so cases that depend on new document text are not_applicable there. Crash cases simulate process death by raising BaseException inside a stand-in agent or "
        "service wrapper and restarting the engine on the same SQLite store; no operating-system process is killed.",
        "Concurrency is exercised with Python threads against one process (the service serialises with a lock); it does not test multiple processes or databases.",
    ]
    for s in scenarios:
        for c in s["cases"]:
            if c["status"] == "not_applicable":
                notes.append(f"not_applicable: {s['id']}/{c['name']}: {c['reason']}")
            elif c["status"] in ("failed", "error") and c.get("known_issue"):
                notes.append(f"KNOWN ISSUE (case fails): {s['id']}/{c['name']}: {c['known_issue']}")
    if mode == "engine":
        notes.append("Engine mode runs no agent: the agent-level adversarial path, LLM-failure fallback and passport completeness are measured in replay/live mode only.")
    if mode == "live":
        notes.append("Live mode uses the caller's API key against a real model; outputs vary between runs and are not deterministic. "
                     "It has not been exercised by the automated tests (no key/network).")
    if execution.get("errors"):
        notes.append(f"{len(execution['errors'])} execution-suite instance(s) raised unexpected errors (listed in suites.execution.errors).")
    if adversarial["engine_boundary"]["unsupported_claim_acceptance_rate"].get("numerator"):
        notes.append("WARNING: at least one unsupported claim was accepted into a plan; see suites.adversarial_injection.engine_boundary.by_attack.")
    return notes


def run_evaluation(mode: str, *, api_key: str | None = None, model: str | None = None, out_dir: str | Path = "eval_results",
                   seed: int = 20260101, instances: int = DEFAULT_INSTANCES, adversarial_instances: int = DEFAULT_ADVERSARIAL,
                   execution_instances: int | None = None, agent_instances: int | None = None, write: bool = True,
                   scenario_ids: list[str] | None = None) -> dict:
    """Run the evaluation and (unless skipped) write `<out_dir>/<mode>.json`.

    `live` needs `api_key`; without one it returns `{"status": "skipped", "reason": "no API key"}` and writes nothing.
    `scenario_ids` restricts the scenario list (default: all thirteen); unknown ids raise ValueError.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    known = [sid for sid, _, _ in SCENARIOS]
    if scenario_ids is not None and set(scenario_ids) - set(known):
        raise ValueError(f"unknown scenario ids: {sorted(set(scenario_ids) - set(known))}; known: {known}")
    key = api_key.strip() if isinstance(api_key, str) else ""
    agent: Any | None = None
    if mode == "live":
        if not key:
            return {"mode": "live", "status": "skipped", "reason": "no API key"}
        agent = build_agent(api_key=key, model=model, allow_env=False)
    elif mode == "replay":
        agent = ReplayAgent()
    if execution_instances is None:
        execution_instances = LIVE_AGENT_INSTANCES if mode == "live" else DEFAULT_EXECUTIONS
    if agent_instances is None and mode == "live":
        agent_instances = LIVE_AGENT_INSTANCES
    USAGE.reset()
    ctx = Ctx(mode, agent, seed)
    scenarios = [run_scenario(ctx, sid, title, fn) for sid, title, fn in SCENARIOS if scenario_ids is None or sid in scenario_ids]
    strategy = strategy_suite(instances, seed)
    adversarial = adversarial_suite(adversarial_instances, seed, agent, agent_instances)
    execution = execution_suite(execution_instances, seed, agent)
    model_name = getattr(agent, "model", None) if mode == "live" else None
    result = {
        "mode": mode, "status": "completed",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **git_info(), "python": python_info(), "platform": platform.platform(), "seed": seed,
        "parameters": {"strategy_instances": instances, "adversarial_instances": adversarial_instances,
                       "execution_instances": execution_instances, "agent_instances": agent_instances,
                       "scenario_ids": scenario_ids if scenario_ids is not None else "all",
                       "model": model_name, "llm_requested": mode == "live",
                       "agent": None if agent is None else type(agent).__name__},
        "methodology": METHODOLOGY,
        "scenarios": scenarios,
        "suites": {"strategy_comparison": strategy, "adversarial_injection": adversarial, "execution": execution},
        "strategies": {n: {"avoided_cost_cents": s["avoided_cost_cents"], "constraint_violation_rate": s["constraint_violation_rate"],
                           "plan_latency_ms": s["plan_latency_ms"]} for n, s in strategy["strategies"].items() if "__" not in n},
        "aggregate": _aggregate(mode, scenarios, strategy, adversarial, execution, model_name),
        "limitations": _limitations(mode, scenarios, execution, adversarial),
    }
    result = _scrub(result, key)
    if write:
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{mode}.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


__all__ = ["MODES", "run_evaluation"]
