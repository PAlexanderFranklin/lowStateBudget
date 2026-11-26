# CONTEXT.md: Architecture & Developer Steering Guide

This document outlines the architectural principles, data flow, in-memory models, and technical constraints of `lowStateBudget`. It serves as a steering guide for developers and AI agents interacting with or extending this codebase.

---

## 1. Core Design Philosophy: Code-as-Spreadsheet

`lowStateBudget` operates on a pure functional, state-free paradigm:

$$\text{Current State} = f(\text{Initial State}, \text{Raw Bank CSVs}, \text{Regex Rules}, \text{Expected Schedules}, \text{Monthly Allocations})$$

- **No Mutable Ledger**: There is no SQLite database, JSON/CSV ledger, or persistent balance file. State is recomputed from scratch in memory on every execution.
- **Immutable Raw Data**: Bank CSV exports placed in `bank_data/<logical_account>/` are read-only artifacts. The engine never alters, renames, or writes to raw bank files.
- **Reproducible Time-Travel**: Specifying `--date YYYY-MM-DD` or `--date YYYY-MM` evaluates the pipeline exactly as it would have appeared on that historical date.

---

## 2. In-Memory Data Models

The engine utilizes two primary dataclasses defined in `budget.py`:

### `Transaction`
Represents an individual financial event (cleared bank transaction or reconciled projected schedule):
- `date: date`: ISO date of the transaction.
- `account: str`: Logical account key (e.g., `primary_bank`).
- `sub_account: str`: Sub-account identifier from CSV headers (e.g. checking account number, card number, or `"sched"`).
- `payee: str`: Normalized transaction payee or scheduled item name.
- `amount: float`: **Sign convention**: Positive (`+`) = Cash Inflow / Credit; Negative (`-`) = Cash Outflow / Debit.
- `envelope: str`: Assigned budget envelope (or `"Uncategorized"`).
- `kind: str`:
  - `"bank"`: Standard cleared bank transaction.
  - `"scheduled"`: Projected future expense/income from `expected.toml`.
  - `"internal_transfer"`: Net-zero transfer between merged accounts (e.g., credit card autopay from checking). Does not affect account balance or envelope spending.
  - `"unallocated_transfer"`: External transfer between tracked logical accounts (e.g., checking to investment brokerage). Affects account balance directly without impacting monthly category allocations.
  - `"unallocated_scheduled"`: Projected future unallocated transfer.
- `source: str`: Filename of the source CSV or `"expected.toml"`.
- `fingerprint: str`: SHA-256 fingerprint for deduplication.
- `is_income: bool`: True if matched as income (payroll or interest).

### `EnvelopeStatus`
Tracks the running monthly ledger for a single category within a logical account:
- `carryover_in: float`: Unspent envelope balance rolled over from the preceding month.
- `allocated: float`: New funds assigned to the envelope for the current month.
- `net_bank: float`: Sum of all cleared bank debits/credits assigned to this envelope in the current month.
- `net_scheduled: float`: Sum of any pending scheduled transactions for this envelope remaining in the current month.
- `remaining: float`: Property computing total available funds:
  $$\text{remaining} = \text{round}(\text{carryover\_in} + \text{allocated} + \text{net\_bank} + \text{net\_scheduled}, 2)$$

---

## 3. Monthly Pipeline Execution Order (`run_pipeline`)

The pipeline processes months chronologically from `cutoff_date` to `as_of_date`:

```text
[cutoff_date] ──> [Month 1] ──> [Month 2] ──> ... ──> [Active Month (as_of_date)]
```

For each month `ym`:
1. **Rollover Carryover**:
   - For all months after `months[0]`, each envelope's `carryover_in` is initialized to the previous month's ending `remaining`. Monthly buckets (`allocated`, `net_bank`, `net_scheduled`) are reset to zero.
2. **Filter Cleared Bank Transactions**:
   - Ingest cleared transactions where `m_start <= tx.date <= min(m_end, as_of_date)`.
