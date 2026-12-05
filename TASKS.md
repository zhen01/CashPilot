# Milestones

## 1. Deterministic core and synthetic dataset — done (Lead)

- [x] Inspect repository and installed dependencies.
- [x] Write project spec and architecture.
- [x] Create synthetic invoices, policy, vendor documents, and cited requirements fixture.
- [x] Implement SQLite state, SciPy optimization, independent validation, sandbox execution, and replanning.
- [x] Run automated tests and commit working milestone.

## 2. Parallel MVP build

Contracts, ownership, and acceptance criteria: [AGENTS.md](AGENTS.md). Each stream edits only its own section below. Merge order: Engine, Agent, Frontend, Lead integration.

### Lead
- [x] Baseline verified: clean tree, `main` == `origin/main`, 5 engine tests passing.
- [x] Shared contracts in `src/cashpilot/contracts.py` plus `tests/test_contracts.py`.
- [x] Worktrees created: `~/CashPilot-worktrees/{financial-engine,agent,frontend}`.
- [ ] Merge `ws/financial-engine`, `ws/agent`, `ws/frontend` in order; resolve change requests.
- [ ] End-to-end scripted run from a fresh DB; update `README.md` with run steps and preview URL.
- [ ] Rehearse the demo script (below).

### Stream 1 — Financial Engine (`ws/financial-engine`)
Owns `engine.py`, `service.py`, `data/seed.json`, `data/requirements.json`. Depends on nothing.
- [ ] `service.py`: `CashPilotService` implementing `Service` and `ReadOnlyTools` as a thin facade over `CashEngine` (no logic rewrite).
- [ ] Seven read-only tools with the JSON shapes in AGENTS.md; `read_document` rejects path traversal.
- [ ] `PlanView` with per-payment `discount_cents`, `avoided_cost_cents`, cited evidence; `deferred` entries with a reason (over capacity, over single-payment limit, no avoidable cost).
- [ ] `plan_id` content hash; `execute(plan_id, run_key)` using the existing atomic, idempotent executor.
- [ ] Scenarios: `baseline` and at least one obligation scenario that visibly changes the plan (tune the amount against the seed data); `reset()`.
- [ ] Tests per the Engine acceptance criteria; existing 5 tests stay green.
- [ ] Stretch: record scenario changes in an audit table.

### Stream 2 — AI Agent Intelligence (`ws/agent`)
Owns `src/cashpilot/agent/`, `data/documents/`. Depends on the frozen `ReadOnlyTools` and `Requirement` only.
- [ ] `agent/tools.py`: OpenAI function schemas for the seven tools plus a dispatcher bound to a `ReadOnlyTools`.
- [ ] `agent/llm_agent.py`: tool-calling loop (injectable client, model via `CASHPILOT_MODEL`, step cap, structured final output of `Requirement`s with verbatim evidence), emitting `TraceEvent`s.
- [ ] `agent/replay_agent.py`: deterministic offline agent that really calls the tools and parses the documents; used when no API key is set.
- [ ] `agent/__init__.py`: `build_agent()` picks the mode.
- [ ] Prompt-injection and malformed-evidence tests (adversarial documents live in `tests/fixtures/documents/`, not in the demo data); unit tests with a fake LLM client.
- [ ] Output passes `engine.plan()` on baseline data and produces the same plan as the fixture.
- [ ] Stretch: optional extra demo document with a trap (an injected instruction), shown in the UI as ignored.

### Stream 3 — Frontend & User Experience (`ws/frontend`)
Owns `app/`. Depends on `Service` and `Agent`; starts on stubs.
- [x] `app/stubs.py`, `app/fixtures/trace.json`, `app/wiring.py` (single swap point for real vs stub).
- [x] `app/streamlit_app.py`: dashboard, mode badge, live trace (via `on_event`), evidence table, plan with deferred reasons, Approve and Execute, ledger, scenario selector and Reset.
- [x] Session-state flow that blocks Execute until a plan exists and has been approved; shows errors as messages.
- [x] `AppTest` coverage of the full demo path.
- [x] Verified through the Coder preview URL (port 8501): `PYTHONPATH=src ~/CashPilot/.venv/bin/streamlit run app/streamlit_app.py --server.port 8501 --server.address 0.0.0.0 --server.headless true --server.enableCORS false --server.enableXsrfProtection false`; URL is `$VSCODE_PROXY_URI` with `{{port}}`=8501. Lead: share/make the port public in the Coder UI for judges.
- [ ] Stretch: before/after cash chart; "why not paid" explanations.
- Notes: `app/wiring.py` is the only swap point (`CASHPILOT_FORCE_STUBS=1` forces stubs; tests do). It calls `CashPilotService()` with no arguments and `build_agent()`. The stub agent reports `mode="stub"`; UI badge supports `llm`/`replay`/`stub`. The UI passes the agent a read-only view and filters requirements to still-outstanding invoices before `plan()` (engine needs exactly one per outstanding invoice).

## 3. Demo script (target 3 minutes)
1. Dashboard: $25,000 cash, $10,000 reserve, five invoices.
2. Run agent: live trace reads the five vendor documents; requirements with cited evidence appear.
3. Plan: pays CLOUD-001, LOG-001, SOFT-001 (with 5% discount). Deferred items explain why.
4. Approve and Execute: ledger updates, cash $11,650.
5. Apply the obligation scenario, replan, show the changed plan stays above reserve.
6. Show the injected-instruction document being ignored.

## Change requests
_Add a line: `[from stream] → [owner]: what and why`. Owners tick it off when done._

- [frontend] → Engine: `CashPilotService` must be usable from Streamlit's per-run script threads (sqlite3 connections are thread-bound; the stub opens a connection per call) and constructible with no arguments (default DB path). Scenario names are read from `list_scenarios()`; the demo works best if one scenario is applicable after the baseline execution (cash $11,650 only allows obligations up to $1,650 without the engine rejecting it).
- [frontend] → Agent: `AgentResult.mode` is `llm|replay`; the stub uses `stub` (UI shows whichever it gets). `build_agent()` should accept being called once per session and tolerate the UI passing a read-only proxy of the service (7 methods only).

## Open items for the user
- LLM provider and key: the code assumes `OPENAI_API_KEY` (`openai` is already in the `app` extra). Without it, only replay mode runs.
- GitHub push access from the workspace is not configured (see the workspace skill); branches are local until then.
