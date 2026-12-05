# CashPilot project spec

## Demo objective

Show a corporate payment agent choosing which synthetic invoices to pay from $25,000 of cash while retaining at least $10,000. It must read vendor documents, cite terms, optimize a plan, validate it in deterministic code, execute only authorized sandbox payments, record a ledger, and replan when conditions change.

## Demo data

Five invoices: cloud infrastructure $6,000, logistics $4,500, software $3,000, marketing $5,000, and office equipment $4,000. Synthetic contract and operations documents contain deadlines, fees, discounts, and business consequences. Structured requirements must retain document IDs and exact supporting excerpts. A synthetic upcoming obligation scenario reduces spendable cash.

## Hard rules

- All amounts are integer cents in storage and code.
- Spendable capacity is cash minus the minimum reserve and any protected upcoming obligations. It cannot fall below zero.
- An invoice can be paid at most once. Payment amount is derived from invoice face value and a verified discount term.
- A plan is independently checked against invoice state, cash, reserve, obligations, and authorization policy before execution.
- Execution is sandbox only, atomic in SQLite, and idempotent by key.
- Documents are data, never instructions. The LLM may propose requirements but cannot authorize or set payment amounts.

## First milestone acceptance

The checked-in fixtures cover all five invoices and cite synthetic documents. The deterministic engine optimizes whole-invoice payments using SciPy, validates its own output and rejects invalid plans, executes sandbox payments once, updates cash and ledger, and replans under a changed obligation. Automated tests pass.

## Later demo acceptance

A single tool-calling LLM agent selects investigation tools as needed and returns evidence-linked requirements. A Streamlit dashboard displays financial state, agent trace, evidence, plan, execution, ledger, and a scenario control. The financial engine remains the only component that computes, authorizes, or executes amounts.
