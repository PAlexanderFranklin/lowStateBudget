# lowStateBudget

A stateless "Code-as-Spreadsheet" envelope budgeting engine in Python.

Rather than maintaining a persistent database or a mutable ledger file, `lowStateBudget` computes your complete financial state dynamically in memory on every run as a pure functional pipeline:

$$\text{Current State} = f(\text{Initial State}, \text{Immutable Bank CSVs}, \text{Regex Rules}, \text{Expected Schedules}, \text{Monthly Allocations})$$

Drop your raw, immutable bank CSV exports into account folders and let the engine deduplicate transactions, apply regex categorization rules, reconcile scheduled expenses, and project your true liquidity across months.

---

## Key Features

- **Pure Functional Pipeline**: Raw bank exports remain 100% read-only and immutable. No database migrations, corruption risks, or mutable ledger files.
- **Unified Liquidity Pools**: Combine checking and credit card accounts (e.g. when treating a credit card like a debit card paid automatically from checking) into a single logical account. Internal credit card payments automatically net out to zero, eliminating double-counting while preserving itemized card expenses.
- **Historical Time-Travel**: Inspect your finances at any point in history using `-d YYYY-MM-DD` or `-d YYYY-MM`. The engine computes exact rollovers, cleared bank transactions, and active schedules up to that date.
- **Fuzzy Scheduled Transaction Reconciliation**: Project recurring paychecks and bills (`config/expected.toml`) into the current month. The engine reconciles expected items against cleared bank transactions using fuzzy matching ($\pm 6$ days, sign matching, payee tokens, and flexible dollar tolerance) and automatically expires unmatched items after a configurable past horizon (3 days).
- **Dynamic Envelope Allocations**: Support for `fixed` amounts, `target` top-ups (replaces starting balance up to a ceiling), and dynamic percentages (`pct_prev_month_income` or `pct_curr_month_income` based on cleared paychecks). Supports permanent forward changes (`effective`) and single-month exceptions (`overrides`).
- **Two-View Non-Blocking Terminal UI (`rich`)**:
  - **Dashboard**: Unified liquidity summary, horizontal liquidity identity check, envelope balances, and alert panel for unmapped payees.
  - **Transaction Explorer**: Paginated, chronological transaction viewer showing bank rows, scheduled items, and internal transfers.
- **AI Categorization Report Generator (`[r]` or `--report`)**: Press `[r]` in the TUI or pass `--report` on the CLI to produce `gemini_report.md` containing uncategorized payees grouped by frequency, active envelope schemas, and existing rules ready for LLM-assisted rule generation.

---

## Requirements & Installation

- **Python**: 3.11 or newer (leverages standard library `tomllib`).
- **Dependencies**: Only `rich` is required for terminal rendering.

```bash
git clone https://github.com/yourusername/lowStateBudget.git
cd lowStateBudget
pip install -r requirements.txt
```

---

## Workspace Layout

`lowStateBudget` separates the budgeting engine (`budget.py`) from personal financial data. A workspace directory contains your configurations and bank exports:

```text
my_budget_workspace/
├── config/
│   ├── initial_state.toml    # Cutoff date, starting balances, baseline envelope rollovers
│   ├── allocations.toml      # Monthly envelope rules (default, effective, overrides)
│   ├── expected.toml         # Recurring and one-off scheduled transactions
│   └── rules.toml            # Regex rules mapping payees to envelopes
└── bank_data/
    ├── primary_bank/         # CSV exports for primary logical account (checking, CC)
    │   ├── 2026-08_checking.csv
    │   └── 2026-08_credit_card.csv
    └── savings_bank/         # CSV exports for another logical account
        └── 2026-08_savings.csv
```

---

## Running the Engine

### 1. Point to an External Workspace

You can point `budget.py` to your private workspace using the `--workspace` / `-w` flag:

```bash
python3 budget.py --workspace /path/to/my_budget_workspace
```

Or set the `LOW_STATE_BUDGET_WORKSPACE` environment variable:

```bash
export LOW_STATE_BUDGET_WORKSPACE=/path/to/my_budget_workspace
python3 budget.py
```

### 2. Convenience Shell Alias

To run the budget from any terminal window:

```bash
alias budget='python3 /path/to/lowStateBudget/budget.py -w /path/to/my_budget_workspace'
```

### 3. CLI Options

```text
usage: budget.py [-h] [-w WORKSPACE] [-d DATE] [--print] [-r]

options:
  -h, --help            Show this help message and exit
  -w, --workspace WORKSPACE
                        Path to data workspace containing config/ and bank_data/
                        (defaults to LOW_STATE_BUDGET_WORKSPACE env var or current directory)
  -d, --date DATE       Target historical date (YYYY-MM-DD or YYYY-MM). Defaults to today.
  --print               Print dashboard directly to stdout without interactive mode.
  -r, --report          Generate gemini_report.md immediately from the CLI.
```

---

## Initializing a New Workspace from Examples

The repository includes a complete set of sanitized templates and sample data in `examples/`:

1. Create a workspace directory:
   ```bash
   mkdir -p ~/my_budget/config ~/my_budget/bank_data/primary_bank
   ```

2. Copy and rename configuration templates:
   ```bash
   cp examples/config/initial_state.example.toml ~/my_budget/config/initial_state.toml
   cp examples/config/allocations.example.toml ~/my_budget/config/allocations.toml
   cp examples/config/expected.example.toml ~/my_budget/config/expected.toml
   cp examples/config/rules.example.toml ~/my_budget/config/rules.toml
   ```

3. (Optional) Copy sample CSVs to test the engine:
   ```bash
   cp examples/bank_data/primary_bank/*.csv ~/my_budget/bank_data/primary_bank/
   ```

4. Launch the engine against the new workspace:
   ```bash
   python3 budget.py -w ~/my_budget --print -d 2026-08-31
   ```

---

## Core Accounting Concepts

### Horizontal Liquidity Identity

For every logical account and across the entire portfolio, the engine maintains the horizontal identity:

$$\text{Bank Balance (To Date)} + \text{Scheduled (Rem Month)} - \text{Envelopes Remaining} = \text{Estimated Free Cash}$$

- **Bank Balance (To Date)**: Cleared bank transactions strictly between `cutoff_date` and `--date`, plus initial balances.
- **Scheduled (Rem Month)**: Net projected inflows and outflows remaining in the active month.
- **Envelopes Remaining**: Cumulative envelope rollovers plus allocations minus actual and scheduled spending. Uncategorized spending is included so that no outflow is hidden off-screen.
- **Estimated Free Cash**: Uncommitted liquidity available without breaking envelope obligations.

### In-Memory Deduplication

Bank CSV files frequently overlap in date ranges when downloaded periodically. `lowStateBudget` hashes each row in memory using a SHA-256 fingerprint:

$$\text{SHA-256}(\text{logical\_account}, \text{sub\_account}, \text{iso\_date}, \text{normalized\_payee}, \text{amount\_in\_cents}, \text{occurrence\_index})$$

Overlapping CSV exports can be dropped into `bank_data/<account>/` without duplicating transactions or requiring manual deduplication.

---
## Acknowledgements
This project was generated using ai.


## License

MIT License. See [LICENSE](LICENSE) for details.
