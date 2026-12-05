# Architecture

## Components

1. **Synthetic documents and fixtures:** Markdown vendor terms and a JSON seed dataset. `requirements.json` is a reviewed extraction fixture for the first milestone, with exact excerpts and document IDs. Later the agent produces the same shape from tool results.
2. **SQLite state:** Invoices, cash/policy, upcoming obligations, payments, and a transaction ledger. Money is stored as integer cents.
3. **Deterministic engine:** Builds payable candidates from face value and validated requirements, uses `scipy.optimize.milp` for binary whole-invoice selection under protected cash capacity, then independently validates the plan. Scores represent documented avoidable fee, discount, or operational loss estimates; they are decision inputs, not hard constraints.
4. **Sandbox executor:** Rechecks authorization and current state inside an immediate SQLite transaction, uses a unique idempotency key, debits cash, closes invoices, and writes the ledger atomically. No external payment API is called.
5. **Later agent and UI:** One tool-calling LLM investigates untrusted documents and proposes cited requirements. Streamlit presents trace, evidence, plan, approvals, results, and scenarios. The agent never writes to SQLite or performs payments directly.

## Trust boundary

Only deterministic code derives payable amounts, enforces reserves, validates authorization, and mutates balances. Document excerpts must match known synthetic sources before requirements affect a plan. All payment execution is explicitly sandboxed.

## Demo tradeoffs

Whole invoices only; no partial payments, settlement delays, tax handling, or real bank integration. Risk estimates in synthetic documents are illustrative, so optimization demonstrates a constrained decision process rather than a production valuation model.
