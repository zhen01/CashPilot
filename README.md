# CashPilot

CashPilot is a synthetic, sandbox-only corporate payment planning demo. An AI agent investigates vendor documents with read-only tools and proposes cited requirements. A deterministic engine decides what to pay, validates the plan, and executes sandbox payments. The LLM can never set an amount or move money.

- [PROJECT_SPEC.md](PROJECT_SPEC.md), [ARCHITECTURE.md](ARCHITECTURE.md): what and why.
- [AGENTS.md](AGENTS.md): module ownership, shared interfaces, source-trust policy, acceptance criteria.
- [TASKS.md](TASKS.md): status and the demo script.

## Setup and test

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,app]'
PYTHONPATH=src .venv/bin/pytest -q
```

(`uv sync --extra dev --extra app` works too if you have `uv`.)

## Run the app

```sh
PYTHONPATH=src .venv/bin/streamlit run app/streamlit_app.py \
  --server.port 8501 --server.address 0.0.0.0 --server.headless true \
  --server.enableCORS false --server.enableXsrfProtection false
```

In a Coder workspace the preview URL is `echo "$VSCODE_PROXY_URI" | sed 's/{{port}}/8501/'`. It is private to the owner until the port is shared (workspace page, **Open ports**).

### Agent modes and bring-your-own-key (BYOK)

No server-side key is needed. Open **AI configuration** in the sidebar, pick OpenAI, paste your own API key (password field), choose a model, optionally press **Test Connection**, tick the data-disclosure box, then run the agent.

| Mode | When | Banner |
|------|------|--------|
| LIVE LLM | you entered a key and accepted the disclosure | Live LLM mode |
| OFFLINE REPLAY | no key, or the live call failed (the reason is shown) | Offline replay mode |

- Replay is deterministic and needs no key or network; it calls the same read-only tools and parses the documents itself.
- In live mode the synthetic vendor documents, invoice metadata and cash position the agent reads are sent to OpenAI. Use synthetic data only.
- The key exists only in your browser session's server-side memory (`st.session_state`). It is never written to SQLite, files, logs, URLs or Git, and it is not shared across sessions. **Clear credentials** removes it. The server's `OPENAI_API_KEY` is intentionally ignored by the app.
- Invalid keys, rate limits/quota, and API outages show a friendly message and fall back to replay. The LLM still only proposes requirements; the engine decides every amount.
- `CASHPILOT_FORCE_STUBS=1` runs the UI on canned stubs (used by some tests). Run Streamlit from the repo root so `.streamlit/config.toml` (theme) is applied.

## How trust works

Verbatim evidence only proves that a sentence exists in a file. Each document has a trust level from `data/sources.json`; unlisted documents are **unverified**. A claim from an unverified document is neutralized by the engine (no score, no discount) unless a different verified document corroborates the same terms. The agent flags such claims, and instructions inside documents are never followed.

## Demo sequence

**Treasury workspace (recommended hackathon demo):** Click **Investigate & optimize** on Overview to get a baseline recommendation. Open **Scenario & reset** in the sidebar, choose **Payroll run due**, and click **Publish event & replan**. A synthetic event triggers a new audited investigation and optimizer run; the side-by-side decision impact shows which payments changed and why. The superseded plan cannot execute, even if cash later returns to the same state. Open Payments to review and explicitly approve the replacement, then execute in the sandbox. In Trust Center, inspect Decision Passports and verify/export the audit chain. This is a session-local simulated event workflow, not a live bank feed or background monitoring service.

The older single-page UI remains available via `app/legacy_app.py` for manual step-by-step investigation and the following demo sequence:

1. Dashboard: $25,000 cash, $10,000 reserve, five invoices. Note the agent-mode banner.
2. Apply scenario **payroll_run** (a $4,000 obligation) **before** executing.
3. Run the agent and read the trace, evidence, and trust badges. The unverified vendor notice is flagged and ignored.
4. Plan: pays CLOUD-001 and LOG-001 ($10,500); the rest is deferred with reasons.
5. Approve and Execute: cash becomes $14,500.
6. Apply **customer_receipt** **after** executing, replan: pays SOFT-001 ($2,850 with the 5% discount) and EQUIP-001 ($4,000); cash $13,650.

Do not apply `payroll_run` after execution: it would breach the reserve and the engine rejects it by design.

## Library example

```python
from cashpilot.service import CashPilotService
from cashpilot.agent import build_agent