3. **Expand and Reconcile Expected Schedules**:
   - Scheduled items (`expected.toml`) are expanded **only in the active target month** (`is_active_month`).
   - The scheduling window opens at $\max(\text{m\_start}, \text{as\_of\_date} - \text{PAST\_GRACE\_DAYS})$, where `PAST_GRACE_DAYS = 3`. Any scheduled item older than 3 days that has not cleared the bank is automatically expired.
   - `is_fuzzy_match()` compares scheduled items against cleared bank transactions:
     - Same logical account and cashflow direction (inflow vs outflow).
     - Date within $\pm 6$ days.
     - Custom regex or token/substring payee match.
     - Generous tolerance: $\max(75\% \times |\text{expected}|, \$500.00)$ or custom override.
     - Matched scheduled items are dropped (reconciled). Unmatched items are retained as `"scheduled"`.
4. **Apply Transactions to Balances & Envelopes**:
   - Cleared bank transactions update `account_balances`.
   - Incomes are tracked into `curr_month_income` and `curr_month_paycheck_income` (excluding interest).
   - Envelope debits/credits update `net_bank` and `net_scheduled`.
5. **Compute Envelope Allocations**:
   - Allocations are computed **after** Step 4 so that `pct_curr_month_income` can inspect cleared paychecks.
   - Rules cascade: `default` -> `effective <= ym` -> `overrides == ym`.
   - Types:
     - `fixed`: Static monthly dollar amount.
     - `target`: Resets or tops up `carryover_in` to a target amount: $\text{alloc} = \text{round}(\text{target} - \text{carryover\_in}, 2)$.
     - `pct_prev_month_income`: Multiplies the prior month's total income by a ratio.
     - `pct_curr_month_income`: Multiplies the current month's cleared paycheck income by a ratio.

---

## 4. Horizontal Liquidity Accounting Identity

At the dashboard level, the engine computes:

$$\text{Bank Balance (To Date)} + \text{Scheduled (Rem Month)} - \text{Envelopes Remaining} = \text{Estimated Free Cash}$$

- **Bank Balance (To Date)**: Realized liquid cash in the account right now.
- **Scheduled (Rem Month)**: Net projected inflows minus net scheduled outflows for the remainder of the month.
- **Envelopes Remaining**: All envelope commitments, **including Uncategorized expenses**. Incorporating uncategorized spend ensures that unexpected outflows immediately reduce Estimated Free Cash rather than hiding off-screen.
- **Estimated Free Cash**: Uncommitted buffer liquidity available beyond all envelope envelopes and upcoming bills.

---

## 5. Deduplication & Ingestion Strategy

Bank CSVs are downloaded without strict date boundary isolation and often contain overlapping date spans. To eliminate duplicates without mutating files or storing a database:

1. As rows are ingested from `bank_data/<account>/*.csv`, each row is mapped to:
   $$\text{Tuple} = (\text{logical\_account}, \text{sub\_account}, \text{iso\_date}, \text{normalized\_payee}, \text{amount\_in\_cents})$$
2. A per-file occurrence counter handles legitimate identical charges occurring on the same date (e.g. two separate \$4.00 transit charges on the same day):
   $$\text{Fingerprint} = \text{SHA-256}(\text{Tuple} \parallel \text{occurrence\_index})[:16]$$
3. A global set `seen_fingerprints` rejects duplicate rows across overlapping CSV files.

---

## 6. Code & Formatting Constraints

When making modifications to `budget.py`:
1. **Python 3.11+ Built-ins**: Use `tomllib` for parsing TOML files (`tomllib.loads`). Do not introduce external TOML writing libraries or persistent state files.
2. **Currency Formatting**: Always use the helper constant:
   ```python
   CUR = chr(36) # '$'
   ```
   Do not use literal `$` in raw strings intended for LaTeX, shell, or terminal markup to prevent escaping issues.
3. **Terminal UI Isolation**:
   Interactive UI runs inside `with console.screen():` to ensure the alternate screen buffer isolates TUI navigation from the parent shell history. Non-interactive calls (`--print` or piped stdin) print directly to stdout.
4. **Data Workspace Decoupling**:
   `budget.py` must never hardcode personal account numbers, bank names, or absolute workspace paths. All user-specific settings belong in `config/` inside the user's workspace directory.

# Local context
If AGENTS.local.md exists, prioritize instructions in there over those in this file.