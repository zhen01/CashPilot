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

### Agent modes

| Mode | When | Banner |
|------|------|--------|
| LIVE LLM | `OPENAI_API_KEY` is set (optional `CASHPILOT_MODEL`, default `gpt-4o-mini`) | LIVE LLM |
| OFFLINE REPLAY | no key, or the LLM call failed (a warning is shown) | OFFLINE REPLAY |

Replay mode is deterministic: it still calls the same read-only tools and parses the documents itself, but no language model is involved. Set `CASHPILOT_FORCE_STUBS=1` to run the UI on canned stubs (used by some tests).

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

## Library example

```python
from cashpilot.service import CashPilotService
from cashpilot.agent import build_agent

service = CashPilotService()          # in-memory SQLite, seeded from data/seed.json
result = build_agent().run(service)   # trace + cited requirements
plan = service.plan(list(result.requirements))
service.execute(plan["plan_id"], run_key="demo-001")
```

## Limits (MVP)

Synthetic data only, whole invoices only, SQLite, single process, no real payment integration, risk figures are illustrative.
