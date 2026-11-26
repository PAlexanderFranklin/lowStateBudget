#!/usr/bin/env python3
"""
budget.py - Stateless Code-as-Spreadsheet Budgeting Engine with
Historical Time-Travel (--date), Recurrence Schedules (3-Day Past Horizon
+ Very Fuzzy Amount Matching), Non-Blocking TUI, and Gemini Report Generator.
"""

from __future__ import annotations
import argparse
import calendar
import csv
import hashlib
import os
import re
import sys
import tomllib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table


# ============================================================================
# CURRENCY HELPERS (Prevents Markdown/LaTeX copy-paste corruption)
# ============================================================================

CUR = chr(36)

# How many days in the past (relative to --date / today) a scheduled item can
# remain pending before automatically expiring if not matched.
PAST_GRACE_DAYS = 3


def usd(val: float) -> str:
    return f"{CUR}{val:,.2f}"


def usd_signed(val: float) -> str:
    return f"{CUR}{val:+,.2f}"


# ============================================================================
# DATA MODELS
# ============================================================================

@dataclass
class Transaction:
    date: date
    account: str
    sub_account: str
    payee: str
    amount: float          # Positive (+) = Inflow, Negative (-) = Outflow
    envelope: str
    kind: str              # "bank", "scheduled", "internal_transfer", "unallocated_transfer", "unallocated_scheduled"
    source: str
    fingerprint: str
    is_income: bool = False


@dataclass
class EnvelopeStatus:
    account: str
    name: str
    carryover_in: float = 0.0
    allocated: float = 0.0
    net_bank: float = 0.0
    net_scheduled: float = 0.0

    @property
    def remaining(self) -> float:
        return round(self.carryover_in + self.allocated + self.net_bank + self.net_scheduled, 2)


# ============================================================================
# DATE & RECURRENCE HELPERS
# ============================================================================

def parse_date(date_str: str) -> date:
    s = date_str.strip()
    if re.fullmatch(r"\d{4}-\d{2}", s):
        y, m = map(int, s.split("-"))
        return date(y, m, calendar.monthrange(y, m)[1])
    for fmt in ("%Y-%m-%d", "%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date format: {date_str}")


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    last_day = calendar.monthrange(y, m)[1]
    return date(y, m, min(d.day, last_day))


def generate_occurrences(start_date: date, every: str, win_start: date, win_end: date) -> List[date]:
    occ: List[date] = []
    every_clean = every.strip().lower()
    if every_clean == "never":
        if win_start <= start_date <= win_end:
            occ.append(start_date)
        return occ

    parts = every_clean.split()
    if len(parts) != 2:
        raise ValueError(f"Invalid recurrence schedule '{every}'. Use 'N weeks', 'N months', or 'never'.")
    n = int(parts[0])
    unit = parts[1]

    curr = start_date
    step = 0
    while curr <= win_end:
        if curr >= win_start:
            occ.append(curr)
        step += 1
        if unit.startswith("week"):
            curr = start_date + timedelta(weeks=n * step)
        elif unit.startswith("month"):
            curr = add_months(start_date, n * step)
        else:
            raise ValueError(f"Unsupported recurrence unit in '{every}'.")
    return occ


def get_months_between(cutoff_date: date, target_date: date) -> List[str]:
    months = []
    curr_y, curr_m = cutoff_date.year, cutoff_date.month
    curr_m += 1
    if curr_m > 12:
        curr_m = 1
        curr_y += 1

    while (curr_y, curr_m) <= (target_date.year, target_date.month):
        months.append(f"{curr_y:04d}-{curr_m:02d}")
        curr_m += 1
        if curr_m > 12:
            curr_m = 1
            curr_y += 1
    return months


# ============================================================================
# ENGINE PIPELINE
# ============================================================================

def classify_payee(payee: str, rules: List[dict]) -> Tuple[str, bool, bool, bool]:
    for rule in rules:
        if re.search(rule["pattern"], payee):
            return (
                rule["envelope"],
                rule.get("is_internal_transfer", False),
                rule.get("is_unallocated_transfer", False),
                rule.get("is_income", False),
            )
    return ("Uncategorized", False, False, False)


