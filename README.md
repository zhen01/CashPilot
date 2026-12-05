# CashPilot

### Evidence-grounded treasury decisions under liquidity constraints

**Agentic Finance Hack · Payments & Treasury · Sandbox prototype**

> CashPilot is a treasury agent that investigates vendor obligations, optimizes what and when to pay, adapts to cash-flow shocks, and makes every sandbox payment traceable to evidence and human approval.

| **$2,900** | **$7,350 → $0** | **4 / 4** | **287** |
| :---: | :---: | :---: | :---: |
| Estimated opportunity cost of a payment override | Protected-cash shortfall eliminated by adaptive scheduling in severe stress | Offline evaluation cases passed | Automated tests passed (1 skipped) |

*Results are from the synthetic demonstration, not realized ROI or live LLM accuracy.*

[Problem](#01--problem--product) · [Architecture](#02--technical-architecture) · [Method](#03--optimization-method) · [Results](#04--experimental-results) · [Trust](#05--governance) · [Demo](#06--reproduce-the-demo)

---

## 01 / Problem & product

**A company may have enough cash to operate, yet not enough freely available cash to pay every invoice today.** Payment prioritization requires weighing supplier deadlines, service disruption, discounts, payroll and protected reserves. These inputs may change independently and be scattered across contracts and financial records.

| Finance team's question | CashPilot's answer |
|---|---|
| Which invoices should we pay today? | Evidence-backed payment selection under the cash constraint |
| Why defer a particular invoice? | Counterfactual comparison and opportunity cost |
| What if cash flows change? | Event-triggered investigation and replanning |
| Can I trust this recommendation? | Independent policy validation, approval, and a Decision Passport |

**Target user:** Treasury and Finance Operations managers responsible for payment prioritization and liquidity preservation. CashPilot is decision support, not a replacement for an ERP or bank.

**Research question:** Can an agent turn fragmented contractual evidence into actionable treasury decisions while deterministic controls protect cash and preserve accountability?

```mermaid
flowchart TD
    A["Financial event or request"] --> B["Agent investigates vendor obligations"]
    B --> C["Optimizer proposes payment plan"]
    C --> D{"Human approval?"}
    D -->|Approve| E["Sandbox payment and reconciliation"]
    D -->|Review or reject| F["No payment"]
    E --> G["Decision Passport"]
    A -.->|New state invalidates prior plan| C
```

| Workspace | Operator experience |
|---|---|
| **Overview** | Cash headroom, protected obligations and decisions needing attention |
| **Payments** | Review recommendation, deferred invoices, evidence and approval |
| **Agent Activity** | Inspect actual investigation tools and warnings |
| **Decision Lab** | Benchmark strategies, counterfactuals, 30-day schedule, stress testing and evaluation |
| **Trust Center** | Decision Passports, rejected attempts, audit integrity and export |

---

## 02 / Technical architecture

**AI extracts meaning. Mathematics optimizes. Policy enforces constraints. Humans authorize.**

```mermaid
flowchart TD
    subgraph Inputs["Financial state and evidence"]
        A["Cash, invoices, obligations"]
        B["Contracts and source registry"]
    end
    A --> C["Read-only tools"]
    B --> C
    C --> D["Tool-calling LLM or offline replay"]
    D --> E["Evidence-linked requirements"]
    E --> F["Deterministic evidence and trust checks"]
    F --> G["SciPy MILP optimizer"]
    G --> H["Independent policy validation"]
    H --> I["Human approval gate"]
    I --> J["Atomic SQLite sandbox execution"]
    J --> K["Ledger reconciliation"]
    F --> L["Read-only Decision Lab"]
    D --> M["Hash-chained audit store"]
    H --> M
    I --> M
    K --> M
```

| Layer | Implementation | Responsibility |
|---|---|---|
| Investigation | [Agent](src/cashpilot/agent/) · OpenAI tool calling / replay | Dynamically investigate documents through seven read-only tools; propose cited requirements. |
| Financial engine | [Engine](src/cashpilot/engine.py) · SciPy MILP | Re-derive payable amounts, validate trust and constraints, select invoices. |
| Orchestration | [Service](src/cashpilot/service.py) · SQLite | Manage state revisions, explicit approval and idempotent, atomic sandbox execution. |
| Research | [Intelligence](src/cashpilot/intelligence.py) · [Evaluation](src/cashpilot/evaluation.py) | Run deterministic what-if studies from a validated, fingerprinted snapshot. |
| Audit | [Audit store](src/cashpilot/audit.py) · SHA-256 | Link event, evidence, recommendation, approval, payment and reconciliation. |
| UX | [Streamlit workspace](app/treasury_workspace.py) | Present financial state, actual agent traces, decision comparisons and governance. |

**Why agentic?** The live agent selects investigation tools dynamically and returns structured, evidence-linked requirements. The workspace orchestrator initiates a new investigation when a simulated financial event changes state. The LLM has no payment-writing tools. Offline replay is a deterministic investigation, clearly labeled rather than presented as live AI.

---

## 03 / Optimization method

For invoice *i*, `x_i` is a binary payment choice, `p_i` the verified payment amount, and `v_i` the documented estimated avoidable cost (eligible near-term fees, operational loss and discount).

| Formulation | One-day decision |
|---|---|
| Objective | Maximize `sum(v_i × x_i)` |
| Cash constraint | `sum(p_i × x_i) ≤ cash − reserve − protected obligations` |
| Eligibility | Outstanding invoice, trusted evidence, positive amount and per-payment limit |
| Decision variable | `x_i ∈ {0, 1}` — whole invoices only |

**30-day model:** extend the decision to `x_(i,t)` for each invoice and eligible day. The solver permits at most one settlement per invoice and imposes daily cumulative cash-flow constraints. It maximizes deadline-sensitive estimated value first, the number of settlements second, and later equivalent payment dates third to preserve liquidity. A separate check validates daily cash headroom and payment uniqueness.

All financial calculations use integer cents. The one-day engine and 30-day research model have distinct scoring windows; forecast alternatives do not issue executable plan IDs or modify financial state.

---

## 04 / Experimental results

**Experimental setup:** the [synthetic dataset](data/seed.json) begins with $25,000 cash, a $10,000 minimum reserve and five invoices totaling $22,500. Six source documents include five reviewed contracts and one unverified notice. Comparisons use the same validated evidence and constraints.

### A. Same-state strategy benchmark

| Strategy | Paid today | Ending cash | Estimated avoided cost |
|---|---:|---:|---:|
| Hold all cash | $0 | $25,000 | $0 |
| Due-date first | $13,350 | $11,650 | $15,350 |
| **CashPilot** | **$13,350** | **$11,650** | **$15,350** |

**Finding:** the due-date heuristic ties CashPilot in this baseline; we do not claim a performance gain where none exists.

### B. Counterfactual: what if we must pay Marketing today?

| Optimized recommendation | Forced hypothetical |
|---|---|
| Cloud + Logistics + Software | Cloud + Marketing + Software |
| Estimated avoided cost: $15,350 | Estimated avoided cost: $12,450 |
| Logistics is paid | Logistics is displaced |

**Finding:** paying Marketing under the same cash constraint sacrifices **$2,900** of modeled avoidable value. Both alternatives satisfy policy. The Decision Lab computes this result by forcing the selected invoice and reoptimizing the remaining capacity.

### C. Multi-period liquidity stress test

| Forecast scenario | Hypothetical cash flow | Fixed schedule shortfall | Adaptive shortfall |
|---|---|---:|---:|
| Base | +$6,000 on day 7 | $0 | $0 |
| Delayed receipt | +$6,000 on day 21 | $3,350 | **$0** |
| Severe shortfall | No receipt; −$4,000 on day 10 | $7,350 | **$0** |

**Finding:** both alternative scenarios admit a feasible adaptive schedule in this dataset. If mandatory cash flows alone breach the protected floor, the system reports infeasibility instead of recommending payment. This is controlled scenario analysis with known hypothetical shocks, not a guarantee about unknown future events.

### D. Agent & system evaluation

| Measure | Result |
|---|---|
| Reviewed contract-term accuracy (replay) | 100% across four synthetic cases |
| Valid citation coverage (replay) | 100% across four synthetic cases |
| Expected decision and policy validation | 4/4, including post-settlement replanning |
| Full automated regression suite | 287 passed · 1 skipped |

The lab measures current investigation tool calls, latency and provider-reported token usage where available. Optional cost estimates use user-entered provider rates. Replay accuracy is not evidence of live LLM accuracy. Missing token usage is explicitly labeled.

---

## 05 / Governance

### Decision Passport — from business event to ledger

| Question | Recorded evidence |
|---|---|
| Why did this run start? | Trigger and financial-state change |
| What facts were used? | Tool calls, document IDs, SHA-256 hashes, verbatim excerpts and claim decisions |
| Why this payment? | Optimizer inputs, objective, policy checks and replan delta |
| Who approved it? | Explicit approval bound to the current plan and demo identity |
| What actually happened? | Sandbox payment, balance after execution and reconciliation |

- **Source trust:** a verbatim quote proves text exists, not that it is authoritative. Unverified claims cannot change payment amounts or priorities unless separately corroborated by verified evidence.
- **Fail-closed execution:** stale plans, missing approval, changed evidence, duplicated payments and policy violations are blocked. State-changing events invalidate prior approvals even if balances return to their earlier values.
- **Simulation isolation:** research has no executable plan ID, authorization or ledger-writing path.
- **Audit integrity:** the hash chain is tamper-evident, not tamper-proof. Full chain rewrites and tail truncation require an external hash anchor to detect. Recorded events and generated explanations are distinguishable.

Approval uses a demo-session label, not authenticated production identity. Audit history is in-memory by default; a file-backed service preserves its separate `.audit.sqlite` history across resets/restarts while the financial database is re-seeded. API keys and model reasoning text are not stored in the audit trail.

---

## 06 / Reproduce the demo

### Three-minute walkthrough

| Step | Operator action | Expected result |
|---|---|---|
| Investigate | Overview → **Investigate & optimize** | Baseline payment plan: $13,350 |
| Challenge | Decision Lab → Counterfactual → **MKT-001** | $2,900 estimated opportunity cost |
| Adapt | Sidebar → **Payroll run due** → **Publish event & replan** | New $4,000 obligation; replacement plan: $10,500 |
| Authorize | Payments → **Approve plan** → **Execute (sandbox)** | Cloud and Logistics paid; cash: $14,500 |
| Verify | Trust Center → **Decision Passport** → **Verify audit trail** | Linked evidence, approval, payment and reconciliation |

Optional: from a fresh reset, show the 30-day forecast, stress test and offline evaluation. After payroll payments, **Customer receipt** adds $6,000 and releases the protected obligation; replan to settle Software and Equipment for $6,850, leaving $13,650. Apply payroll before any baseline execution, otherwise the new obligation may be rejected to protect cash.

### Quick start

Python 3.11+; run from the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,app]'
.venv/bin/pytest -q
PYTHONPATH=src .venv/bin/streamlit run app/streamlit_app.py --server.port 8501
```

Alternatively: `uv sync --extra dev --extra app`, then `uv run pytest -q` and `uv run streamlit run app/streamlit_app.py --server.port 8501`.

In Coder, add `--server.address 0.0.0.0 --server.headless true` and open port 8501 through its workspace preview (`echo "$VSCODE_PROXY_URI" | sed 's/{{port}}/8501/'`). Access is private unless shared in **Open ports**. Keep the preview restricted and use synthetic data only.

| Agent mode | Configuration |
|---|---|
| **OFFLINE REPLAY** | Default; no API key or network required. |
| **LIVE LLM** | Sidebar → AI configuration → enter your own OpenAI key → choose model → accept synthetic-data disclosure → run. |

Live mode sends synthetic tool data to OpenAI. Credentials remain in session memory, not SQLite, files, logs, URLs or Git. **Clear credentials** removes the session key. Errors fall back to labeled replay. The web app deliberately ignores the host's `OPENAI_API_KEY`. `CASHPILOT_FORCE_STUBS=1` enables test stubs. The manual single-page workspace remains available through `app/legacy_app.py`.

<details>
<summary>Python API example (sandbox only)</summary>

```python
from cashpilot.agent import ReplayAgent
from cashpilot.service import CashPilotService

