# CashPilot

CashPilot is a synthetic, sandbox-only corporate payment planning demo. This first milestone contains the deterministic financial engine; the LLM investigator and Streamlit dashboard are planned in [TASKS.md](TASKS.md).

## Setup and test

```sh
uv sync --extra dev --python python3.13
.venv/bin/pytest -q
```

## Core example

```python
from cashpilot import CashEngine, load_requirements

engine = CashEngine("cashpilot.db")
engine.seed()  # once per database
requirements = load_requirements()  # reviewed extraction fixture
plan = engine.plan(requirements)
engine.validate_plan(plan, requirements)
payments = engine.execute_plan(plan, requirements, run_key="demo-001")
print(plan, payments, engine.state(), engine.ledger())
engine.close()
```

The requirements fixture cites synthetic Markdown documents under `data/documents`. The engine checks that cited excerpts and financial terms match, computes payment amounts in integer cents, and uses SciPy to select whole invoices under reserve and upcoming-obligation limits. Payment execution updates only local SQLite state.
