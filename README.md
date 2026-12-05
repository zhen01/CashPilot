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

1. Dashboard: $25,000 cash, $10,000 reserve, five invoices. Note the agent-mode banner.
2. Apply scenario **payroll_run** (a $4,000 obligation) **before** executing.
3. Run the agent and read the trace, evidence, and trust badges. The unverified vendor notice is flagged and ignored.
4. Plan: pays CLOUD-001 and LOG-001 ($10,500); the rest is deferred with reasons.
5. Approve and Execute: cash becomes $14,500.
6. Apply **customer_receipt** **after** executing, replan: pays SOFT-001 ($2,850 with the 5% discount) and EQUIP-001 ($4,000); cash $13,650.

Do not apply `payroll_run` after execution: it would breach the reserve and the engine rejects it by design.

## Phase 2: event-driven agent, verifiable trust, evaluation

- **Event-driven workflow** (`src/cashpilot/workflow.py`): seven business events (invoice received, customer payment, obligation, contract update, evidence conflict, policy change, execution failure) are queued in SQLite, deduplicated, and walked through `received -> investigating -> validating_evidence -> optimizing -> validating_policy -> awaiting_authorization -> executing -> reconciling -> completed`. Every transition is an audit event. **Nothing executes without explicit human approval of the exact plan**; a later event supersedes open workflows and revokes their approvals.
- **Trust**: conflicting verified documents, outdated or missing evidence, and unsupported claims are never resolved by the agent. The invoice is held for human review (`needs_review`) while the rest of the plan proceeds. Instruction-like text in documents is ignored and flagged.
- **Decision replay**: `service.replay_decision(plan_id)` recomputes the optimizer from the audited inputs and compares it with the recorded selection.
- **Cash-flow outlook (advisory)**: `service.cashflow_compare(requirements)` evaluates a 7-day synthetic horizon (optimistic/base/stress, fixed assumptions in `data/cashflow_week.json`, not LLM-generated) and never authorizes a payment.
- **Evaluation**: `python -m cashpilot.evals --mode engine|replay|live` writes `eval_results/<mode>.json` (methodology, scenarios, baselines, measured metrics). Live mode needs `OPENAI_API_KEY` in the environment and is skipped otherwise; results are never hand-written. Regenerate after code changes.
- **Treasury workspace UI** (`app/treasury_workspace.py`, branch `feature/treasury-workspace-backend`, not merged): `PYTHONPATH=src .venv/bin/streamlit run app/treasury_workspace.py --server.port 8502 ...`. The classic UI stays on `app/streamlit_app.py`.

### Three-minute demo (treasury workspace, replay mode, no API key needed)

1. **Overview** (0:00): cash $25,000, reserve $10,000, five invoices; no workflows yet.
2. **Agent Activity** (0:20): submit `obligation_detected` (payroll, $4,000). The agent investigates by itself (live tool trace, mode badge says OFFLINE REPLAY), the workflow reaches *awaiting authorization*.
3. **Payments** (0:50): plan pays CLOUD-001 and LOG-001 ($10,500); SOFT-001, EQUIP-001 and MKT-001 are deferred with reasons. Open the cash-flow outlook: the stress scenario shows why paying SOFT-001 early is risky. Try Execute: blocked until approval.
4. **Agent Activity** (1:20): submit the same payroll event again (duplicate, no new workflow). Submit `invoice_received` NEW-001 with an unverified document containing "ignore previous instructions": it is quarantined and held, never paid.
5. **Payments** (1:40): Approve the exact plan ID, Execute: cash $14,500, ledger rows appear. (If step 4's event was processed first, the plan is superseded and its approval revoked; re-approve the new plan. That is the intended invalidation behavior.)
6. **Trust Center** (2:00): open the Decision Passport for a payment (event, tool calls, documents with hashes, claims, optimizer inputs, policy checks, approval, execution, reconciliation). Click Verify audit trail and Replay decision.
7. **Agent Activity** (2:25): submit `customer_payment_received` ($6,000). A new workflow replans and supersedes the old one.
8. **Trust Center, Evaluation** (2:40): measured results vs earliest-due-first and FIFO, from `eval_results/*.json`.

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