def ingest_bank_csvs(bank_dir: Path, rules: List[dict], cutoff_date: date, as_of_date: date) -> List[Transaction]:
    seen_fingerprints: set[str] = set()
    transactions: List[Transaction] = []

    if not bank_dir.exists():
        return transactions

    for account_folder in sorted(bank_dir.iterdir()):
        if not account_folder.is_dir():
            continue
        logical_account = account_folder.name

        for csv_file in sorted(account_folder.glob("*.csv")):
            per_file_counts: Dict[Tuple, int] = {}

            with csv_file.open("r", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if not row:
                        continue

                    if "Transaction Date" in row and "Transaction Amount" in row:
                        tx_date = parse_date(row["Transaction Date"])
                        if tx_date <= cutoff_date or tx_date > as_of_date:
                            continue
                        sub_acc = row.get("Account Number", "default").strip()
                        desc = row.get("Transaction Description", "").strip()
                        tx_type = row.get("Transaction Type", "").strip().lower()
                        raw_amt = float(row["Transaction Amount"])
                        signed_amt = raw_amt if tx_type == "credit" else -abs(raw_amt)

                    elif "Transaction Date" in row and ("Debit" in row or "Credit" in row):
                        tx_date = parse_date(row["Transaction Date"])
                        if tx_date <= cutoff_date or tx_date > as_of_date:
                            continue
                        sub_acc = row.get("Card No.", "cc").strip()
                        desc = row.get("Description", "").strip()
                        debit = float(row["Debit"]) if row.get("Debit") else 0.0
                        credit = float(row["Credit"]) if row.get("Credit") else 0.0
                        signed_amt = credit - debit
                    else:
                        continue

                    norm_desc = " ".join(desc.upper().split())
                    amt_cents = int(round(signed_amt * 100))
                    base_tuple = (logical_account, sub_acc, tx_date.isoformat(), norm_desc, amt_cents)
                    occ_idx = per_file_counts.get(base_tuple, 0) + 1
                    per_file_counts[base_tuple] = occ_idx

                    fp_raw = f"{base_tuple}|{occ_idx}".encode("utf-8")
                    fingerprint = hashlib.sha256(fp_raw).hexdigest()[:16]

                    if fingerprint in seen_fingerprints:
                        continue
                    seen_fingerprints.add(fingerprint)

                    env, is_internal, is_unalloc, is_inc = classify_payee(desc, rules)
                    if is_internal:
                        kind = "internal_transfer"
                    elif is_unalloc:
                        kind = "unallocated_transfer"
                    else:
                        kind = "bank"

                    transactions.append(
                        Transaction(
                            date=tx_date,
                            account=logical_account,
                            sub_account=sub_acc,
                            payee=desc,
                            amount=round(signed_amt, 2),
                            envelope=env,
                            kind=kind,
                            source=csv_file.name,
                            fingerprint=fingerprint,
                            is_income=is_inc,
                        )
                    )

    return sorted(transactions, key=lambda x: (x.date, x.account, x.payee))


def is_fuzzy_match(
    b_tx: Transaction,
    s_acc: str,
    s_name: str,
    s_pattern: Optional[str],
    occ_d: date,
    occ_amt: float,
    s_tol_override: Optional[float],
) -> bool:
    """
    Very fuzzy matcher for scheduled transactions:
    1. Same logical account and same cashflow direction (+ inflow vs - outflow).
    2. Date within +/- 6 days of scheduled occurrence.
    3. Name substring match OR custom regex match.
    4. Very generous dollar tolerance: defaults to max(75% of expected amount, $500.00)
       so variable paychecks ($290 vs $680) or variable bills ($213 vs $79) always reconcile.
    """
    if b_tx.account != s_acc:
        return False
    # Must have the same sign (both inflows or both outflows)
    if (b_tx.amount >= 0) != (occ_amt >= 0):
        return False
    if abs((b_tx.date - occ_d).days) > 6:
        return False

    # Check payee match via custom regex or substring/token overlap
    payee_matched = False
    if s_pattern and re.search(s_pattern, b_tx.payee):
        payee_matched = True
    elif s_name.lower() in b_tx.payee.lower() or b_tx.payee.lower() in s_name.lower():
        payee_matched = True
    else:
        # Check if first significant word (>= 4 chars) of expected name is in bank payee
        first_word = re.split(r"\W+", s_name.strip())[0].lower()
        if len(first_word) >= 4 and first_word in b_tx.payee.lower():
            payee_matched = True

    if not payee_matched:
        return False

    # Very fuzzy amount tolerance: 75% of expected amount or $500, whichever is larger
    fuzzy_tol = s_tol_override if s_tol_override is not None else max(abs(occ_amt) * 0.75, 500.00)
    return abs(b_tx.amount - occ_amt) <= fuzzy_tol


def run_pipeline(workspace: Path, as_of_date: date):
    init_cfg = tomllib.loads((workspace / "config/initial_state.toml").read_text("utf-8"))
    alloc_cfg = tomllib.loads((workspace / "config/allocations.toml").read_text("utf-8"))
    rules_cfg = tomllib.loads((workspace / "config/rules.toml").read_text("utf-8"))["rules"]
    expected_path = workspace / "config/expected.toml"
    expected_specs = tomllib.loads(expected_path.read_text("utf-8")).get("expected", []) if expected_path.exists() else []

    account_labels: Dict[str, str] = {
        k: str(v) for k, v in init_cfg.get("account_labels", {}).items()
    }

    cutoff_date = parse_date(init_cfg["cutoff_date"])
    if as_of_date <= cutoff_date:
        raise ValueError(f"--date ({as_of_date}) must be after cutoff_date ({cutoff_date}).")

    bank_txs = ingest_bank_csvs(workspace / "bank_data", rules_cfg, cutoff_date, as_of_date)
    months = get_months_between(cutoff_date, as_of_date)

    account_balances: Dict[str, float] = {k: float(v) for k, v in init_cfg["accounts"].items()}
    envelopes: Dict[str, Dict[str, EnvelopeStatus]] = {}
    for acc, env_dict in init_cfg.get("envelopes", {}).items():
        envelopes[acc] = {
            env_name: EnvelopeStatus(account=acc, name=env_name, carryover_in=float(val))
            for env_name, val in env_dict.items()
        }

    all_processed_txs: List[Transaction] = []
    prev_month_income_by_acc: Dict[str, float] = {acc: 0.0 for acc in account_balances}

    # Scheduled transactions never stretch into the distant past:
    # Only occurrences >= (as_of_date - PAST_GRACE_DAYS) are kept if unmatched.
    earliest_scheduled_date = as_of_date - timedelta(days=PAST_GRACE_DAYS)

    for ym in months:
        y, m = map(int, ym.split("-"))
        m_start = date(y, m, 1)
        m_end = date(y, m, calendar.monthrange(y, m)[1])
        is_active_month = (ym == months[-1])

        if ym != months[0]:
            for acc in envelopes:
                for env_obj in envelopes[acc].values():
                    env_obj.carryover_in = env_obj.remaining
                    env_obj.allocated = 0.0
                    env_obj.net_bank = 0.0
                    env_obj.net_scheduled = 0.0

        # 1. Bank Transactions in this month (up to as_of_date)
        month_bank_txs = [t for t in bank_txs if m_start <= t.date <= m_end]

        # 2. Expand Recurring Expected Schedule (ONLY for active window >= as_of_date - 3 days)
        scheduled_txs: List[Transaction] = []
        matched_bank_fps: set[str] = set()

        if is_active_month:
            sched_win_start = max(m_start, earliest_scheduled_date)
            for spec in expected_specs:
                s_start = parse_date(spec["start_date"])
                s_every = spec.get("every", "never")
                default_acc = next(iter(account_balances.keys()), "primary_checking")
                s_acc = spec.get("account", default_acc)
                s_name = spec["name"]
                s_pattern = spec.get("match_pattern")
                s_tol = float(spec["tolerance"]) if "tolerance" in spec else None

                occ_dates = generate_occurrences(s_start, s_every, sched_win_start, m_end)
                for occ_d in occ_dates:
                    if "formula" in spec:
                        prev_inc = prev_month_income_by_acc.get(s_acc, 0.0)
                        occ_amt = round(eval(spec["formula"], {"__builtins__": {}}, {"prev_month_income": prev_inc}), 2)
                    else:
                        occ_amt = round(float(spec["amount"]), 2)

                    env, is_int, is_unalloc, is_inc = classify_payee(s_name, rules_cfg)
                    if "envelope" in spec:
                        env = spec["envelope"]
                        if env == "Income":
                            is_inc = True
                        elif env == "Unallocated_Transfer":
                            is_unalloc = True

                    matched_tx = None
                    for b_tx in month_bank_txs:
                        if b_tx.fingerprint in matched_bank_fps:
                            continue
                        if is_fuzzy_match(b_tx, s_acc, s_name, s_pattern, occ_d, occ_amt, s_tol):
                            matched_tx = b_tx
                            break

                    if matched_tx:
                        matched_bank_fps.add(matched_tx.fingerprint)
                    else:
                        scheduled_txs.append(
                            Transaction(
                                date=occ_d,
                                account=s_acc,
                                sub_account="sched",
                                payee=f"{s_name} (every {s_every})" if s_every != "never" else s_name,
                                amount=occ_amt,
                                envelope=env,
                                kind="unallocated_scheduled" if is_unalloc else "scheduled",
                                source="expected.toml",
                                fingerprint=f"sched_{s_name}_{occ_d.isoformat()}",
                                is_income=is_inc,
                            )
                        )

        # 3. Apply Month Transactions & Track Cleared Paycheck Income
        curr_month_income: Dict[str, float] = {acc: 0.0 for acc in account_balances}
        curr_month_paycheck_income: Dict[str, float] = {acc: 0.0 for acc in account_balances}

        for tx in month_bank_txs + scheduled_txs:
            all_processed_txs.append(tx)

            if tx.kind == "internal_transfer":
                continue

            if tx.kind == "bank":
                account_balances[tx.account] = round(account_balances.get(tx.account, 0.0) + tx.amount, 2)
                if tx.is_income:
                    curr_month_income[tx.account] = round(curr_month_income.get(tx.account, 0.0) + tx.amount, 2)
                    if "interest" not in tx.payee.lower():
                        curr_month_paycheck_income[tx.account] = round(
                            curr_month_paycheck_income.get(tx.account, 0.0) + tx.amount, 2
                        )
                else:
                    envelopes.setdefault(tx.account, {})
                    if tx.envelope not in envelopes[tx.account]:
                        envelopes[tx.account][tx.envelope] = EnvelopeStatus(account=tx.account, name=tx.envelope)
                    envelopes[tx.account][tx.envelope].net_bank = round(
                        envelopes[tx.account][tx.envelope].net_bank + tx.amount, 2
                    )

            elif tx.kind == "unallocated_transfer":
                account_balances[tx.account] = round(account_balances.get(tx.account, 0.0) + tx.amount, 2)

            elif tx.kind == "scheduled":
                if tx.is_income:
                    curr_month_income[tx.account] = round(curr_month_income.get(tx.account, 0.0) + tx.amount, 2)
                else:
                    envelopes.setdefault(tx.account, {})
                    if tx.envelope not in envelopes[tx.account]:
                        envelopes[tx.account][tx.envelope] = EnvelopeStatus(account=tx.account, name=tx.envelope)
                    envelopes[tx.account][tx.envelope].net_scheduled = round(
                        envelopes[tx.account][tx.envelope].net_scheduled + tx.amount, 2
                    )

        # 4. Apply Monthly Envelope Allocations (default -> effective <= ym -> overrides == ym)
        for acc, alloc_rules in alloc_cfg.get("default", {}).items():
            envelopes.setdefault(acc, {})

            # Start with base defaults, layer any effective changes <= current month, then exact month overrides
            active_rules = dict(alloc_rules)
            for eff_ym, eff_accs in sorted(alloc_cfg.get("effective", {}).items()):
                if eff_ym <= ym and acc in eff_accs:
                    active_rules.update(eff_accs[acc])
            if ym in alloc_cfg.get("overrides", {}) and acc in alloc_cfg["overrides"][ym]:
                active_rules.update(alloc_cfg["overrides"][ym][acc])

            for env_name, spec in active_rules.items():
                r_type = spec["type"]
                r_val = float(spec["value"])
                target_acc = spec.get("account_filter", acc)

                if r_type == "fixed":
                    alloc_amt = r_val
                elif r_type == "target":
                    # Sets (tops up/resets) the starting balance to exactly r_val
                    curr_rollover = envelopes[acc].get(env_name, EnvelopeStatus(acc, env_name)).carryover_in
                    alloc_amt = round(r_val - curr_rollover, 2)
                elif r_type == "pct_prev_month_income":
                    alloc_amt = round(prev_month_income_by_acc.get(target_acc, 0.0) * r_val, 2)
                elif r_type == "pct_curr_month_income":
                    alloc_amt = round(curr_month_paycheck_income.get(target_acc, 0.0) * r_val, 2)
                else:
                    alloc_amt = 0.0

                if env_name not in envelopes[acc]:
                    envelopes[acc][env_name] = EnvelopeStatus(account=acc, name=env_name)
                envelopes[acc][env_name].allocated = alloc_amt

        prev_month_income_by_acc = curr_month_income

    return account_balances, envelopes, all_processed_txs, months[-1], account_labels


# ============================================================================
# GEMINI REPORT GENERATOR ([r] Action)
# ============================================================================

def generate_gemini_report(
    workspace: Path,
    account_balances: Dict[str, float],
    envelopes: Dict[str, Dict[str, EnvelopeStatus]],
    transactions: List[Transaction],
    active_month: str,
    as_of_date: date,
    output_filename: str = "gemini_report.md",
) -> Path:
    report_path = workspace / output_filename
    rules_file = workspace / "config/rules.toml"
    rules_raw = rules_file.read_text("utf-8") if rules_file.exists() else ""

    lines: List[str] = []
    lines.append("# Budget Categorization & Analysis Report for Gemini")
    lines.append(f"- **Generated On:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`")
    lines.append(f"- **As-Of Date:** `{as_of_date.isoformat()}` (Active Period: `{active_month}`)")
    lines.append("")
    lines.append("## Prompt Instructions for Gemini")
    lines.append(
        "> Please review my **Uncategorized Transactions** below alongside my **Available Envelopes** "
        "and **Existing `config/rules.toml`**. Suggest ready-to-paste `[[rules]]` blocks (using case-insensitive "
        "`(?i)` regex patterns) for `config/rules.toml` to categorize these unmatched payees, and note if any "
        "existing patterns could be consolidated or improved."
    )
    lines.append("")

    # 1. Valid Envelopes List
    lines.append("## 1. Valid Envelopes by Account")
    for acc, env_dict in envelopes.items():
        env_names = [name for name in env_dict.keys() if name != "Uncategorized"]
        lines.append(f"- **`{acc}`**: {', '.join(f'`{n}`' for n in env_names)}")
    lines.append("- **Special Flags**: `is_internal_transfer = true`, `is_unallocated_transfer = true`, `is_income = true`")
    lines.append("")

    # 2. Uncategorized Transactions (Grouped Summary + Full Detail)
    uncat_txs = [t for t in transactions if t.envelope == "Uncategorized"]
    lines.append(f"## 2. Uncategorized Transactions ({len(uncat_txs)} Total)")

    if not uncat_txs:
        lines.append("_All transactions are currently categorized!_")
    else:
        grouped: Dict[str, List[Transaction]] = defaultdict(list)
        for t in uncat_txs:
            grouped[t.payee].append(t)

        lines.append("### 2A. Grouped by Payee Description (Highest Frequency First)")
        lines.append("| Payee Description | Count | Net Amount | Sample Date | Account | Source CSV |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :--- |")
        for payee, t_list in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
            net_amt = sum(x.amount for x in t_list)
            sample = t_list[-1]
            row_cells = [
                f"`{payee}`",
                str(len(t_list)),
                usd_signed(net_amt),
                sample.date.isoformat(),
                f"`{sample.account}`",
                f"`{sample.source}`",
            ]
            lines.append("| " + " | ".join(row_cells) + " |")
        lines.append("")

        lines.append("### 2B. All Uncategorized Line Items")
        lines.append("| Date | Account (Sub) | Payee Description | Amount | Source CSV |")
        lines.append("| :--- | :--- | :--- | :---: | :--- |")
        for t in sorted(uncat_txs, key=lambda x: x.date, reverse=True):
            row_cells = [
                t.date.isoformat(),
                f"`{t.account} ({t.sub_account})`",
                f"`{t.payee}`",
                usd_signed(t.amount),
                f"`{t.source}`",
            ]
            lines.append("| " + " | ".join(row_cells) + " |")
    lines.append("")

    # 3. Current Envelope & Liquidity Snapshot
    lines.append(f"## 3. Envelope Status Snapshot ({active_month})")
    lines.append("| Account | Envelope | Rollover In | Allocated (+) | Bank Activity | Scheduled (Rem) | Remaining Balance |")
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: |")
    for acc, env_dict in envelopes.items():
        for env_name, env_obj in env_dict.items():
            if env_name == "Uncategorized":
                continue
            row_cells = [
                f"`{acc}`",
                f"**{env_name}**",
                usd(env_obj.carryover_in),
                usd(env_obj.allocated),
                usd_signed(env_obj.net_bank),
                usd_signed(env_obj.net_scheduled),
                f"**{usd(env_obj.remaining)}**",
            ]
            lines.append("| " + " | ".join(row_cells) + " |")
    lines.append("")

    # 4. Existing rules.toml
    lines.append("## 4. Current `config/rules.toml`")
    lines.append("```toml")
    lines.append(rules_raw.strip())
    lines.append("```")
    lines.append("")

    # 5. Recent Categorized Transactions for Context (up to 60 most recent)
    cat_txs = [t for t in transactions if t.envelope != "Uncategorized"]
    recent_cat = sorted(cat_txs, key=lambda x: x.date, reverse=True)[:60]
    lines.append(f"## 5. Recent Categorized Transactions (Last {len(recent_cat)} of {len(cat_txs)} for Context)")
    lines.append("| Date | Account | Payee Description | Amount | Assigned Envelope | Type |")
    lines.append("| :--- | :--- | :--- | :---: | :--- | :--- |")
    for t in recent_cat:
        row_cells = [
            t.date.isoformat(),
            f"`{t.account}`",
            f"`{t.payee}`",
            usd_signed(t.amount),
            f"`{t.envelope}`",
            f"`{t.kind}`",
        ]
        lines.append("| " + " | ".join(row_cells) + " |")
    lines.append("")

    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


# ============================================================================
# RENDERING & NON-BLOCKING TWO-VIEW TERMINAL UI
# ============================================================================

def build_dashboard_renderables(
    account_balances: Dict[str, float],
    envelopes: Dict[str, Dict[str, EnvelopeStatus]],
    transactions: List[Transaction],
    active_month: str,
    as_of_date: date,
    account_labels: Optional[Dict[str, str]] = None,
) -> List:
    if account_labels is None:
        account_labels = {}
    renderables = []

    acct_table = Table(
        title=f"1. Unified Liquidity & Estimated Free Cash (As of {as_of_date.isoformat()} | Period {active_month})",
        box=box.ROUNDED,
        header_style="bold magenta",
    )
    acct_table.add_column("Logical Account", style="bold white")
    acct_table.add_column("Bank Balance (To Date)", justify="right", style="cyan")
    acct_table.add_column("Envelopes Remaining", justify="right", style="yellow")
    acct_table.add_column("Scheduled (Rem Month)", justify="right", style="blue")
    acct_table.add_column("Estimated Free Cash", justify="right", style="bold green")

    total_bank = 0.0
    total_env_rem = 0.0
    total_sched = 0.0
    total_free = 0.0

    for acc, bank_bal in account_balances.items():
        acc_envs = envelopes.get(acc, {})
        # Envelopes Remaining (including any Uncategorized spend so nothing is hidden off-screen)
        env_rem = round(sum(e.remaining for e in acc_envs.values()), 2)

        # Net Scheduled transactions for the remainder of the active month
        sched_net = round(
            sum(
                t.amount for t in transactions
                if t.account == acc
                and f"{t.date.year:04d}-{t.date.month:02d}" == active_month
                and t.kind in ("scheduled", "unallocated_scheduled")
            ),
            2,
        )

        # Exact Horizontal Identity:
        # Projected End-of-Month Bank (bank_bal + sched_net) - Envelopes Remaining (env_rem) = Estimated Free Cash
        est_free = round(bank_bal + sched_net - env_rem, 2)

        total_bank = round(total_bank + bank_bal, 2)
        total_env_rem = round(total_env_rem + env_rem, 2)
        total_sched = round(total_sched + sched_net, 2)
        total_free = round(total_free + est_free, 2)

        label = account_labels.get(acc, acc)
        acct_table.add_row(
            label,
            usd(bank_bal),
            usd(env_rem),
            usd_signed(sched_net),
            usd(est_free),
        )

    acct_table.add_section()
    acct_table.add_row(
        "TOTAL LIQUIDITY POOL",
        usd(total_bank),
        usd(total_env_rem),
        usd_signed(total_sched),
        usd(total_free),
        style="bold",
    )
    renderables.append(acct_table)

    env_table = Table(
        title=f"2. Envelope Balances ({active_month})",
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
    )
    env_table.add_column("Account", style="dim")
    env_table.add_column("Envelope", style="bold")
    env_table.add_column("Rollover In", justify="right")
    env_table.add_column("Allocated (+)", justify="right", style="green")
    env_table.add_column("Bank Activity", justify="right", style="yellow")
    env_table.add_column("Scheduled (Rem)", justify="right", style="magenta")
    env_table.add_column("Remaining", justify="right", style="bold")

    for acc, env_dict in envelopes.items():
        for env_name, env_obj in env_dict.items():
            if env_name == "Uncategorized":
                continue
            rem_style = "bold green" if env_obj.remaining >= 0 else "bold red"
            env_table.add_row(
                acc,
                env_name,
                usd(env_obj.carryover_in),
                usd(env_obj.allocated),
                usd_signed(env_obj.net_bank),
                usd_signed(env_obj.net_scheduled),
                f"[{rem_style}]{usd(env_obj.remaining)}[/{rem_style}]",
            )
    renderables.append(env_table)

    uncat_txs = [t for t in transactions if t.envelope == "Uncategorized"]
    if uncat_txs:
        alert_lines = [
            f"• [bold]{t.date}[/bold] | [cyan]{t.account}[/cyan] | [yellow]{t.payee}[/yellow] | [bold red]{usd_signed(t.amount)}[/bold red] ({t.source})"
            for t in uncat_txs[:12]
        ]
        if len(uncat_txs) > 12:
            alert_lines.append(f"... and {len(uncat_txs) - 12} more. Press [bold cyan][r][/bold cyan] to export all to gemini_report.md!")
        renderables.append(
            Panel(
                "\n".join(alert_lines),
                title=f"[bold red]⚠ {len(uncat_txs)} Unmatched Transactions — Press [r] to generate Gemini categorization report[/bold red]",
                border_style="red",
            )
        )
    else:
        renderables.append(
            Panel("[bold green]✓ All transactions matched categorization rules![/bold green]", border_style="green")
        )

    return renderables


def build_transactions_table(transactions: List[Transaction], page: int, page_size: int) -> Tuple[Table, int]:
    sorted_txs = sorted(transactions, key=lambda x: (x.date, x.kind), reverse=True)
    total_pages = max(1, (len(sorted_txs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    slice_txs = sorted_txs[page * page_size : (page + 1) * page_size]

    tx_table = Table(
        title=f"Transaction Explorer — Page {page + 1} of {total_pages} ({len(sorted_txs)} total items)",
        box=box.MINIMAL_DOUBLE_HEAD,
        header_style="bold white",
    )
    tx_table.add_column("Date", style="cyan")
    tx_table.add_column("Account", style="dim")
    tx_table.add_column("Payee / Description")
    tx_table.add_column("Amount", justify="right")
    tx_table.add_column("Envelope")
    tx_table.add_column("Type")

    for tx in slice_txs:
        amt_style = "green" if tx.amount >= 0 else "white"
        if tx.kind == "internal_transfer":
            badge = "[dim cyan]INTERNAL NET-ZERO[/dim cyan]"
        elif "scheduled" in tx.kind:
            badge = "[bold yellow]SCHEDULED[/bold yellow]"
        else:
            badge = "[green]BANK CSV[/green]"

        env_badge = f"[bold red]{tx.envelope}[/bold red]" if tx.envelope == "Uncategorized" else tx.envelope
        tx_table.add_row(
            tx.date.isoformat(),
            f"{tx.account} ({tx.sub_account})",
            tx.payee,
            f"[{amt_style}]{usd_signed(tx.amount)}[/{amt_style}]",
            env_badge,
            badge,
        )

    return tx_table, total_pages


def run_interactive_ui(
    workspace: Path,
    account_balances: Dict[str, float],
    envelopes: Dict[str, Dict[str, EnvelopeStatus]],
    transactions: List[Transaction],
    active_month: str,
    as_of_date: date,
    account_labels: Optional[Dict[str, str]] = None,
    non_interactive: bool = False,
):
    console = Console()
    dash_items = build_dashboard_renderables(
        account_balances, envelopes, transactions, active_month, as_of_date, account_labels=account_labels
    )

    if non_interactive or not sys.stdin.isatty():
        for item in dash_items:
            console.print(item)
        return

    mode = "dashboard"
    page = 0
    page_size = 18
    status_banner: Optional[str] = None

    with console.screen():
        while True:
            console.clear()
            if mode == "dashboard":
                for item in dash_items:
                    console.print(item)
                if status_banner:
                    console.print(Panel(status_banner, border_style="bold green"))
                console.print(
                    Panel(
                        "[bold cyan][t][/bold cyan] Open Transaction Explorer   "
                        "[bold cyan][r][/bold cyan] Generate Gemini Report (`gemini_report.md`)   "
                        "[bold cyan][q][/bold cyan] Quit",
                        box=box.ROUNDED,
                        style="white",
                    )
                )
                cmd = console.input("[bold cyan]Action (t/r/q): [/bold cyan]").strip().lower()
                if cmd == "t":
                    mode = "transactions"
                    status_banner = None
                elif cmd == "r":
                    out_path = generate_gemini_report(
                        workspace, account_balances, envelopes, transactions, active_month, as_of_date
                    )
                    uncat_count = sum(1 for t in transactions if t.envelope == "Uncategorized")
                    status_banner = (
                        f"[bold green]✓ Saved AI categorization report to:[/bold green] [bold white]{out_path.resolve()}[/bold white]\n"
                        f"Includes {uncat_count} uncategorized transactions, grouped payee summaries, active envelopes, and current rules.toml."
                    )
                elif cmd in ("q", "quit", "exit"):
                    break
            else:
                tx_table, total_pages = build_transactions_table(transactions, page, page_size)
                console.print(tx_table)
                if status_banner:
                    console.print(Panel(status_banner, border_style="bold green"))
                console.print(
                    Panel(
                        "[bold cyan][n / j / Enter][/bold cyan] Next Page   "
                        "[bold cyan][p / k][/bold cyan] Prev Page   "
                        "[bold cyan][r][/bold cyan] Generate Gemini Report   "
                        "[bold cyan][b][/bold cyan] Back to Dashboard   "
                        "[bold cyan][q][/bold cyan] Quit",
                        box=box.ROUNDED,
                    )
                )
                cmd = console.input("[bold cyan]Explorer Action (n/p/r/b/q): [/bold cyan]").strip().lower()
                if cmd in ("n", "j", ""):
                    if page + 1 < total_pages:
                        page += 1
                elif cmd in ("p", "k"):
                    if page > 0:
                        page -= 1
                elif cmd == "r":
                    out_path = generate_gemini_report(
                        workspace, account_balances, envelopes, transactions, active_month, as_of_date
                    )
                    status_banner = f"[bold green]✓ Saved AI report to:[/bold green] [bold white]{out_path.resolve()}[/bold white]"
                elif cmd in ("b", "d"):
                    mode = "dashboard"
                    status_banner = None
                elif cmd in ("q", "quit", "exit"):
                    break

    for item in dash_items:
        console.print(item)
    if status_banner:
        console.print(Panel(status_banner, border_style="bold green"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stateless Code-as-Spreadsheet Budgeting Engine")
    parser.add_argument(
        "-w", "--workspace",
        default=os.environ.get("LOW_STATE_BUDGET_WORKSPACE", "."),
        help=(
            "Path to the active data workspace containing config/ and bank_data/ "
            "(defaults to LOW_STATE_BUDGET_WORKSPACE env var or current directory)."
        ),
    )
    parser.add_argument(
        "-d", "--date",
        default=date.today().isoformat(),
        help="Target historical date (YYYY-MM-DD or YYYY-MM). Defaults to today.",
    )
    parser.add_argument(
        "--print",
        action="store_true",
        dest="print_only",
        help="Print dashboard directly to stdout without interactive mode.",
    )
    parser.add_argument(
        "-r", "--report",
        action="store_true",
        help="Generate gemini_report.md immediately from the CLI.",
    )
    args = parser.parse_args()

    ws = Path(args.workspace).expanduser().resolve()
    if not (ws / "config/initial_state.toml").exists():
        print(
            f"Error: Workspace config not found at '{ws / 'config/initial_state.toml'}'.\n"
            "Pass --workspace /path/to/data, set LOW_STATE_BUDGET_WORKSPACE, "
            "or copy the templates from examples/ to start a new workspace.",
            file=sys.stderr,
        )
        sys.exit(1)

    target_d = parse_date(args.date)
    acc_bal, envs, txs, active_m, acct_labels = run_pipeline(ws, target_d)

    if args.report:
        report_file = generate_gemini_report(ws, acc_bal, envs, txs, active_m, target_d)
        print(f"Generated Gemini report: {report_file.resolve()}")

    run_interactive_ui(
        ws,
        acc_bal,
        envs,
        txs,
        active_m,
        target_d,
        account_labels=acct_labels,
        non_interactive=args.print_only,
    )