service = CashPilotService(require_approval=True)
run_id = service.begin_run(trigger="demo", actor="demo-session:local")
result = ReplayAgent().run(service.tools_for_run(run_id))
service.record_agent_result(run_id, result)
plan = service.plan(list(result.requirements), run_id=run_id)
service.approve(plan["plan_id"], "demo-session:local")
service.execute(plan["plan_id"], run_key="demo-001")
service.close()
```

</details>

---

## 07 / Limitations & next steps

| Demonstrated here | Not yet demonstrated |
|---|---|
| Contract investigation, constrained optimization, simulated event-triggered replanning | Real ERP/bank integration, continuous event streams and settlement handling |
| Documented discounts and illustrative operational losses | Calibrated risk probabilities and actual customer ROI |
| Sandbox ledger, demo approval and hash-chain verification | Authenticated multi-tenant authorization, durable financial state and external audit anchoring |
| Offline and mocked-provider regression tests | Representative live LLM quality at production scale |

Forecast inputs are hypothetical new flows, not posted transactions. Existing protected obligations remain reserved throughout the horizon. Late fees and operational losses are economic estimates, not separate modeled cash debits. Provider token estimates exclude hidden retries, caching discounts and other billing adjustments.

**Takeaway:** CashPilot demonstrates how agentic investigation, operations research and financial governance can work together. It is intentionally a sandbox decision-support prototype, not a real-money payment system.

### Repository references

[Project specification](PROJECT_SPEC.md) · [Architecture notes](ARCHITECTURE.md) · [Engineering contracts](AGENTS.md) · [Milestones and tests](TASKS.md) · [Test suite](tests/) · [Synthetic data](data/)