service = CashPilotService()          # in-memory SQLite, seeded from data/seed.json
result = build_agent().run(service)   # trace + cited requirements
plan = service.plan(list(result.requirements))
service.execute(plan["plan_id"], run_key="demo-001")
```

## Audit trail and decision passport

Every sandbox payment is traceable from the business event to the reconciled ledger. The service records events itself (tool calls, documents with SHA-256 hashes, claim decisions, optimizer inputs, policy checks, approval, execution, reconciliation) in a separate append-only SQLite audit store, linked by one `run_id` per investigation.

- In the **Ledger**, expand a row to see its **Decision passport**. Recorded events and generated explanations are shown separately.
- **Approve** records a demo-session identity (`demo-session:<id>`). This is a label, not authentication. Execution is blocked and recorded as rejected without approval, or if cited evidence changed or disappeared.
- **Verify audit trail** checks a SHA-256 hash chain. The audit trail is **tamper-evident, not tamper-proof**: it detects edits, deletions and reordering, but not a fully rewritten chain or a truncated tail. Keep a `head_hash` elsewhere as an anchor.
- API keys are redacted before anything is stored or exported; model reasoning text is never stored.
- Lifetime: the audit store is in memory (per session) by default. With a file-backed `CashPilotService(db_path=...)` it lives in `<db_path>.audit.sqlite` and survives restarts and Reset. The financial database is re-seeded on restart or Reset, so earlier payments stay in the audit/export but not in the live ledger.

## Limits (MVP)

Synthetic data only, whole invoices only, SQLite, single process, no real payment integration, risk figures are illustrative.

## Decision Intelligence Lab (P1)

Open **Decision Lab** in the default workspace. Use **Investigate for research** if no investigation exists yet. The lab is read-only: it revalidates terms through the engine and uses an immutable fingerprinted snapshot; simulated alternatives have no plan ID, approval or execution path.

| Feature | What it does |
|---|---|
| Strategy benchmark | Same-snapshot due-date first, hold-all-cash, and actual CashPilot optimizer; compares expected avoidable cost, discounts, cash headroom and policy compliance. Ties are reported honestly. |
| Counterfactual | Force one verified invoice under the same constraints and reoptimize the rest; show displaced invoices, opportunity cost or infeasibility. |
| 30-day optimization | Time-indexed binary MILP, at most one settlement per invoice, daily protected-cash constraints, deadline-sensitive value and discounts. Optimize value first, number of settlements second, and later equivalent payment dates third. |
| Stress testing | Base receipt on day 7, delayed receipt on day 21, or no receipt plus an unexpected day-10 expense. Compare reserve shortfall of the fixed base schedule with an independently optimized adaptive schedule. |
| Agent evaluation | Current investigation versus reviewed terms and citations; four isolated replay regression cases (including post-settlement replanning); actual tool calls, latency, provider-reported tokens where available, optional cost estimate using user-entered rates. |

Demo from the default synthetic state: today's due-date baseline ties CashPilot at $15,350 in estimated avoided cost. Force MKT-001 and the optimizer displaces LOG-001 at $2,900 opportunity cost. With the default forecast inputs ($6,000 receipt, $4,000 unexpected expense), the fixed base schedule would breach the protected floor by $3,350 under a delayed receipt and $7,350 under severe stress; adaptive schedules remain feasible in both. Larger mandatory outflows can make any schedule infeasible, which is flagged rather than recommending unsafe payments.

Assumptions: all forecasts are hypothetical new cash flows, not posted transactions; current protected obligations remain reserved throughout; late fees and operational losses are estimated economic impact rather than separate cash debits. The 30-day planning model is distinct from the engine's current-day near-term scoring window. It has no bank feed, calibrated loss probability or production-grade settlement logic. Replanning assumes scenario knowledge and is not a guarantee under unknown future shocks. Agent replay tests are not live LLM accuracy evidence. Provider request/token counters are observed SDK responses, not a billing record; hidden retries, cache discounts and provider charges are excluded from estimates.
