"""Double entry finance for StockVault.

Money is always integer cents. Ledger lines are always in the organisation
base currency. Source documents may carry a document currency plus an
exchange rate stored as rate_micro, meaning the rate multiplied by one
million, so conversion stays in exact integer arithmetic.
"""

import hashlib
import re
import sqlite3
from datetime import date, timedelta

from .app import ApiError, clean_date, clean_int, clean_text

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS fin_sequences (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    next_value INTEGER NOT NULL DEFAULT 1 CHECK (next_value > 0),
    UNIQUE (org_id, name)
);
CREATE TABLE IF NOT EXISTS fin_accounts (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    account_type TEXT NOT NULL CHECK (account_type IN
        ('asset', 'liability', 'equity', 'income', 'expense')),
    subtype TEXT NOT NULL DEFAULT 'general',
    normal_balance TEXT NOT NULL CHECK (normal_balance IN ('debit', 'credit')),
    parent_id INTEGER REFERENCES fin_accounts(id),
    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (length(currency) = 3),
    description TEXT NOT NULL DEFAULT '',
    is_system INTEGER NOT NULL DEFAULT 0 CHECK (is_system IN (0, 1)),
    allow_posting INTEGER NOT NULL DEFAULT 1 CHECK (allow_posting IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (org_id, code)
);
CREATE TABLE IF NOT EXISTS fin_periods (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    starts_on TEXT NOT NULL,
    ends_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'locked', 'closed')),
    locked_by INTEGER REFERENCES users(id),
    locked_at TEXT,
    closed_by INTEGER REFERENCES users(id),
    closed_at TEXT,
    closing_journal_id INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (ends_on >= starts_on),
    UNIQUE (org_id, starts_on, ends_on)
);
CREATE TABLE IF NOT EXISTS fin_tax_rates (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    rate_bps INTEGER NOT NULL CHECK (rate_bps BETWEEN 0 AND 10000),
    kind TEXT NOT NULL DEFAULT 'both'
        CHECK (kind IN ('output', 'input', 'both')),
    effective_from TEXT,
    effective_to TEXT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (effective_to IS NULL OR effective_from IS NULL
        OR effective_to >= effective_from),
    UNIQUE (org_id, code)
);
CREATE TABLE IF NOT EXISTS fin_journals (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    entry_no TEXT NOT NULL,
    entry_date TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'manual',
    source_id INTEGER,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'posted', 'reversed', 'void')),
    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (length(currency) = 3),
    total_debit_cents INTEGER NOT NULL DEFAULT 0 CHECK (total_debit_cents >= 0),
    total_credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (total_credit_cents >= 0),
    reversal_of_id INTEGER REFERENCES fin_journals(id),
    reversed_by_id INTEGER REFERENCES fin_journals(id),
    created_by INTEGER REFERENCES users(id),
    posted_by INTEGER REFERENCES users(id),
    posted_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (org_id, entry_no)
);
CREATE TABLE IF NOT EXISTS fin_journal_lines (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    journal_id INTEGER NOT NULL REFERENCES fin_journals(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES fin_accounts(id),
    debit_cents INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0),
    credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
    memo TEXT NOT NULL DEFAULT '',
    cost_center TEXT NOT NULL DEFAULT '',
    party_type TEXT NOT NULL DEFAULT ''
        CHECK (party_type IN ('', 'supplier', 'customer', 'employee', 'other')),
    party_id INTEGER,
    tax_rate_id INTEGER REFERENCES fin_tax_rates(id),
    CHECK ((debit_cents > 0 AND credit_cents = 0)
        OR (credit_cents > 0 AND debit_cents = 0))
);
CREATE TABLE IF NOT EXISTS fin_bank_accounts (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    bank_name TEXT NOT NULL DEFAULT '',
    account_last4 TEXT NOT NULL DEFAULT '' CHECK (length(account_last4) <= 4),
    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (length(currency) = 3),
    gl_account_id INTEGER NOT NULL REFERENCES fin_accounts(id),
    opening_balance_cents INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (org_id, gl_account_id),
    UNIQUE (org_id, name)
);
CREATE TABLE IF NOT EXISTS fin_expenses (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    expense_no TEXT NOT NULL,
    payee TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES fin_accounts(id),
    expense_date TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    reference TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (length(currency) = 3),
    exchange_rate_micro INTEGER NOT NULL DEFAULT 1000000
        CHECK (exchange_rate_micro > 0),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    base_amount_cents INTEGER NOT NULL CHECK (base_amount_cents >= 0),
    base_tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (base_tax_cents >= 0),
    base_total_cents INTEGER NOT NULL CHECK (base_total_cents > 0),
    tax_rate_id INTEGER REFERENCES fin_tax_rates(id),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN
        ('draft', 'submitted', 'approved', 'rejected', 'paid', 'void')),
    bank_account_id INTEGER REFERENCES fin_bank_accounts(id),
    journal_id INTEGER REFERENCES fin_journals(id),
    payment_journal_id INTEGER REFERENCES fin_journals(id),
    created_by INTEGER REFERENCES users(id),
    submitted_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    approved_at TEXT,
    paid_at TEXT,
    rejection_reason TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (org_id, expense_no)
);
CREATE TABLE IF NOT EXISTS fin_bills (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    purchase_order_id INTEGER REFERENCES purchase_orders(id),
    bill_no TEXT NOT NULL,
    issue_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (length(currency) = 3),
    exchange_rate_micro INTEGER NOT NULL DEFAULT 1000000
        CHECK (exchange_rate_micro > 0),
    subtotal_cents INTEGER NOT NULL DEFAULT 0 CHECK (subtotal_cents >= 0),
    tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
    total_cents INTEGER NOT NULL DEFAULT 0 CHECK (total_cents >= 0),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK (paid_cents >= 0),
    base_subtotal_cents INTEGER NOT NULL DEFAULT 0
        CHECK (base_subtotal_cents >= 0),
    base_tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (base_tax_cents >= 0),
    base_total_cents INTEGER NOT NULL DEFAULT 0 CHECK (base_total_cents >= 0),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN
        ('draft', 'open', 'partly_paid', 'paid', 'void')),
    journal_id INTEGER REFERENCES fin_journals(id),
    notes TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (due_date >= issue_date),
    CHECK (paid_cents <= total_cents),
    UNIQUE (org_id, supplier_id, bill_no)
);
CREATE TABLE IF NOT EXISTS fin_bill_lines (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    bill_id INTEGER NOT NULL REFERENCES fin_bills(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES fin_accounts(id),
    description TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    tax_rate_id INTEGER REFERENCES fin_tax_rates(id),
    tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
    cost_center TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS fin_supplier_payments (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    payment_no TEXT NOT NULL,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    bank_account_id INTEGER REFERENCES fin_bank_accounts(id),
    payment_date TEXT NOT NULL,
    reference TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (length(currency) = 3),
    exchange_rate_micro INTEGER NOT NULL DEFAULT 1000000
        CHECK (exchange_rate_micro > 0),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    allocated_cents INTEGER NOT NULL DEFAULT 0 CHECK (allocated_cents >= 0),
    base_amount_cents INTEGER NOT NULL CHECK (base_amount_cents > 0),
    status TEXT NOT NULL DEFAULT 'recorded'
        CHECK (status IN ('recorded', 'void')),
    journal_id INTEGER REFERENCES fin_journals(id),
    created_by INTEGER REFERENCES users(id),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (allocated_cents <= amount_cents),
    UNIQUE (org_id, payment_no),
    UNIQUE (org_id, reference)
);
CREATE TABLE IF NOT EXISTS fin_payment_allocations (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    payment_id INTEGER NOT NULL
        REFERENCES fin_supplier_payments(id) ON DELETE CASCADE,
    bill_id INTEGER NOT NULL REFERENCES fin_bills(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    base_amount_cents INTEGER NOT NULL CHECK (base_amount_cents >= 0),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'void')),
    journal_id INTEGER REFERENCES fin_journals(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS fin_credit_notes (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    credit_no TEXT NOT NULL,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    sales_order_id INTEGER REFERENCES sales_orders(id),
    issue_date TEXT NOT NULL,
    reason TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    applied_cents INTEGER NOT NULL DEFAULT 0 CHECK (applied_cents >= 0),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'issued', 'partly_applied', 'applied', 'void')),
    journal_id INTEGER REFERENCES fin_journals(id),
    created_by INTEGER REFERENCES users(id),
    issued_by INTEGER REFERENCES users(id),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (applied_cents <= total_cents),
    UNIQUE (org_id, credit_no)
);
CREATE TABLE IF NOT EXISTS fin_credit_applications (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    credit_note_id INTEGER NOT NULL
        REFERENCES fin_credit_notes(id) ON DELETE CASCADE,
    sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'void')),
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS fin_bank_transactions (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    bank_account_id INTEGER NOT NULL
        REFERENCES fin_bank_accounts(id) ON DELETE CASCADE,
    txn_date TEXT NOT NULL,
    description TEXT NOT NULL,
    reference TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL CHECK (amount_cents <> 0),
    base_amount_cents INTEGER NOT NULL CHECK (base_amount_cents <> 0),
    balance_after_cents INTEGER,
    status TEXT NOT NULL DEFAULT 'unreconciled' CHECK (status IN
        ('unreconciled', 'matched', 'reconciled', 'ignored')),
    matched_journal_line_id INTEGER REFERENCES fin_journal_lines(id),
    journal_id INTEGER REFERENCES fin_journals(id),
    suggested_account_id INTEGER REFERENCES fin_accounts(id),
    suggested_rule_id INTEGER,
    import_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (org_id, bank_account_id, import_hash)
);
CREATE TABLE IF NOT EXISTS fin_recon_rules (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    pattern TEXT NOT NULL,
    match_field TEXT NOT NULL DEFAULT 'description'
        CHECK (match_field IN ('description', 'reference', 'either')),
    amount_sign TEXT NOT NULL DEFAULT 'any'
        CHECK (amount_sign IN ('any', 'positive', 'negative')),
    min_amount_cents INTEGER CHECK (min_amount_cents IS NULL OR min_amount_cents >= 0),
    max_amount_cents INTEGER CHECK (max_amount_cents IS NULL OR max_amount_cents >= 0),
    account_id INTEGER NOT NULL REFERENCES fin_accounts(id),
    priority INTEGER NOT NULL DEFAULT 100 CHECK (priority BETWEEN 1 AND 1000),
    auto_post INTEGER NOT NULL DEFAULT 0 CHECK (auto_post IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (max_amount_cents IS NULL OR min_amount_cents IS NULL
        OR max_amount_cents >= min_amount_cents)
);
CREATE TABLE IF NOT EXISTS fin_tax_periods (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    starts_on TEXT NOT NULL,
    ends_on TEXT NOT NULL,
    due_date TEXT,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'filed', 'paid')),
    output_tax_cents INTEGER,
    input_tax_cents INTEGER,
    net_payable_cents INTEGER,
    filing_reference TEXT NOT NULL DEFAULT '',
    filed_by INTEGER REFERENCES users(id),
    filed_at TEXT,
    paid_at TEXT,
    journal_id INTEGER REFERENCES fin_journals(id),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (ends_on >= starts_on),
    UNIQUE (org_id, starts_on, ends_on)
);
CREATE TABLE IF NOT EXISTS fin_budgets (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    starts_on TEXT NOT NULL,
    ends_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'archived')),
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (ends_on >= starts_on),
    UNIQUE (org_id, name)
);
CREATE TABLE IF NOT EXISTS fin_budget_lines (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    budget_id INTEGER NOT NULL REFERENCES fin_budgets(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES fin_accounts(id),
    period_label TEXT NOT NULL CHECK (length(period_label) = 7),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    notes TEXT NOT NULL DEFAULT '',
    UNIQUE (budget_id, account_id, period_label)
);
CREATE TABLE IF NOT EXISTS fin_currency_rates (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    from_currency TEXT NOT NULL CHECK (length(from_currency) = 3),
    to_currency TEXT NOT NULL CHECK (length(to_currency) = 3),
    rate_micro INTEGER NOT NULL CHECK (rate_micro > 0),
    effective_date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (from_currency <> to_currency),
    UNIQUE (org_id, from_currency, to_currency, effective_date)
);
CREATE INDEX IF NOT EXISTS idx_fin_accounts_org_type
    ON fin_accounts(org_id, account_type, code);
CREATE INDEX IF NOT EXISTS idx_fin_periods_org_dates
    ON fin_periods(org_id, starts_on, ends_on, status);
CREATE INDEX IF NOT EXISTS idx_fin_journals_org_date
    ON fin_journals(org_id, entry_date, status);
CREATE INDEX IF NOT EXISTS idx_fin_journals_source
    ON fin_journals(org_id, source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_fin_lines_journal
    ON fin_journal_lines(journal_id);
CREATE INDEX IF NOT EXISTS idx_fin_lines_org_account
    ON fin_journal_lines(org_id, account_id);
CREATE INDEX IF NOT EXISTS idx_fin_expenses_org_status
    ON fin_expenses(org_id, status, expense_date);
CREATE INDEX IF NOT EXISTS idx_fin_bills_org_status_due
    ON fin_bills(org_id, status, due_date);
CREATE INDEX IF NOT EXISTS idx_fin_bills_supplier
    ON fin_bills(org_id, supplier_id, status);
CREATE INDEX IF NOT EXISTS idx_fin_payments_supplier
    ON fin_supplier_payments(org_id, supplier_id, payment_date);
CREATE INDEX IF NOT EXISTS idx_fin_allocations_bill
    ON fin_payment_allocations(org_id, bill_id, status);
CREATE INDEX IF NOT EXISTS idx_fin_credit_customer
    ON fin_credit_notes(org_id, customer_id, status);
CREATE INDEX IF NOT EXISTS idx_fin_credit_apps_order
    ON fin_credit_applications(org_id, sales_order_id, status);
CREATE INDEX IF NOT EXISTS idx_fin_bank_txn_account
    ON fin_bank_transactions(org_id, bank_account_id, status, txn_date);
CREATE UNIQUE INDEX IF NOT EXISTS idx_fin_bank_txn_matched_line
    ON fin_bank_transactions(matched_journal_line_id)
    WHERE matched_journal_line_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_fin_rules_org_priority
    ON fin_recon_rules(org_id, active, priority);
CREATE INDEX IF NOT EXISTS idx_fin_tax_periods_org
    ON fin_tax_periods(org_id, starts_on, ends_on);
CREATE INDEX IF NOT EXISTS idx_fin_budget_lines_budget
    ON fin_budget_lines(org_id, budget_id, period_label);
CREATE INDEX IF NOT EXISTS idx_fin_rates_lookup
    ON fin_currency_rates(org_id, from_currency, to_currency, effective_date);
CREATE TRIGGER IF NOT EXISTS fin_journal_period_locked_insert
BEFORE INSERT ON fin_journals
WHEN EXISTS (
    SELECT 1 FROM fin_periods
    WHERE org_id = NEW.org_id AND status IN ('locked', 'closed')
      AND NEW.entry_date BETWEEN starts_on AND ends_on
)
BEGIN
    SELECT RAISE(ABORT, 'accounting period is locked');
END;
CREATE TRIGGER IF NOT EXISTS fin_journal_period_locked_update
BEFORE UPDATE OF entry_date ON fin_journals
WHEN EXISTS (
    SELECT 1 FROM fin_periods
    WHERE org_id = NEW.org_id AND status IN ('locked', 'closed')
      AND NEW.entry_date BETWEEN starts_on AND ends_on
)
BEGIN
    SELECT RAISE(ABORT, 'accounting period is locked');
END;
CREATE TRIGGER IF NOT EXISTS fin_journal_lines_insert_draft_only
BEFORE INSERT ON fin_journal_lines
WHEN COALESCE((SELECT status FROM fin_journals WHERE id = NEW.journal_id), '')
    <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'posted journal lines are immutable');
END;
CREATE TRIGGER IF NOT EXISTS fin_journal_lines_update_draft_only
BEFORE UPDATE ON fin_journal_lines
WHEN COALESCE((SELECT status FROM fin_journals WHERE id = OLD.journal_id), '')
    <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'posted journal lines are immutable');
END;
CREATE TRIGGER IF NOT EXISTS fin_journal_lines_delete_draft_only
BEFORE DELETE ON fin_journal_lines
WHEN COALESCE((SELECT status FROM fin_journals WHERE id = OLD.journal_id), '')
    <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'posted journal lines are immutable');
END;
CREATE TRIGGER IF NOT EXISTS fin_journal_delete_draft_only
BEFORE DELETE ON fin_journals
WHEN OLD.status IN ('posted', 'reversed')
BEGIN
    SELECT RAISE(ABORT, 'posted journals cannot be deleted');
END;
"""

ACCOUNT_TYPES = ("asset", "liability", "equity", "income", "expense")
DEFAULT_NORMAL = {
    "asset": "debit",
    "liability": "credit",
    "equity": "credit",
    "income": "credit",
    "expense": "debit",
}
# code, name, type, subtype, normal balance
DEFAULT_ACCOUNTS = [
    ("1000", "Cash", "asset", "cash", "debit"),
    ("1010", "Bank", "asset", "bank", "debit"),
    ("1100", "Accounts Receivable", "asset", "receivable", "debit"),
    ("1200", "Inventory", "asset", "inventory", "debit"),
    ("1300", "Input Tax Recoverable", "asset", "tax_input", "debit"),
    ("1400", "Prepaid Expenses", "asset", "prepaid", "debit"),
    ("1500", "Equipment", "asset", "fixed_asset", "debit"),
    ("1510", "Accumulated Depreciation", "asset", "contra_asset", "credit"),
    ("1600", "Supplier Advances", "asset", "advance", "debit"),
    ("2000", "Accounts Payable", "liability", "payable", "credit"),
    ("2100", "Tax Payable", "liability", "tax_output", "credit"),
    ("2200", "Accrued Expenses", "liability", "accrual", "credit"),
    ("2300", "Customer Deposits", "liability", "deposit", "credit"),
    ("2400", "Payroll Payable", "liability", "payroll", "credit"),
    ("2500", "Loans Payable", "liability", "loan", "credit"),
    ("3000", "Owner Capital", "equity", "capital", "credit"),
    ("3100", "Retained Earnings", "equity", "retained", "credit"),
    ("3900", "Opening Balance Equity", "equity", "opening", "credit"),
    ("4000", "Sales Revenue", "income", "revenue", "credit"),
    ("4100", "Other Income", "income", "other_income", "credit"),
    ("4200", "Sales Returns", "income", "contra_revenue", "debit"),
    ("4300", "Foreign Exchange Gain", "income", "fx_gain", "credit"),
    ("5000", "Cost of Goods Sold", "expense", "cogs", "debit"),
    ("6000", "Rent", "expense", "operating", "debit"),
    ("6100", "Utilities", "expense", "operating", "debit"),
    ("6200", "Salaries", "expense", "payroll", "debit"),
    ("6300", "Transport", "expense", "operating", "debit"),
    ("6400", "Marketing", "expense", "operating", "debit"),
    ("6500", "Office Supplies", "expense", "operating", "debit"),
    ("6600", "Software", "expense", "operating", "debit"),
    ("6700", "Bank Charges", "expense", "operating", "debit"),
    ("6800", "Depreciation", "expense", "operating", "debit"),
    ("6900", "Repairs", "expense", "operating", "debit"),
    ("7000", "Professional Fees", "expense", "operating", "debit"),
    ("7100", "Insurance", "expense", "operating", "debit"),
    ("7200", "Bad Debt", "expense", "operating", "debit"),
    ("7300", "Foreign Exchange Loss", "expense", "fx_loss", "debit"),
    ("7900", "Other Expenses", "expense", "operating", "debit"),
]


def convert_cents(amount_cents, rate_micro):
    """Convert signed cents by a micro rate, rounding half away from zero."""
    if amount_cents >= 0:
        return (amount_cents * rate_micro + 500000) // 1000000
    return -((-amount_cents * rate_micro + 500000) // 1000000)


def tax_on(amount_cents, rate_bps):
    return (amount_cents * rate_bps + 5000) // 10000


class FinanceService:
    def __init__(self, app):
        self.app = app
        self.db = app.db

    # ---------- shared helpers ----------
    def _require(self, ctx, role, scope):
        self.app.require(ctx, role, scope)

    def _body(self, body):
        if body is None:
            return {}
        if not isinstance(body, dict):
            raise ApiError(422, "request body must be an object")
        return body

    def _org(self, conn, ctx):
        row = conn.execute(
            "SELECT * FROM orgs WHERE id=?", (ctx["org_id"],)).fetchone()
        if not row:
            raise ApiError(404, "organisation not found")
        return dict(row)

    def _row(self, conn, table, ctx, row_id, label="record"):
        row = conn.execute(
            "SELECT * FROM %s WHERE org_id=? AND id=?" % table,
            (ctx["org_id"], row_id)).fetchone()
        if not row:
            raise ApiError(404, label + " not found")
        return dict(row)

    def _id(self, value, field):
        return clean_int(value, field, 1)

    def _query_id(self, query, field):
        raw = (query or {}).get(field, [""])[0]
        if raw == "" or raw is None:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ApiError(422, field + " must be a whole number")
        if value < 1:
            raise ApiError(422, field + " must be a whole number")
        return value

    def _opt_id(self, body, field):
        value = body.get(field)
        if value is None or value == "":
            return None
        return clean_int(value, field, 1)

    def _money(self, body, field, minimum=0, default=None):
        if field not in body or body.get(field) is None:
            if default is None:
                raise ApiError(422, field + " is required")
            return default
        return clean_int(body.get(field), field, minimum)

    def _signed_money(self, body, field):
        value = body.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value == 0:
            raise ApiError(422, field + " must be a nonzero whole number")
        if abs(value) > 10000000000:
            raise ApiError(422, field + " is too large")
        return value

    def _currency(self, value, default):
        code = clean_text(value or default, "currency", max_len=3).upper()
        if not re.match(r"^[A-Z]{3}$", code):
            raise ApiError(422, "currency must be a three letter code")
        return code

    def _enum(self, value, field, allowed, default=None):
        value = value if value is not None else default
        if value not in allowed:
            raise ApiError(422, field + " is not valid")
        return value

    def _date(self, body, field, default_today=False, required=False):
        value = clean_date(body.get(field), field, required=required)
        if value is None and default_today:
            return date.today().isoformat()
        return value

    def _query_date(self, query, field, default=None):
        raw = (query or {}).get(field, [None])[0]
        if not raw:
            return default
        return clean_date(raw, field, required=True)

    def _page(self, query):
        return self.app.pagination(query or {})

    def _list_response(self, query, rows, total):
        limit, offset = self._page(query)
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def _audit(self, conn, ctx, action, entity, entity_id, details=None):
        self.app.audit(conn, ctx["org_id"], ctx["user_id"], action,
                       entity, entity_id, details or {})

    def _next_no(self, conn, ctx, name, prefix, on_date=None):
        conn.execute(
            "INSERT OR IGNORE INTO fin_sequences(org_id,name,next_value) "
            "VALUES(?,?,1)", (ctx["org_id"], name))
        row = conn.execute(
            "SELECT next_value FROM fin_sequences WHERE org_id=? AND name=?",
            (ctx["org_id"], name)).fetchone()
        value = row[0]
        conn.execute(
            "UPDATE fin_sequences SET next_value=? WHERE org_id=? AND name=?",
            (value + 1, ctx["org_id"], name))
        year = (on_date or date.today().isoformat())[:4]
        return "%s%s%05d" % (prefix, year, value)

    def _ensure_chart(self, conn, ctx):
        org = self._org(conn, ctx)
        created = 0
        for code, name, kind, subtype, normal in DEFAULT_ACCOUNTS:
            cur = conn.execute(
                "INSERT OR IGNORE INTO fin_accounts"
                "(org_id,code,name,account_type,subtype,normal_balance,"
                "currency,is_system) VALUES(?,?,?,?,?,?,?,1)",
                (ctx["org_id"], code, name, kind, subtype, normal,
                 org["currency"]))
            created += cur.rowcount
        return created

    def _account_by_code(self, conn, ctx, code):
        self._ensure_chart(conn, ctx)
        row = conn.execute(
            "SELECT * FROM fin_accounts WHERE org_id=? AND code=?",
            (ctx["org_id"], code)).fetchone()
        if not row:
            raise ApiError(409, "system account " + code + " is missing")
        return dict(row)

    def _account(self, conn, ctx, account_id, types=None, posting=True):
        account = self._row(conn, "fin_accounts", ctx, account_id, "account")
        if not account["active"]:
            raise ApiError(409, "account is inactive")
        if posting and not account["allow_posting"]:
            raise ApiError(409, "account does not allow posting")
        if types and account["account_type"] not in types:
            raise ApiError(422, "account type is not valid for this entry")
        return account

    def _assert_open_date(self, conn, ctx, entry_date):
        row = conn.execute(
            "SELECT * FROM fin_periods WHERE org_id=? "
            "AND status IN ('locked','closed') "
            "AND ? BETWEEN starts_on AND ends_on ORDER BY id LIMIT 1",
            (ctx["org_id"], entry_date)).fetchone()
        if row:
            raise ApiError(409, "accounting period is locked")

    def _rate_for(self, conn, ctx, from_currency, to_currency, on_date,
                  supplied=None):
        if from_currency == to_currency:
            return 1000000
        if supplied is not None:
            return clean_int(supplied, "exchange_rate_micro", 1, 100000000000)
        row = conn.execute(
            "SELECT rate_micro FROM fin_currency_rates WHERE org_id=? "
            "AND from_currency=? AND to_currency=? AND effective_date<=? "
            "ORDER BY effective_date DESC, id DESC LIMIT 1",
            (ctx["org_id"], from_currency, to_currency, on_date)).fetchone()
        if row:
            return row[0]
        inverse = conn.execute(
            "SELECT rate_micro FROM fin_currency_rates WHERE org_id=? "
            "AND from_currency=? AND to_currency=? AND effective_date<=? "
            "ORDER BY effective_date DESC, id DESC LIMIT 1",
            (ctx["org_id"], to_currency, from_currency, on_date)).fetchone()
        if inverse:
            return (1000000000000 + inverse[0] // 2) // inverse[0]
        raise ApiError(422, "exchange rate is required for this currency")

    def _document_money(self, conn, ctx, body, amount, tax, on_date):
        org = self._org(conn, ctx)
        currency = self._currency(body.get("currency"), org["currency"])
        rate = self._rate_for(
            conn, ctx, currency, org["currency"], on_date,
            body.get("exchange_rate_micro"))
        return {
            "currency": currency,
            "exchange_rate_micro": rate,
            "base_amount_cents": convert_cents(amount, rate),
            "base_tax_cents": convert_cents(tax, rate),
            "base_total_cents": convert_cents(amount + tax, rate),
        }

    def _validate_party(self, conn, ctx, party_type, party_id):
        if party_type in ("supplier", "customer") and party_id:
            table = "suppliers" if party_type == "supplier" else "customers"
            self._row(conn, table, ctx, party_id, party_type)

    def _prepare_lines(self, conn, ctx, raw_lines):
        if not isinstance(raw_lines, list) or len(raw_lines) < 2:
            raise ApiError(422, "at least two journal lines are required")
        if len(raw_lines) > 200:
            raise ApiError(422, "too many journal lines")
        lines, debit, credit = [], 0, 0
        for raw in raw_lines:
            if not isinstance(raw, dict):
                raise ApiError(422, "journal lines must be objects")
            account_id = self._id(raw.get("account_id"), "account_id")
            self._account(conn, ctx, account_id)
            line_debit = self._money(raw, "debit_cents", 0, 0)
            line_credit = self._money(raw, "credit_cents", 0, 0)
            if (line_debit > 0) == (line_credit > 0):
                raise ApiError(
                    422, "each line needs exactly one of debit or credit")
            party_type = self._enum(
                raw.get("party_type") or "", "party_type",
                ("", "supplier", "customer", "employee", "other"))
            party_id = self._opt_id(raw, "party_id")
            self._validate_party(conn, ctx, party_type, party_id)
            tax_rate_id = self._opt_id(raw, "tax_rate_id")
            if tax_rate_id:
                self._row(conn, "fin_tax_rates", ctx, tax_rate_id, "tax rate")
            lines.append({
                "account_id": account_id,
                "debit_cents": line_debit,
                "credit_cents": line_credit,
                "memo": clean_text(raw.get("memo") or "", "memo",
                                   required=False, max_len=300),
                "cost_center": clean_text(
                    raw.get("cost_center") or "", "cost_center",
                    required=False, max_len=80),
                "party_type": party_type,
                "party_id": party_id,
                "tax_rate_id": tax_rate_id,
            })
            debit += line_debit
            credit += line_credit
        if debit != credit or debit == 0:
            raise ApiError(422, "journal debits must equal journal credits")
        return lines, debit

    def _insert_journal(self, conn, ctx, entry_date, memo, lines,
                        source_type="manual", source_id=None, post=True,
                        reversal_of_id=None):
        self._assert_open_date(conn, ctx, entry_date)
        total = sum(line["debit_cents"] for line in lines)
        entry_no = self._next_no(conn, ctx, "journal", "JE", entry_date)
        journal_id = conn.execute(
            "INSERT INTO fin_journals"
            "(org_id,entry_no,entry_date,memo,source_type,source_id,status,"
            "currency,total_debit_cents,total_credit_cents,reversal_of_id,"
            "created_by) VALUES(?,?,?,?,?,?,'draft',?,?,?,?,?)",
            (ctx["org_id"], entry_no, entry_date, memo, source_type,
             source_id, self._org(conn, ctx)["currency"], total, total,
             reversal_of_id, ctx["user_id"])).lastrowid
        for line in lines:
            conn.execute(
                "INSERT INTO fin_journal_lines"
                "(org_id,journal_id,account_id,debit_cents,credit_cents,memo,"
                "cost_center,party_type,party_id,tax_rate_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ctx["org_id"], journal_id, line["account_id"],
                 line["debit_cents"], line["credit_cents"],
                 line.get("memo", ""), line.get("cost_center", ""),
                 line.get("party_type", ""), line.get("party_id"),
                 line.get("tax_rate_id")))
        if post:
            conn.execute(
                "UPDATE fin_journals SET status='posted',posted_by=?,"
                "posted_at=CURRENT_TIMESTAMP,version=version+1 WHERE id=?",
                (ctx["user_id"], journal_id))
        return journal_id

    def _post_system_journal(self, conn, ctx, entry_date, memo, simple_lines,
                             source_type, source_id):
        """simple_lines holds account code or id, debit, credit, party."""
        lines = []
        for item in simple_lines:
            if item[1] == 0 and item[2] == 0:
                continue
            account = item[0]
            if isinstance(account, str):
                account = self._account_by_code(conn, ctx, account)["id"]
            lines.append({
                "account_id": account,
                "debit_cents": item[1],
                "credit_cents": item[2],
                "memo": item[3] if len(item) > 3 else "",
                "party_type": item[4] if len(item) > 4 else "",
                "party_id": item[5] if len(item) > 5 else None,
            })
        debit = sum(line["debit_cents"] for line in lines)
        credit = sum(line["credit_cents"] for line in lines)
        if debit != credit:
            raise ApiError(409, "system journal does not balance")
        if debit == 0:
            return None
        return self._insert_journal(
            conn, ctx, entry_date, memo, lines, source_type, source_id,
            post=True)

    def _journal_detail(self, conn, ctx, journal_id):
        journal = self._row(conn, "fin_journals", ctx, journal_id, "journal")
        journal["lines"] = [dict(r) for r in conn.execute(
            "SELECT l.*,a.code AS account_code,a.name AS account_name,"
            "a.account_type FROM fin_journal_lines l "
            "JOIN fin_accounts a ON a.id=l.account_id "
            "WHERE l.org_id=? AND l.journal_id=? ORDER BY l.id",
            (ctx["org_id"], journal_id)).fetchall()]
        return journal

    def _reverse_journal_conn(self, conn, ctx, journal, reversal_date, memo):
        if journal["status"] != "posted":
            raise ApiError(409, "only a posted journal can be reversed")
        if journal["reversal_of_id"]:
            raise ApiError(409, "a reversal journal cannot be reversed")
        original_lines = conn.execute(
            "SELECT * FROM fin_journal_lines WHERE journal_id=? ORDER BY id",
            (journal["id"],)).fetchall()
        lines = [{
            "account_id": r["account_id"],
            "debit_cents": r["credit_cents"],
            "credit_cents": r["debit_cents"],
            "memo": r["memo"],
            "cost_center": r["cost_center"],
            "party_type": r["party_type"],
            "party_id": r["party_id"],
            "tax_rate_id": r["tax_rate_id"],
        } for r in original_lines]
        reversal_id = self._insert_journal(
            conn, ctx, reversal_date,
            memo or ("Reversal of " + journal["entry_no"]), lines,
            "reversal", journal["id"], post=True,
            reversal_of_id=journal["id"])
        conn.execute(
            "UPDATE fin_journals SET status='reversed',reversed_by_id=?,"
            "version=version+1 WHERE id=?", (reversal_id, journal["id"]))
        return reversal_id

    # ---------- chart of accounts ----------
    def seed_accounts(self, ctx):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            created = self._ensure_chart(conn, ctx)
            total = conn.execute(
                "SELECT COUNT(*) FROM fin_accounts WHERE org_id=?",
                (ctx["org_id"],)).fetchone()[0]
            self._audit(conn, ctx, "finance.accounts_seeded", "fin_account",
                        None, {"created": created, "total": total})
        return {"created": created, "total": total}

    def list_accounts(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["a.org_id=?"], [ctx["org_id"]]
        kind = query.get("account_type", [""])[0]
        if kind:
            self._enum(kind, "account_type", ACCOUNT_TYPES)
            where.append("a.account_type=?")
            params.append(kind)
        search = query.get("q", [""])[0].strip()
        if search:
            where.append("(a.code LIKE ? OR a.name LIKE ?)")
            params += ["%" + search + "%", "%" + search + "%"]
        if query.get("active", [""])[0] in ("0", "1"):
            where.append("a.active=?")
            params.append(int(query["active"][0]))
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_accounts a WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT a.*,COALESCE(SUM(CASE WHEN j.status IN "
            "('posted','reversed') THEN l.debit_cents ELSE 0 END),0) "
            "AS debit_cents,COALESCE(SUM(CASE WHEN j.status IN "
            "('posted','reversed') THEN l.credit_cents ELSE 0 END),0) "
            "AS credit_cents FROM fin_accounts a "
            "LEFT JOIN fin_journal_lines l ON l.account_id=a.id "
            "LEFT JOIN fin_journals j ON j.id=l.journal_id "
            "WHERE " + clause + " GROUP BY a.id ORDER BY a.code "
            "LIMIT ? OFFSET ?", params + [limit, offset])
        for row in rows:
            net = row["debit_cents"] - row["credit_cents"]
            row["balance_cents"] = net if row["normal_balance"] == "debit" \
                else -net
        return self._list_response(query, rows, total)

    def create_account(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        code = clean_text(body.get("code"), "code", max_len=20)
        if not re.match(r"^[A-Za-z0-9.]+$", code):
            raise ApiError(422, "code may use letters numbers and dots")
        name = clean_text(body.get("name"), "name", max_len=160)
        kind = self._enum(body.get("account_type"), "account_type",
                          ACCOUNT_TYPES)
        normal = self._enum(body.get("normal_balance") or
                            DEFAULT_NORMAL[kind], "normal_balance",
                            ("debit", "credit"))
        subtype = clean_text(body.get("subtype") or "general", "subtype",
                             max_len=60)
        try:
            with self.db.tx() as conn:
                org = self._org(conn, ctx)
                parent_id = self._opt_id(body, "parent_id")
                if parent_id:
                    parent = self._account(conn, ctx, parent_id,
                                           posting=False)
                    if parent["account_type"] != kind:
                        raise ApiError(
                            422, "parent account must share the account type")
                account_id = conn.execute(
                    "INSERT INTO fin_accounts"
                    "(org_id,code,name,account_type,subtype,normal_balance,"
                    "parent_id,currency,description,allow_posting) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (ctx["org_id"], code, name, kind, subtype, normal,
                     parent_id,
                     self._currency(body.get("currency"), org["currency"]),
                     clean_text(body.get("description") or "", "description",
                                required=False, max_len=500),
                     0 if body.get("allow_posting") is False else 1)).lastrowid
                self._audit(conn, ctx, "finance.account_created",
                            "fin_account", account_id,
                            {"code": code, "account_type": kind})
                return self._row(conn, "fin_accounts", ctx, account_id,
                                 "account")
        except sqlite3.IntegrityError:
            raise ApiError(409, "account code already exists")

    def update_account(self, ctx, account_id, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            account = self._row(conn, "fin_accounts", ctx, account_id,
                                "account")
            if "version" in body and body["version"] != account["version"]:
                raise ApiError(409, "record changed since you loaded it")
            updates = {}
            if "name" in body:
                updates["name"] = clean_text(body["name"], "name",
                                             max_len=160)
            if "subtype" in body:
                if account["is_system"]:
                    raise ApiError(409, "system account subtype is fixed")
                updates["subtype"] = clean_text(body["subtype"], "subtype",
                                                max_len=60)
            if "description" in body:
                updates["description"] = clean_text(
                    body["description"] or "", "description",
                    required=False, max_len=500)
            if "active" in body:
                updates["active"] = 1 if body["active"] else 0
            if "allow_posting" in body:
                updates["allow_posting"] = 1 if body["allow_posting"] else 0
            if not updates:
                raise ApiError(422, "nothing to update")
            sets = ",".join(k + "=?" for k in updates)
            conn.execute(
                "UPDATE fin_accounts SET %s,version=version+1 "
                "WHERE org_id=? AND id=? AND version=?" % sets,
                list(updates.values()) +
                [ctx["org_id"], account_id, account["version"]])
            self._audit(conn, ctx, "finance.account_updated", "fin_account",
                        account_id, updates)
            return self._row(conn, "fin_accounts", ctx, account_id,
                             "account")

    def account_ledger(self, ctx, account_id, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        date_from = self._query_date(query, "from")
        date_to = self._query_date(query, "to")
        conn = self.db.connect()
        account = self._row(conn, "fin_accounts", ctx, account_id, "account")
        where = ["l.org_id=?", "l.account_id=?",
                 "j.status IN ('posted','reversed')"]
        params = [ctx["org_id"], account_id]
        if date_from:
            where.append("j.entry_date>=?")
            params.append(date_from)
        if date_to:
            where.append("j.entry_date<=?")
            params.append(date_to)
        clause = " AND ".join(where)
        opening = 0
        if date_from:
            row = conn.execute(
                "SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0) "
                "FROM fin_journal_lines l JOIN fin_journals j "
                "ON j.id=l.journal_id WHERE l.org_id=? AND l.account_id=? "
                "AND j.status IN ('posted','reversed') AND j.entry_date<?",
                (ctx["org_id"], account_id, date_from)).fetchone()
            opening = row[0]
        total = conn.execute(
            "SELECT COUNT(*) FROM fin_journal_lines l "
            "JOIN fin_journals j ON j.id=l.journal_id WHERE " + clause,
            params).fetchone()[0]
        rows = [dict(r) for r in conn.execute(
            "SELECT l.*,j.entry_no,j.entry_date,j.memo AS journal_memo,"
            "j.source_type,j.source_id,j.status AS journal_status "
            "FROM fin_journal_lines l JOIN fin_journals j "
            "ON j.id=l.journal_id WHERE " + clause +
            " ORDER BY j.entry_date,j.id,l.id LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()]
        running = opening
        # Running balance is exact only from the first page. Later pages
        # recompute the balance carried into the page.
        if offset:
            prior = conn.execute(
                "SELECT COALESCE(SUM(x.debit_cents-x.credit_cents),0) FROM "
                "(SELECT l.debit_cents,l.credit_cents FROM fin_journal_lines l "
                "JOIN fin_journals j ON j.id=l.journal_id WHERE " + clause +
                " ORDER BY j.entry_date,j.id,l.id LIMIT ?) x",
                params + [offset]).fetchone()
            running = opening + prior[0]
        for row in rows:
            running += row["debit_cents"] - row["credit_cents"]
            row["running_net_debit_cents"] = running
            row["running_balance_cents"] = running \
                if account["normal_balance"] == "debit" else -running
        return {"account": account, "opening_net_debit_cents": opening,
                "items": rows, "total": total, "limit": limit,
                "offset": offset}

    # ---------- accounting periods ----------
    def list_periods(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_periods WHERE org_id=?",
            (ctx["org_id"],))["c"]
        rows = self.db.query(
            "SELECT * FROM fin_periods WHERE org_id=? "
            "ORDER BY starts_on DESC,id DESC LIMIT ? OFFSET ?",
            (ctx["org_id"], limit, offset))
        return self._list_response(query, rows, total)

    def create_period(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        starts = self._date(body, "starts_on", required=True)
        ends = self._date(body, "ends_on", required=True)
        if ends < starts:
            raise ApiError(422, "period end must not precede period start")
        name = clean_text(body.get("name"), "name", max_len=120)
        try:
            with self.db.tx() as conn:
                overlap = conn.execute(
                    "SELECT id FROM fin_periods WHERE org_id=? "
                    "AND starts_on<=? AND ends_on>=? LIMIT 1",
                    (ctx["org_id"], ends, starts)).fetchone()
                if overlap:
                    raise ApiError(409, "period overlaps an existing period")
                period_id = conn.execute(
                    "INSERT INTO fin_periods(org_id,name,starts_on,ends_on) "
                    "VALUES(?,?,?,?)",
                    (ctx["org_id"], name, starts, ends)).lastrowid
                self._audit(conn, ctx, "finance.period_created",
                            "fin_period", period_id,
                            {"starts_on": starts, "ends_on": ends})
                return self._row(conn, "fin_periods", ctx, period_id,
                                 "period")
        except sqlite3.IntegrityError:
            raise ApiError(409, "period already exists")

    def generate_periods(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        year = clean_int(body.get("year"), "year", 2000, 2100)
        month_names = [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November",
            "December"]
        created, skipped = [], 0
        with self.db.tx() as conn:
            for month in range(1, 13):
                starts = date(year, month, 1)
                ends = date(year + (month == 12), month % 12 + 1, 1) \
                    - timedelta(days=1)
                overlap = conn.execute(
                    "SELECT id FROM fin_periods WHERE org_id=? "
                    "AND starts_on<=? AND ends_on>=? LIMIT 1",
                    (ctx["org_id"], ends.isoformat(),
                     starts.isoformat())).fetchone()
                if overlap:
                    skipped += 1
                    continue
                period_id = conn.execute(
                    "INSERT INTO fin_periods(org_id,name,starts_on,ends_on) "
                    "VALUES(?,?,?,?)",
                    (ctx["org_id"], "%s %d" % (month_names[month - 1], year),
                     starts.isoformat(), ends.isoformat())).lastrowid
                created.append(period_id)
            self._audit(conn, ctx, "finance.periods_generated",
                        "fin_period", None,
                        {"year": year, "created": len(created),
                         "skipped": skipped})
        return {"year": year, "created": len(created), "skipped": skipped,
                "period_ids": created}

    def lock_period(self, ctx, period_id):
        self._require(ctx, "admin", "write")
        with self.db.tx() as conn:
            period = self._row(conn, "fin_periods", ctx, period_id, "period")
            if period["status"] != "open":
                raise ApiError(409, "only an open period can be locked")
            drafts = conn.execute(
                "SELECT COUNT(*) FROM fin_journals WHERE org_id=? "
                "AND status='draft' AND entry_date BETWEEN ? AND ?",
                (ctx["org_id"], period["starts_on"],
                 period["ends_on"])).fetchone()[0]
            if drafts:
                raise ApiError(
                    409, "post or void draft journals before locking")
            conn.execute(
                "UPDATE fin_periods SET status='locked',locked_by=?,"
                "locked_at=CURRENT_TIMESTAMP,version=version+1 WHERE id=?",
                (ctx["user_id"], period_id))
            self._audit(conn, ctx, "finance.period_locked", "fin_period",
                        period_id, {"name": period["name"]})
            return self._row(conn, "fin_periods", ctx, period_id, "period")

    def unlock_period(self, ctx, period_id):
        self._require(ctx, "admin", "write")
        with self.db.tx() as conn:
            period = self._row(conn, "fin_periods", ctx, period_id, "period")
            if period["status"] == "closed":
                raise ApiError(409, "a closed period cannot be unlocked")
            if period["status"] != "locked":
                raise ApiError(409, "period is not locked")
            conn.execute(
                "UPDATE fin_periods SET status='open',locked_by=NULL,"
                "locked_at=NULL,version=version+1 WHERE id=?", (period_id,))
            self._audit(conn, ctx, "finance.period_unlocked", "fin_period",
                        period_id, {"name": period["name"]})
            return self._row(conn, "fin_periods", ctx, period_id, "period")

    def close_period(self, ctx, period_id, body=None):
        self._require(ctx, "admin", "write")
        body = self._body(body)
        close_books = body.get("close_income_expense", True)
        with self.db.tx() as conn:
            period = self._row(conn, "fin_periods", ctx, period_id, "period")
            if period["status"] == "closed":
                raise ApiError(409, "period is already closed")
            drafts = conn.execute(
                "SELECT COUNT(*) FROM fin_journals WHERE org_id=? "
                "AND status='draft' AND entry_date BETWEEN ? AND ?",
                (ctx["org_id"], period["starts_on"],
                 period["ends_on"])).fetchone()[0]
            if drafts:
                raise ApiError(
                    409, "post or void draft journals before closing")
            closing_id = None
            if close_books:
                rows = conn.execute(
                    "SELECT a.id,a.account_type,"
                    "COALESCE(SUM(l.debit_cents),0) AS debit,"
                    "COALESCE(SUM(l.credit_cents),0) AS credit "
                    "FROM fin_accounts a "
                    "LEFT JOIN fin_journal_lines l ON l.account_id=a.id "
                    "LEFT JOIN fin_journals j ON j.id=l.journal_id "
                    "AND j.status IN ('posted','reversed') "
                    "AND j.entry_date<=? "
                    "WHERE a.org_id=? AND a.account_type IN "
                    "('income','expense') GROUP BY a.id",
                    (period["ends_on"], ctx["org_id"])).fetchall()
                lines, net_income = [], 0
                for row in rows:
                    net_debit = row["debit"] - row["credit"]
                    if net_debit == 0:
                        continue
                    # Income normally carries a credit balance, expense a
                    # debit balance. Closing flips each balance to zero.
                    lines.append({
                        "account_id": row["id"],
                        "debit_cents": -net_debit if net_debit < 0 else 0,
                        "credit_cents": net_debit if net_debit > 0 else 0,
                        "memo": "Period close",
                    })
                    net_income -= net_debit
                if lines:
                    retained = self._account_by_code(conn, ctx, "3100")
                    if net_income > 0:
                        lines.append({
                            "account_id": retained["id"], "debit_cents": 0,
                            "credit_cents": net_income,
                            "memo": "Period close"})
                    elif net_income < 0:
                        lines.append({
                            "account_id": retained["id"],
                            "debit_cents": -net_income, "credit_cents": 0,
                            "memo": "Period close"})
                    # The closing entry belongs to this period even when
                    # the period was locked first, so reopen inside this
                    # transaction and close again before commit.
                    conn.execute(
                        "UPDATE fin_periods SET status='open' WHERE id=?",
                        (period_id,))
                    closing_id = self._insert_journal(
                        conn, ctx, period["ends_on"],
                        "Close " + period["name"], lines,
                        "period_close", period_id, post=True)
            conn.execute(
                "UPDATE fin_periods SET status='closed',closed_by=?,"
                "closed_at=CURRENT_TIMESTAMP,closing_journal_id=?,"
                "version=version+1 WHERE id=?",
                (ctx["user_id"], closing_id, period_id))
            self._audit(conn, ctx, "finance.period_closed", "fin_period",
                        period_id, {"closing_journal_id": closing_id})
            result = self._row(conn, "fin_periods", ctx, period_id, "period")
            result["closing_journal_id"] = closing_id
            return result

    # ---------- journals ----------
    def list_journals(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["org_id=?"], [ctx["org_id"]]
        status = query.get("status", [""])[0]
        if status:
            self._enum(status, "status",
                       ("draft", "posted", "reversed", "void"))
            where.append("status=?")
            params.append(status)
        source = query.get("source_type", [""])[0].strip()
        if source:
            where.append("source_type=?")
            params.append(source)
        date_from = self._query_date(query, "from")
        date_to = self._query_date(query, "to")
        if date_from:
            where.append("entry_date>=?")
            params.append(date_from)
        if date_to:
            where.append("entry_date<=?")
            params.append(date_to)
        search = query.get("q", [""])[0].strip()
        if search:
            where.append("(entry_no LIKE ? OR memo LIKE ?)")
            params += ["%" + search + "%", "%" + search + "%"]
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_journals WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT * FROM fin_journals WHERE " + clause +
            " ORDER BY entry_date DESC,id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def get_journal(self, ctx, journal_id):
        self._require(ctx, "viewer", "read")
        return self._journal_detail(self.db.connect(), ctx, journal_id)

    def create_journal(self, ctx, body):
        body = self._body(body)
        post = bool(body.get("post"))
        self._require(ctx, "manager" if post else "staff", "write")
        entry_date = self._date(body, "entry_date", default_today=True)
        memo = clean_text(body.get("memo") or "", "memo", required=False,
                          max_len=500)
        with self.db.tx() as conn:
            lines, total = self._prepare_lines(conn, ctx, body.get("lines"))
            journal_id = self._insert_journal(
                conn, ctx, entry_date, memo, lines, "manual", None,
                post=post)
            self._audit(
                conn, ctx,
                "finance.journal_posted" if post else
                "finance.journal_created",
                "fin_journal", journal_id, {"total_cents": total})
            return self._journal_detail(conn, ctx, journal_id)

    def update_journal(self, ctx, journal_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            journal = self._row(conn, "fin_journals", ctx, journal_id,
                                "journal")
            if journal["status"] != "draft":
                raise ApiError(409, "only a draft journal can be edited")
            if "version" in body and body["version"] != journal["version"]:
                raise ApiError(409, "record changed since you loaded it")
            entry_date = self._date(body, "entry_date") \
                or journal["entry_date"]
            memo = clean_text(body.get("memo", journal["memo"]), "memo",
                              required=False, max_len=500)
            self._assert_open_date(conn, ctx, entry_date)
            total = journal["total_debit_cents"]
            if "lines" in body:
                lines, total = self._prepare_lines(conn, ctx, body["lines"])
                conn.execute(
                    "DELETE FROM fin_journal_lines WHERE journal_id=?",
                    (journal_id,))
                for line in lines:
                    conn.execute(
                        "INSERT INTO fin_journal_lines"
                        "(org_id,journal_id,account_id,debit_cents,"
                        "credit_cents,memo,cost_center,party_type,party_id,"
                        "tax_rate_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (ctx["org_id"], journal_id, line["account_id"],
                         line["debit_cents"], line["credit_cents"],
                         line["memo"], line["cost_center"],
                         line["party_type"], line["party_id"],
                         line["tax_rate_id"]))
            conn.execute(
                "UPDATE fin_journals SET entry_date=?,memo=?,"
                "total_debit_cents=?,total_credit_cents=?,"
                "version=version+1 WHERE id=?",
                (entry_date, memo, total, total, journal_id))
            self._audit(conn, ctx, "finance.journal_updated",
                        "fin_journal", journal_id, {"total_cents": total})
            return self._journal_detail(conn, ctx, journal_id)

    def post_journal(self, ctx, journal_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            journal = self._row(conn, "fin_journals", ctx, journal_id,
                                "journal")
            if journal["status"] != "draft":
                raise ApiError(409, "only a draft journal can be posted")
            self._assert_open_date(conn, ctx, journal["entry_date"])
            totals = conn.execute(
                "SELECT COALESCE(SUM(debit_cents),0),"
                "COALESCE(SUM(credit_cents),0),COUNT(*) "
                "FROM fin_journal_lines WHERE journal_id=?",
                (journal_id,)).fetchone()
            if totals[2] < 2 or totals[0] != totals[1] or totals[0] == 0:
                raise ApiError(422, "journal debits must equal journal credits")
            inactive = conn.execute(
                "SELECT COUNT(*) FROM fin_journal_lines l "
                "JOIN fin_accounts a ON a.id=l.account_id "
                "WHERE l.journal_id=? AND (a.active=0 OR a.allow_posting=0)",
                (journal_id,)).fetchone()[0]
            if inactive:
                raise ApiError(409, "journal uses an inactive account")
            conn.execute(
                "UPDATE fin_journals SET status='posted',posted_by=?,"
                "posted_at=CURRENT_TIMESTAMP,total_debit_cents=?,"
                "total_credit_cents=?,version=version+1 WHERE id=?",
                (ctx["user_id"], totals[0], totals[1], journal_id))
            self._audit(conn, ctx, "finance.journal_posted", "fin_journal",
                        journal_id, {"total_cents": totals[0]})
            return self._journal_detail(conn, ctx, journal_id)

    def void_journal(self, ctx, journal_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            journal = self._row(conn, "fin_journals", ctx, journal_id,
                                "journal")
            if journal["status"] != "draft":
                raise ApiError(
                    409, "posted journals are corrected by reversal")
            conn.execute(
                "UPDATE fin_journals SET status='void',version=version+1 "
                "WHERE id=?", (journal_id,))
            self._audit(conn, ctx, "finance.journal_voided", "fin_journal",
                        journal_id, {})
            return self._journal_detail(conn, ctx, journal_id)

    def reverse_journal(self, ctx, journal_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        reversal_date = self._date(body, "reversal_date",
                                   default_today=True)
        memo = clean_text(body.get("memo") or "", "memo", required=False,
                          max_len=500)
        with self.db.tx() as conn:
            journal = self._row(conn, "fin_journals", ctx, journal_id,
                                "journal")
            reversal_id = self._reverse_journal_conn(
                conn, ctx, journal, reversal_date, memo)
            self._audit(conn, ctx, "finance.journal_reversed",
                        "fin_journal", journal_id,
                        {"reversal_journal_id": reversal_id})
            return self._journal_detail(conn, ctx, reversal_id)

    def opening_balances(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        entry_date = self._date(body, "entry_date", default_today=True)
        raw = body.get("lines")
        if not isinstance(raw, list) or not raw or len(raw) > 200:
            raise ApiError(422, "opening balance lines are required")
        with self.db.tx() as conn:
            lines, debit, credit = [], 0, 0
            for item in raw:
                if not isinstance(item, dict):
                    raise ApiError(422, "opening lines must be objects")
                account_id = self._id(item.get("account_id"), "account_id")
                account = self._account(conn, ctx, account_id)
                if account["code"] == "3900":
                    raise ApiError(
                        422, "opening equity is added automatically")
                line_debit = self._money(item, "debit_cents", 0, 0)
                line_credit = self._money(item, "credit_cents", 0, 0)
                if (line_debit > 0) == (line_credit > 0):
                    raise ApiError(
                        422,
                        "each line needs exactly one of debit or credit")
                lines.append({"account_id": account_id,
                              "debit_cents": line_debit,
                              "credit_cents": line_credit,
                              "memo": "Opening balance"})
                debit += line_debit
                credit += line_credit
            difference = debit - credit
            if difference:
                equity = self._account_by_code(conn, ctx, "3900")
                lines.append({
                    "account_id": equity["id"],
                    "debit_cents": -difference if difference < 0 else 0,
                    "credit_cents": difference if difference > 0 else 0,
                    "memo": "Opening balance offset"})
            journal_id = self._insert_journal(
                conn, ctx, entry_date,
                clean_text(body.get("memo") or "Opening balances", "memo",
                           max_len=500),
                lines, "opening_balance", None, post=True)
            self._audit(conn, ctx, "finance.opening_balances_posted",
                        "fin_journal", journal_id,
                        {"debit_cents": debit, "credit_cents": credit})
            return self._journal_detail(conn, ctx, journal_id)

    # ---------- expenses ----------
    def _expense_detail(self, conn, ctx, expense_id):
        expense = self._row(conn, "fin_expenses", ctx, expense_id, "expense")
        account = conn.execute(
            "SELECT code,name FROM fin_accounts WHERE id=?",
            (expense["account_id"],)).fetchone()
        expense["account_code"] = account[0] if account else ""
        expense["account_name"] = account[1] if account else ""
        return expense

    def list_expenses(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["org_id=?"], [ctx["org_id"]]
        status = query.get("status", [""])[0]
        if status:
            self._enum(status, "status",
                       ("draft", "submitted", "approved", "rejected",
                        "paid", "void"))
            where.append("status=?")
            params.append(status)
        date_from = self._query_date(query, "from")
        date_to = self._query_date(query, "to")
        if date_from:
            where.append("expense_date>=?")
            params.append(date_from)
        if date_to:
            where.append("expense_date<=?")
            params.append(date_to)
        search = query.get("q", [""])[0].strip()
        if search:
            where.append("(payee LIKE ? OR expense_no LIKE ? "
                         "OR description LIKE ?)")
            params += ["%" + search + "%"] * 3
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_expenses WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT * FROM fin_expenses WHERE " + clause +
            " ORDER BY expense_date DESC,id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def create_expense(self, ctx, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        account_id = self._id(body.get("account_id"), "account_id")
        amount = self._money(body, "amount_cents", 1)
        expense_date = self._date(body, "expense_date", default_today=True)
        with self.db.tx() as conn:
            self._account(conn, ctx, account_id, types=("expense",))
            tax_rate_id = self._opt_id(body, "tax_rate_id")
            if tax_rate_id:
                rate = self._row(conn, "fin_tax_rates", ctx, tax_rate_id,
                                 "tax rate")
                if rate["kind"] == "output":
                    raise ApiError(422, "tax rate is not an input tax rate")
                tax = self._money(body, "tax_cents", 0,
                                  tax_on(amount, rate["rate_bps"]))
            else:
                tax = self._money(body, "tax_cents", 0, 0)
            money = self._document_money(conn, ctx, body, amount, tax,
                                         expense_date)
            status = "submitted" if body.get("submit") else "draft"
            expense_no = self._next_no(conn, ctx, "expense", "EXP",
                                       expense_date)
            expense_id = conn.execute(
                "INSERT INTO fin_expenses"
                "(org_id,expense_no,payee,account_id,expense_date,"
                "description,reference,currency,exchange_rate_micro,"
                "amount_cents,tax_cents,total_cents,base_amount_cents,"
                "base_tax_cents,base_total_cents,tax_rate_id,status,"
                "created_by,submitted_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ctx["org_id"], expense_no,
                 clean_text(body.get("payee"), "payee", max_len=200),
                 account_id, expense_date,
                 clean_text(body.get("description") or "", "description",
                            required=False, max_len=500),
                 clean_text(body.get("reference") or "", "reference",
                            required=False, max_len=120),
                 money["currency"], money["exchange_rate_micro"], amount,
                 tax, amount + tax, money["base_amount_cents"],
                 money["base_tax_cents"], money["base_total_cents"],
                 tax_rate_id, status, ctx["user_id"],
                 ctx["user_id"] if status == "submitted" else None)).lastrowid
            self._audit(conn, ctx, "finance.expense_created", "fin_expense",
                        expense_id, {"total_cents": amount + tax,
                                     "status": status})
            return self._expense_detail(conn, ctx, expense_id)

    def get_expense(self, ctx, expense_id):
        self._require(ctx, "viewer", "read")
        return self._expense_detail(self.db.connect(), ctx, expense_id)

    def _expense_transition(self, ctx, expense_id, action, body=None):
        body = self._body(body)
        role = "staff" if action == "submit" else "manager"
        self._require(ctx, role, "write")
        with self.db.tx() as conn:
            expense = self._row(conn, "fin_expenses", ctx, expense_id,
                                "expense")
            status = expense["status"]
            if action == "submit":
                if status != "draft":
                    raise ApiError(409, "only a draft expense can be submitted")
                conn.execute(
                    "UPDATE fin_expenses SET status='submitted',"
                    "submitted_by=?,version=version+1 WHERE id=?",
                    (ctx["user_id"], expense_id))
            elif action == "approve":
                if status != "submitted":
                    raise ApiError(
                        409, "only a submitted expense can be approved")
                if expense["created_by"] == ctx["user_id"] and \
                        ctx["role"] not in ("owner", "admin"):
                    raise ApiError(
                        403, "the creator cannot approve this expense")
                # Approval recognises the expense and the amount owed.
                # Payment later only settles the accrual, so profit is
                # reported in the expense period, not the payment period.
                journal_id = self._post_system_journal(
                    conn, ctx, expense["expense_date"],
                    "Expense " + expense["expense_no"] + " " +
                    expense["payee"],
                    [(expense["account_id"],
                      expense["base_amount_cents"], 0,
                      expense["description"]),
                     ("1300", expense["base_tax_cents"], 0, "Input tax"),
                     ("2200", 0, expense["base_total_cents"],
                      expense["reference"])],
                    "expense", expense_id)
                conn.execute(
                    "UPDATE fin_expenses SET status='approved',"
                    "approved_by=?,approved_at=CURRENT_TIMESTAMP,"
                    "journal_id=?,version=version+1 WHERE id=?",
                    (ctx["user_id"], journal_id, expense_id))
            elif action == "reject":
                if status != "submitted":
                    raise ApiError(
                        409, "only a submitted expense can be rejected")
                reason = clean_text(body.get("reason"), "reason",
                                    max_len=500)
                conn.execute(
                    "UPDATE fin_expenses SET status='rejected',"
                    "rejection_reason=?,version=version+1 WHERE id=?",
                    (reason, expense_id))
            elif action == "pay":
                if status != "approved":
                    raise ApiError(
                        409, "only an approved expense can be paid")
                pay_date = self._date(body, "payment_date",
                                      default_today=True)
                bank_id = self._opt_id(body, "bank_account_id")
                if bank_id:
                    bank = self._row(conn, "fin_bank_accounts", ctx,
                                     bank_id, "bank account")
                    if not bank["active"]:
                        raise ApiError(409, "bank account is inactive")
                    if bank["currency"] != expense["currency"]:
                        raise ApiError(
                            422, "bank currency must match expense currency")
                    credit_account = bank["gl_account_id"]
                else:
                    credit_account = "1000"
                journal_id = self._post_system_journal(
                    conn, ctx, pay_date,
                    "Pay expense " + expense["expense_no"] + " " +
                    expense["payee"],
                    [("2200", expense["base_total_cents"], 0,
                      expense["reference"]),
                     (credit_account, 0, expense["base_total_cents"],
                      expense["reference"])],
                    "expense_payment", expense_id)
                conn.execute(
                    "UPDATE fin_expenses SET status='paid',"
                    "bank_account_id=?,payment_journal_id=?,"
                    "paid_at=CURRENT_TIMESTAMP,version=version+1 "
                    "WHERE id=?", (bank_id, journal_id, expense_id))
            elif action == "void":
                if status == "void":
                    raise ApiError(409, "expense is already void")
                if status in ("approved", "paid"):
                    reversal_date = self._date(
                        body, "reversal_date", default_today=True)
                    for field in ("payment_journal_id", "journal_id"):
                        if expense[field]:
                            journal = self._row(
                                conn, "fin_journals", ctx,
                                expense[field], "journal")
                            if journal["status"] == "posted":
                                self._reverse_journal_conn(
                                    conn, ctx, journal, reversal_date,
                                    "Void expense " +
                                    expense["expense_no"])
                conn.execute(
                    "UPDATE fin_expenses SET status='void',"
                    "version=version+1 WHERE id=?", (expense_id,))
            else:
                raise ApiError(404, "expense action not found")
            self._audit(conn, ctx, "finance.expense_" + action,
                        "fin_expense", expense_id, {"from_status": status})
            return self._expense_detail(conn, ctx, expense_id)

    def submit_expense(self, ctx, expense_id):
        return self._expense_transition(ctx, expense_id, "submit")

    def approve_expense(self, ctx, expense_id):
        return self._expense_transition(ctx, expense_id, "approve")

    def reject_expense(self, ctx, expense_id, body):
        return self._expense_transition(ctx, expense_id, "reject", body)

    def pay_expense(self, ctx, expense_id, body=None):
        return self._expense_transition(ctx, expense_id, "pay", body)

    def void_expense(self, ctx, expense_id, body=None):
        return self._expense_transition(ctx, expense_id, "void", body)

    # ---------- supplier bills ----------
    def _bill_detail(self, conn, ctx, bill_id):
        bill = self._row(conn, "fin_bills", ctx, bill_id, "bill")
        bill["lines"] = [dict(r) for r in conn.execute(
            "SELECT l.*,a.code AS account_code,a.name AS account_name "
            "FROM fin_bill_lines l JOIN fin_accounts a "
            "ON a.id=l.account_id WHERE l.org_id=? AND l.bill_id=? "
            "ORDER BY l.id", (ctx["org_id"], bill_id)).fetchall()]
        bill["allocations"] = [dict(r) for r in conn.execute(
            "SELECT a.*,p.payment_no,p.payment_date,p.reference "
            "FROM fin_payment_allocations a "
            "JOIN fin_supplier_payments p ON p.id=a.payment_id "
            "WHERE a.org_id=? AND a.bill_id=? ORDER BY a.id",
            (ctx["org_id"], bill_id)).fetchall()]
        supplier = conn.execute(
            "SELECT name FROM suppliers WHERE id=?",
            (bill["supplier_id"],)).fetchone()
        bill["supplier_name"] = supplier[0] if supplier else ""
        bill["balance_cents"] = bill["total_cents"] - bill["paid_cents"]
        bill["overdue"] = bool(
            bill["status"] in ("open", "partly_paid")
            and bill["due_date"] < date.today().isoformat())
        return bill

    def list_bills(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["b.org_id=?"], [ctx["org_id"]]
        status = query.get("status", [""])[0]
        if status == "overdue":
            where.append("b.status IN ('open','partly_paid') "
                         "AND b.due_date<?")
            params.append(date.today().isoformat())
        elif status:
            self._enum(status, "status",
                       ("draft", "open", "partly_paid", "paid", "void"))
            where.append("b.status=?")
            params.append(status)
        if query.get("supplier_id", [""])[0]:
            where.append("b.supplier_id=?")
            params.append(self._query_id(query, "supplier_id"))
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_bills b WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT b.*,s.name AS supplier_name,"
            "(b.total_cents-b.paid_cents) AS balance_cents "
            "FROM fin_bills b JOIN suppliers s ON s.id=b.supplier_id "
            "WHERE " + clause +
            " ORDER BY b.due_date,b.id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        today = date.today().isoformat()
        for row in rows:
            row["overdue"] = bool(
                row["status"] in ("open", "partly_paid")
                and row["due_date"] < today)
        return self._list_response(query, rows, total)

    def create_bill(self, ctx, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        supplier_id = self._id(body.get("supplier_id"), "supplier_id")
        issue_date = self._date(body, "issue_date", default_today=True)
        due_date = self._date(body, "due_date") or (
            date.fromisoformat(issue_date) + timedelta(days=30)).isoformat()
        if due_date < issue_date:
            raise ApiError(422, "due date must not precede issue date")
        bill_no = clean_text(body.get("bill_no"), "bill_no", max_len=80)
        raw_lines = body.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines \
                or len(raw_lines) > 200:
            raise ApiError(422, "bill lines are required")
        status = self._enum(body.get("status") or "open", "status",
                            ("draft", "open"))
        if status == "open":
            self._require(ctx, "manager", "write")
        try:
            with self.db.tx() as conn:
                self._row(conn, "suppliers", ctx, supplier_id, "supplier")
                purchase_order_id = self._opt_id(body, "purchase_order_id")
                if purchase_order_id:
                    order = self._row(conn, "purchase_orders", ctx,
                                      purchase_order_id, "purchase order")
                    if order["supplier_id"] != supplier_id:
                        raise ApiError(
                            422, "purchase order belongs to another supplier")
                    if status == "open" and self._existing_source_journal(
                            conn, ctx, "purchase_order",
                            purchase_order_id):
                        raise ApiError(
                            409,
                            "purchase order journal already recognises "
                            "this debt")
                lines, subtotal, tax_total = [], 0, 0
                for raw in raw_lines:
                    if not isinstance(raw, dict):
                        raise ApiError(422, "bill lines must be objects")
                    account_id = self._id(raw.get("account_id"),
                                          "account_id")
                    self._account(conn, ctx, account_id,
                                  types=("expense", "asset"))
                    amount = self._money(raw, "amount_cents", 1)
                    tax_rate_id = self._opt_id(raw, "tax_rate_id")
                    if tax_rate_id:
                        rate = self._row(conn, "fin_tax_rates", ctx,
                                         tax_rate_id, "tax rate")
                        if rate["kind"] == "output":
                            raise ApiError(
                                422, "tax rate is not an input tax rate")
                        tax = self._money(
                            raw, "tax_cents", 0,
                            tax_on(amount, rate["rate_bps"]))
                    else:
                        tax = self._money(raw, "tax_cents", 0, 0)
                    lines.append({
                        "account_id": account_id,
                        "description": clean_text(
                            raw.get("description"), "description",
                            max_len=300),
                        "amount_cents": amount,
                        "tax_rate_id": tax_rate_id,
                        "tax_cents": tax,
                        "cost_center": clean_text(
                            raw.get("cost_center") or "", "cost_center",
                            required=False, max_len=80),
                    })
                    subtotal += amount
                    tax_total += tax
                money = self._document_money(
                    conn, ctx, body, subtotal, tax_total, issue_date)
                bill_id = conn.execute(
                    "INSERT INTO fin_bills"
                    "(org_id,supplier_id,purchase_order_id,bill_no,"
                    "issue_date,due_date,currency,exchange_rate_micro,"
                    "subtotal_cents,tax_cents,total_cents,"
                    "base_subtotal_cents,base_tax_cents,base_total_cents,"
                    "status,notes,created_by,approved_by) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ctx["org_id"], supplier_id, purchase_order_id, bill_no,
                     issue_date, due_date, money["currency"],
                     money["exchange_rate_micro"], subtotal, tax_total,
                     subtotal + tax_total, money["base_amount_cents"],
                     money["base_tax_cents"], money["base_total_cents"],
                     status,
                     clean_text(body.get("notes") or "", "notes",
                                required=False, max_len=500),
                     ctx["user_id"],
                     ctx["user_id"] if status == "open" else None)).lastrowid
                for line in lines:
                    conn.execute(
                        "INSERT INTO fin_bill_lines"
                        "(org_id,bill_id,account_id,description,"
                        "amount_cents,tax_rate_id,tax_cents,cost_center) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (ctx["org_id"], bill_id, line["account_id"],
                         line["description"], line["amount_cents"],
                         line["tax_rate_id"], line["tax_cents"],
                         line["cost_center"]))
                if status == "open":
                    self._post_bill_journal(conn, ctx, bill_id)
                self._audit(conn, ctx, "finance.bill_created", "fin_bill",
                            bill_id, {"bill_no": bill_no,
                                      "total_cents": subtotal + tax_total,
                                      "status": status})
                return self._bill_detail(conn, ctx, bill_id)
        except sqlite3.IntegrityError:
            raise ApiError(409, "bill number already exists for this supplier")

    def _post_bill_journal(self, conn, ctx, bill_id):
        bill = self._row(conn, "fin_bills", ctx, bill_id, "bill")
        lines = conn.execute(
            "SELECT * FROM fin_bill_lines WHERE bill_id=? ORDER BY id",
            (bill_id,)).fetchall()
        rate = bill["exchange_rate_micro"]
        simple = []
        posted_base = 0
        for line in lines:
            base = convert_cents(line["amount_cents"], rate)
            posted_base += base
            simple.append((line["account_id"], base, 0,
                           line["description"], "supplier",
                           bill["supplier_id"]))
        # Rounding across lines can drift by a cent from the header base
        # subtotal. Put the drift on the first line so the ledger ties to
        # the document header exactly.
        drift = bill["base_subtotal_cents"] - posted_base
        if drift and simple:
            first = list(simple[0])
            first[1] += drift
            simple[0] = tuple(first)
        simple.append(("1300", bill["base_tax_cents"], 0, "Input tax"))
        simple.append(("2000", 0, bill["base_total_cents"],
                       "Bill " + bill["bill_no"], "supplier",
                       bill["supplier_id"]))
        journal_id = self._post_system_journal(
            conn, ctx, bill["issue_date"],
            "Supplier bill " + bill["bill_no"], simple, "bill", bill_id)
        conn.execute("UPDATE fin_bills SET journal_id=? WHERE id=?",
                     (journal_id, bill_id))
        return journal_id

    def get_bill(self, ctx, bill_id):
        self._require(ctx, "viewer", "read")
        return self._bill_detail(self.db.connect(), ctx, bill_id)

    def approve_bill(self, ctx, bill_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            bill = self._row(conn, "fin_bills", ctx, bill_id, "bill")
            if bill["status"] != "draft":
                raise ApiError(409, "only a draft bill can be approved")
            if bill["purchase_order_id"] and \
                    self._existing_source_journal(
                        conn, ctx, "purchase_order",
                        bill["purchase_order_id"]):
                raise ApiError(
                    409,
                    "purchase order journal already recognises this debt")
            self._post_bill_journal(conn, ctx, bill_id)
            conn.execute(
                "UPDATE fin_bills SET status='open',approved_by=?,"
                "version=version+1 WHERE id=?", (ctx["user_id"], bill_id))
            self._audit(conn, ctx, "finance.bill_approved", "fin_bill",
                        bill_id, {"bill_no": bill["bill_no"]})
            return self._bill_detail(conn, ctx, bill_id)

    def void_bill(self, ctx, bill_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            bill = self._row(conn, "fin_bills", ctx, bill_id, "bill")
            if bill["status"] == "void":
                raise ApiError(409, "bill is already void")
            if bill["paid_cents"]:
                raise ApiError(
                    409, "void bill payments before voiding the bill")
            if bill["journal_id"]:
                journal = self._row(conn, "fin_journals", ctx,
                                    bill["journal_id"], "journal")
                reversal_date = self._date(body, "reversal_date",
                                           default_today=True)
                self._reverse_journal_conn(
                    conn, ctx, journal, reversal_date,
                    "Void bill " + bill["bill_no"])
            conn.execute(
                "UPDATE fin_bills SET status='void',version=version+1 "
                "WHERE id=?", (bill_id,))
            self._audit(conn, ctx, "finance.bill_voided", "fin_bill",
                        bill_id, {"bill_no": bill["bill_no"]})
            return self._bill_detail(conn, ctx, bill_id)

    def _refresh_bill_status(self, conn, bill_id):
        bill = conn.execute("SELECT * FROM fin_bills WHERE id=?",
                            (bill_id,)).fetchone()
        if bill["status"] == "void":
            return
        if bill["paid_cents"] >= bill["total_cents"]:
            status = "paid"
        elif bill["paid_cents"] > 0:
            status = "partly_paid"
        else:
            status = "open"
        conn.execute(
            "UPDATE fin_bills SET status=?,version=version+1 WHERE id=?",
            (status, bill_id))

    def _payment_detail(self, conn, ctx, payment_id):
        payment = self._row(conn, "fin_supplier_payments", ctx, payment_id,
                            "supplier payment")
        payment["allocations"] = [dict(r) for r in conn.execute(
            "SELECT a.*,b.bill_no FROM fin_payment_allocations a "
            "JOIN fin_bills b ON b.id=a.bill_id "
            "WHERE a.org_id=? AND a.payment_id=? ORDER BY a.id",
            (ctx["org_id"], payment_id)).fetchall()]
        payment["unallocated_cents"] = payment["amount_cents"] \
            - payment["allocated_cents"]
        return payment

    def list_supplier_payments(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["org_id=?"], [ctx["org_id"]]
        if query.get("supplier_id", [""])[0]:
            where.append("supplier_id=?")
            params.append(self._query_id(query, "supplier_id"))
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_supplier_payments WHERE "
            + clause, params)["c"]
        rows = self.db.query(
            "SELECT *,(amount_cents-allocated_cents) AS unallocated_cents "
            "FROM fin_supplier_payments WHERE " + clause +
            " ORDER BY payment_date DESC,id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def create_supplier_payment(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        supplier_id = self._id(body.get("supplier_id"), "supplier_id")
        amount = self._money(body, "amount_cents", 1)
        payment_date = self._date(body, "payment_date", default_today=True)
        reference = clean_text(body.get("reference"), "reference",
                               max_len=120)
        allocations = body.get("allocations") or []
        if not isinstance(allocations, list) or len(allocations) > 100:
            raise ApiError(422, "allocations must be a list")
        try:
            with self.db.tx() as conn:
                self._row(conn, "suppliers", ctx, supplier_id, "supplier")
                bank_id = self._opt_id(body, "bank_account_id")
                credit_account = "1000"
                if bank_id:
                    bank = self._row(conn, "fin_bank_accounts", ctx,
                                     bank_id, "bank account")
                    if not bank["active"]:
                        raise ApiError(409, "bank account is inactive")
                    credit_account = bank["gl_account_id"]
                org = self._org(conn, ctx)
                currency = self._currency(body.get("currency"),
                                          org["currency"])
                if bank_id and bank["currency"] != currency:
                    raise ApiError(
                        422, "bank currency must match payment currency")
                rate = self._rate_for(
                    conn, ctx, currency, org["currency"], payment_date,
                    body.get("exchange_rate_micro"))
                base_amount = convert_cents(amount, rate)
                prepared, allocated = [], 0
                seen_bills = set()
                for raw in allocations:
                    if not isinstance(raw, dict):
                        raise ApiError(422, "allocations must be objects")
                    bill_id = self._id(raw.get("bill_id"), "bill_id")
                    if bill_id in seen_bills:
                        raise ApiError(
                            422, "a bill may appear once per payment")
                    seen_bills.add(bill_id)
                    alloc_amount = self._money(raw, "amount_cents", 1)
                    bill = self._row(conn, "fin_bills", ctx, bill_id,
                                     "bill")
                    if bill["supplier_id"] != supplier_id:
                        raise ApiError(
                            422, "bill belongs to another supplier")
                    if bill["currency"] != currency:
                        raise ApiError(
                            422, "payment currency must match bill currency")
                    if bill["status"] not in ("open", "partly_paid"):
                        raise ApiError(409, "bill is not open for payment")
                    balance = bill["total_cents"] - bill["paid_cents"]
                    if alloc_amount > balance:
                        raise ApiError(
                            409, "allocation exceeds the bill balance")
                    prepared.append((bill, alloc_amount))
                    allocated += alloc_amount
                if allocated > amount:
                    raise ApiError(
                        422, "allocations exceed the payment amount")
                payment_no = self._next_no(conn, ctx, "supplier_payment",
                                           "PAY", payment_date)
                payment_id = conn.execute(
                    "INSERT INTO fin_supplier_payments"
                    "(org_id,payment_no,supplier_id,bank_account_id,"
                    "payment_date,reference,currency,exchange_rate_micro,"
                    "amount_cents,allocated_cents,base_amount_cents,"
                    "created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ctx["org_id"], payment_no, supplier_id, bank_id,
                     payment_date, reference, currency, rate, amount,
                     allocated, base_amount, ctx["user_id"])).lastrowid
                simple = []
                payable_base = 0
                for bill, alloc_amount in prepared:
                    # Payable leaves the ledger at the rate it entered,
                    # so any movement since the bill date is exchange
                    # gain or loss, never a silent balance change.
                    alloc_base = convert_cents(
                        alloc_amount, bill["exchange_rate_micro"])
                    payable_base += alloc_base
                    simple.append(("2000", alloc_base, 0,
                                   "Bill " + bill["bill_no"], "supplier",
                                   supplier_id))
                    conn.execute(
                        "INSERT INTO fin_payment_allocations"
                        "(org_id,payment_id,bill_id,amount_cents,"
                        "base_amount_cents) VALUES(?,?,?,?,?)",
                        (ctx["org_id"], payment_id, bill["id"],
                         alloc_amount, alloc_base))
                    conn.execute(
                        "UPDATE fin_bills SET paid_cents=paid_cents+? "
                        "WHERE id=?", (alloc_amount, bill["id"]))
                    self._refresh_bill_status(conn, bill["id"])
                unallocated = amount - allocated
                advance_base = convert_cents(unallocated, rate)
                if unallocated:
                    simple.append(("1600", advance_base, 0,
                                   "Supplier advance", "supplier",
                                   supplier_id))
                difference = payable_base + advance_base - base_amount
                if difference > 0:
                    simple.append(("4300", 0, difference,
                                   "Exchange gain on payment"))
                elif difference < 0:
                    simple.append(("7300", -difference, 0,
                                   "Exchange loss on payment"))
                simple.append((credit_account, 0, base_amount, reference))
                journal_id = self._post_system_journal(
                    conn, ctx, payment_date,
                    "Supplier payment " + payment_no, simple,
                    "supplier_payment", payment_id)
                conn.execute(
                    "UPDATE fin_supplier_payments SET journal_id=? "
                    "WHERE id=?", (journal_id, payment_id))
                conn.execute(
                    "UPDATE fin_payment_allocations SET journal_id=? "
                    "WHERE payment_id=?", (journal_id, payment_id))
                self._audit(conn, ctx, "finance.supplier_payment_created",
                            "fin_supplier_payment", payment_id,
                            {"amount_cents": amount,
                             "allocated_cents": allocated})
                return self._payment_detail(conn, ctx, payment_id)
        except sqlite3.IntegrityError:
            raise ApiError(409, "payment reference already used")

    def pay_bill(self, ctx, bill_id, body):
        body = self._body(body)
        conn = self.db.connect()
        bill = self._row(conn, "fin_bills", ctx, bill_id, "bill")
        amount = self._money(body, "amount_cents", 1)
        payment = self.create_supplier_payment(ctx, {
            "supplier_id": bill["supplier_id"],
            "bank_account_id": body.get("bank_account_id"),
            "payment_date": body.get("payment_date"),
            "reference": body.get("reference"),
            "currency": bill["currency"],
            "exchange_rate_micro": body.get("exchange_rate_micro"),
            "amount_cents": amount,
            "allocations": [{"bill_id": bill_id, "amount_cents": amount}],
        })
        result = self.get_bill(ctx, bill_id)
        result["payment"] = payment
        return result

    def allocate_supplier_payment(self, ctx, payment_id, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        bill_id = self._id(body.get("bill_id"), "bill_id")
        amount = self._money(body, "amount_cents", 1)
        alloc_date = self._date(body, "allocation_date", default_today=True)
        with self.db.tx() as conn:
            payment = self._row(conn, "fin_supplier_payments", ctx,
                                payment_id, "supplier payment")
            if payment["status"] != "recorded":
                raise ApiError(409, "payment is void")
            if amount > payment["amount_cents"] - payment["allocated_cents"]:
                raise ApiError(409, "allocation exceeds the unallocated amount")
            bill = self._row(conn, "fin_bills", ctx, bill_id, "bill")
            if bill["supplier_id"] != payment["supplier_id"]:
                raise ApiError(422, "bill belongs to another supplier")
            if bill["currency"] != payment["currency"]:
                raise ApiError(422, "payment currency must match bill currency")
            if bill["status"] not in ("open", "partly_paid"):
                raise ApiError(409, "bill is not open for payment")
            if amount > bill["total_cents"] - bill["paid_cents"]:
                raise ApiError(409, "allocation exceeds the bill balance")
            payable_base = convert_cents(amount,
                                         bill["exchange_rate_micro"])
            advance_base = convert_cents(amount,
                                         payment["exchange_rate_micro"])
            simple = [("2000", payable_base, 0, "Bill " + bill["bill_no"],
                       "supplier", payment["supplier_id"]),
                      ("1600", 0, advance_base, "Supplier advance applied",
                       "supplier", payment["supplier_id"])]
            difference = payable_base - advance_base
            if difference > 0:
                simple.append(("4300", 0, difference, "Exchange gain"))
            elif difference < 0:
                simple.append(("7300", -difference, 0, "Exchange loss"))
            journal_id = self._post_system_journal(
                conn, ctx, alloc_date,
                "Allocate payment " + payment["payment_no"], simple,
                "payment_allocation", payment_id)
            conn.execute(
                "INSERT INTO fin_payment_allocations"
                "(org_id,payment_id,bill_id,amount_cents,base_amount_cents,"
                "journal_id) VALUES(?,?,?,?,?,?)",
                (ctx["org_id"], payment_id, bill_id, amount, payable_base,
                 journal_id))
            conn.execute(
                "UPDATE fin_supplier_payments SET "
                "allocated_cents=allocated_cents+?,version=version+1 "
                "WHERE id=?", (amount, payment_id))
            conn.execute(
                "UPDATE fin_bills SET paid_cents=paid_cents+? WHERE id=?",
                (amount, bill_id))
            self._refresh_bill_status(conn, bill_id)
            self._audit(conn, ctx, "finance.supplier_payment_allocated",
                        "fin_supplier_payment", payment_id,
                        {"bill_id": bill_id, "amount_cents": amount})
            return self._payment_detail(conn, ctx, payment_id)

    def void_supplier_payment(self, ctx, payment_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        reversal_date = self._date(body, "reversal_date",
                                   default_today=True)
        with self.db.tx() as conn:
            payment = self._row(conn, "fin_supplier_payments", ctx,
                                payment_id, "supplier payment")
            if payment["status"] != "recorded":
                raise ApiError(409, "payment is already void")
            allocations = conn.execute(
                "SELECT * FROM fin_payment_allocations WHERE payment_id=? "
                "AND status='active'", (payment_id,)).fetchall()
            journal_ids = []
            if payment["journal_id"]:
                journal_ids.append(payment["journal_id"])
            for alloc in allocations:
                if alloc["journal_id"] and \
                        alloc["journal_id"] not in journal_ids:
                    journal_ids.append(alloc["journal_id"])
            for journal_id in journal_ids:
                journal = self._row(conn, "fin_journals", ctx, journal_id,
                                    "journal")
                if journal["status"] == "posted":
                    self._reverse_journal_conn(
                        conn, ctx, journal, reversal_date,
                        "Void payment " + payment["payment_no"])
            for alloc in allocations:
                conn.execute(
                    "UPDATE fin_bills SET paid_cents=paid_cents-? "
                    "WHERE id=?", (alloc["amount_cents"], alloc["bill_id"]))
                self._refresh_bill_status(conn, alloc["bill_id"])
            conn.execute(
                "UPDATE fin_payment_allocations SET status='void' "
                "WHERE payment_id=?", (payment_id,))
            conn.execute(
                "UPDATE fin_supplier_payments SET status='void',"
                "allocated_cents=0,version=version+1 WHERE id=?",
                (payment_id,))
            self._audit(conn, ctx, "finance.supplier_payment_voided",
                        "fin_supplier_payment", payment_id, {})
            return self._payment_detail(conn, ctx, payment_id)

    # ---------- customer credit notes ----------
    def _credit_detail(self, conn, ctx, credit_id):
        credit = self._row(conn, "fin_credit_notes", ctx, credit_id,
                           "credit note")
        credit["applications"] = [dict(r) for r in conn.execute(
            "SELECT * FROM fin_credit_applications WHERE org_id=? "
            "AND credit_note_id=? ORDER BY id",
            (ctx["org_id"], credit_id)).fetchall()]
        credit["unapplied_cents"] = credit["total_cents"] \
            - credit["applied_cents"]
        customer = conn.execute(
            "SELECT name FROM customers WHERE id=?",
            (credit["customer_id"],)).fetchone()
        credit["customer_name"] = customer[0] if customer else ""
        return credit

    def list_credit_notes(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["org_id=?"], [ctx["org_id"]]
        status = query.get("status", [""])[0]
        if status:
            self._enum(status, "status",
                       ("draft", "issued", "partly_applied", "applied",
                        "void"))
            where.append("status=?")
            params.append(status)
        if query.get("customer_id", [""])[0]:
            where.append("customer_id=?")
            params.append(self._query_id(query, "customer_id"))
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_credit_notes WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT *,(total_cents-applied_cents) AS unapplied_cents "
            "FROM fin_credit_notes WHERE " + clause +
            " ORDER BY issue_date DESC,id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def create_credit_note(self, ctx, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        customer_id = self._id(body.get("customer_id"), "customer_id")
        amount = self._money(body, "amount_cents", 1)
        tax = self._money(body, "tax_cents", 0, 0)
        issue_date = self._date(body, "issue_date", default_today=True)
        reason = clean_text(body.get("reason"), "reason", max_len=500)
        with self.db.tx() as conn:
            self._row(conn, "customers", ctx, customer_id, "customer")
            sales_order_id = self._opt_id(body, "sales_order_id")
            if sales_order_id:
                order = self._row(conn, "sales_orders", ctx, sales_order_id,
                                  "sales order")
                if order["customer_id"] not in (None, customer_id):
                    raise ApiError(
                        422, "sales order belongs to another customer")
            credit_no = self._next_no(conn, ctx, "credit_note", "CN",
                                      issue_date)
            credit_id = conn.execute(
                "INSERT INTO fin_credit_notes"
                "(org_id,credit_no,customer_id,sales_order_id,issue_date,"
                "reason,amount_cents,tax_cents,total_cents,created_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ctx["org_id"], credit_no, customer_id, sales_order_id,
                 issue_date, reason, amount, tax, amount + tax,
                 ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "finance.credit_note_created",
                        "fin_credit_note", credit_id,
                        {"total_cents": amount + tax})
            return self._credit_detail(conn, ctx, credit_id)

    def get_credit_note(self, ctx, credit_id):
        self._require(ctx, "viewer", "read")
        return self._credit_detail(self.db.connect(), ctx, credit_id)

    def issue_credit_note(self, ctx, credit_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            credit = self._row(conn, "fin_credit_notes", ctx, credit_id,
                               "credit note")
            if credit["status"] != "draft":
                raise ApiError(409, "only a draft credit note can be issued")
            journal_id = self._post_system_journal(
                conn, ctx, credit["issue_date"],
                "Credit note " + credit["credit_no"] + " " +
                credit["reason"],
                [("4200", credit["amount_cents"], 0, credit["reason"],
                  "customer", credit["customer_id"]),
                 ("2100", credit["tax_cents"], 0, "Output tax reversed"),
                 ("1100", 0, credit["total_cents"],
                  "Credit note " + credit["credit_no"], "customer",
                  credit["customer_id"])],
                "credit_note", credit_id)
            conn.execute(
                "UPDATE fin_credit_notes SET status='issued',journal_id=?,"
                "issued_by=?,version=version+1 WHERE id=?",
                (journal_id, ctx["user_id"], credit_id))
            self._audit(conn, ctx, "finance.credit_note_issued",
                        "fin_credit_note", credit_id,
                        {"total_cents": credit["total_cents"]})
            return self._credit_detail(conn, ctx, credit_id)

    def _order_outstanding(self, conn, ctx, order):
        applied = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) "
            "FROM fin_credit_applications WHERE org_id=? "
            "AND sales_order_id=? AND status='active'",
            (ctx["org_id"], order["id"])).fetchone()[0]
        return order["total_cents"] - order["paid_cents"] - applied

    def apply_credit_note(self, ctx, credit_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        sales_order_id = self._id(body.get("sales_order_id"),
                                  "sales_order_id")
        amount = self._money(body, "amount_cents", 1)
        with self.db.tx() as conn:
            credit = self._row(conn, "fin_credit_notes", ctx, credit_id,
                               "credit note")
            if credit["status"] not in ("issued", "partly_applied"):
                raise ApiError(409, "credit note is not available to apply")
            if amount > credit["total_cents"] - credit["applied_cents"]:
                raise ApiError(409, "amount exceeds the unapplied credit")
            order = self._row(conn, "sales_orders", ctx, sales_order_id,
                              "sales order")
            if order["status"] == "cancelled":
                raise ApiError(409, "cancelled order cannot take credit")
            if order["customer_id"] not in (None, credit["customer_id"]):
                raise ApiError(422, "sales order belongs to another customer")
            if amount > self._order_outstanding(conn, ctx, order):
                raise ApiError(409, "amount exceeds the order balance")
            application_id = conn.execute(
                "INSERT INTO fin_credit_applications"
                "(org_id,credit_note_id,sales_order_id,amount_cents,"
                "created_by) VALUES(?,?,?,?,?)",
                (ctx["org_id"], credit_id, sales_order_id, amount,
                 ctx["user_id"])).lastrowid
            applied = credit["applied_cents"] + amount
            status = "applied" if applied >= credit["total_cents"] \
                else "partly_applied"
            conn.execute(
                "UPDATE fin_credit_notes SET applied_cents=?,status=?,"
                "version=version+1 WHERE id=?",
                (applied, status, credit_id))
            self._audit(conn, ctx, "finance.credit_note_applied",
                        "fin_credit_note", credit_id,
                        {"sales_order_id": sales_order_id,
                         "amount_cents": amount,
                         "application_id": application_id})
            return self._credit_detail(conn, ctx, credit_id)

    def unapply_credit_note(self, ctx, credit_id, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        application_id = self._id(body.get("application_id"),
                                  "application_id")
        with self.db.tx() as conn:
            credit = self._row(conn, "fin_credit_notes", ctx, credit_id,
                               "credit note")
            application = conn.execute(
                "SELECT * FROM fin_credit_applications WHERE org_id=? "
                "AND id=? AND credit_note_id=?",
                (ctx["org_id"], application_id, credit_id)).fetchone()
            if not application:
                raise ApiError(404, "credit application not found")
            if application["status"] != "active":
                raise ApiError(409, "credit application is already void")
            conn.execute(
                "UPDATE fin_credit_applications SET status='void' "
                "WHERE id=?", (application_id,))
            applied = credit["applied_cents"] - application["amount_cents"]
            status = "issued" if applied == 0 else "partly_applied"
            conn.execute(
                "UPDATE fin_credit_notes SET applied_cents=?,status=?,"
                "version=version+1 WHERE id=?",
                (applied, status, credit_id))
            self._audit(conn, ctx, "finance.credit_note_unapplied",
                        "fin_credit_note", credit_id,
                        {"application_id": application_id})
            return self._credit_detail(conn, ctx, credit_id)

    def void_credit_note(self, ctx, credit_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            credit = self._row(conn, "fin_credit_notes", ctx, credit_id,
                               "credit note")
            if credit["status"] == "void":
                raise ApiError(409, "credit note is already void")
            if credit["applied_cents"]:
                raise ApiError(
                    409, "unapply credit before voiding the credit note")
            if credit["journal_id"]:
                journal = self._row(conn, "fin_journals", ctx,
                                    credit["journal_id"], "journal")
                reversal_date = self._date(body, "reversal_date",
                                           default_today=True)
                self._reverse_journal_conn(
                    conn, ctx, journal, reversal_date,
                    "Void credit note " + credit["credit_no"])
            conn.execute(
                "UPDATE fin_credit_notes SET status='void',"
                "version=version+1 WHERE id=?", (credit_id,))
            self._audit(conn, ctx, "finance.credit_note_voided",
                        "fin_credit_note", credit_id, {})
            return self._credit_detail(conn, ctx, credit_id)

    # ---------- bank accounts and reconciliation ----------
    def _bank_detail(self, conn, ctx, bank_id):
        bank = self._row(conn, "fin_bank_accounts", ctx, bank_id,
                         "bank account")
        account = conn.execute(
            "SELECT code,name FROM fin_accounts WHERE id=?",
            (bank["gl_account_id"],)).fetchone()
        bank["gl_account_code"] = account[0] if account else ""
        bank["gl_account_name"] = account[1] if account else ""
        balance = conn.execute(
            "SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0) "
            "FROM fin_journal_lines l JOIN fin_journals j "
            "ON j.id=l.journal_id WHERE l.org_id=? AND l.account_id=? "
            "AND j.status IN ('posted','reversed')",
            (ctx["org_id"], bank["gl_account_id"])).fetchone()[0]
        bank["book_balance_cents"] = balance
        counts = conn.execute(
            "SELECT status,COUNT(*) FROM fin_bank_transactions "
            "WHERE org_id=? AND bank_account_id=? GROUP BY status",
            (ctx["org_id"], bank_id)).fetchall()
        bank["transaction_counts"] = {r[0]: r[1] for r in counts}
        return bank

    def list_bank_accounts(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_bank_accounts WHERE org_id=?",
            (ctx["org_id"],))["c"]
        rows = self.db.query(
            "SELECT * FROM fin_bank_accounts WHERE org_id=? "
            "ORDER BY name LIMIT ? OFFSET ?",
            (ctx["org_id"], limit, offset))
        conn = self.db.connect()
        rows = [self._bank_detail(conn, ctx, row["id"]) for row in rows]
        return self._list_response(query, rows, total)

    def create_bank_account(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        name = clean_text(body.get("name"), "name", max_len=160)
        last4 = clean_text(body.get("account_last4") or "",
                           "account_last4", required=False, max_len=4)
        if last4 and not last4.isdigit():
            raise ApiError(422, "account_last4 must be digits")
        opening = body.get("opening_balance_cents", 0)
        if isinstance(opening, bool) or not isinstance(opening, int):
            raise ApiError(422, "opening_balance_cents must be a whole number")
        try:
            with self.db.tx() as conn:
                org = self._org(conn, ctx)
                currency = self._currency(body.get("currency"),
                                          org["currency"])
                gl_account_id = self._opt_id(body, "gl_account_id")
                if gl_account_id:
                    account = self._account(conn, ctx, gl_account_id,
                                            types=("asset",))
                else:
                    code = clean_text(
                        body.get("gl_account_code") or "1010",
                        "gl_account_code", max_len=20)
                    account = self._account_by_code(conn, ctx, code)
                    gl_account_id = account["id"]
                if account["currency"] != currency:
                    raise ApiError(
                        422, "bank currency must match the ledger account")
                bank_id = conn.execute(
                    "INSERT INTO fin_bank_accounts"
                    "(org_id,name,bank_name,account_last4,currency,"
                    "gl_account_id,opening_balance_cents) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (ctx["org_id"], name,
                     clean_text(body.get("bank_name") or "", "bank_name",
                                required=False, max_len=160),
                     last4, currency, gl_account_id, opening)).lastrowid
                self._audit(conn, ctx, "finance.bank_account_created",
                            "fin_bank_account", bank_id, {"name": name})
                return self._bank_detail(conn, ctx, bank_id)
        except sqlite3.IntegrityError:
            raise ApiError(
                409, "bank account name or ledger account already exists")

    def get_bank_account(self, ctx, bank_id):
        self._require(ctx, "viewer", "read")
        return self._bank_detail(self.db.connect(), ctx, bank_id)

    def _txn_base_amount(self, conn, ctx, bank, amount, txn_date, body):
        org = self._org(conn, ctx)
        if bank["currency"] == org["currency"]:
            return amount
        if body.get("base_amount_cents") is not None:
            base = body["base_amount_cents"]
            if isinstance(base, bool) or not isinstance(base, int) \
                    or base == 0 or (base > 0) != (amount > 0):
                raise ApiError(422, "base_amount_cents is not valid")
            return base
        rate = self._rate_for(conn, ctx, bank["currency"],
                              org["currency"], txn_date,
                              body.get("exchange_rate_micro"))
        return convert_cents(amount, rate)

    def _insert_bank_txn(self, conn, ctx, bank, raw):
        if not isinstance(raw, dict):
            raise ApiError(422, "transactions must be objects")
        txn_date = self._date(raw, "txn_date", required=True)
        description = clean_text(raw.get("description"), "description",
                                 max_len=500)
        reference = clean_text(raw.get("reference") or "", "reference",
                               required=False, max_len=160)
        amount = self._signed_money(raw, "amount_cents")
        base = self._txn_base_amount(conn, ctx, bank, amount, txn_date, raw)
        balance_after = raw.get("balance_after_cents")
        if balance_after is not None and (
                isinstance(balance_after, bool)
                or not isinstance(balance_after, int)):
            raise ApiError(422, "balance_after_cents must be a whole number")
        digest_source = "|".join([
            str(bank["id"]), txn_date, description.lower(), reference,
            str(amount)])
        import_hash = hashlib.sha256(digest_source.encode()).hexdigest()
        cur = conn.execute(
            "INSERT OR IGNORE INTO fin_bank_transactions"
            "(org_id,bank_account_id,txn_date,description,reference,"
            "amount_cents,base_amount_cents,balance_after_cents,import_hash) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (ctx["org_id"], bank["id"], txn_date, description, reference,
             amount, base, balance_after, import_hash))
        return cur.lastrowid if cur.rowcount else None

    def create_bank_transaction(self, ctx, bank_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            bank = self._row(conn, "fin_bank_accounts", ctx, bank_id,
                             "bank account")
            txn_id = self._insert_bank_txn(conn, ctx, bank, body)
            if txn_id is None:
                raise ApiError(409, "bank transaction already imported")
            self._audit(conn, ctx, "finance.bank_transaction_created",
                        "fin_bank_transaction", txn_id,
                        {"bank_account_id": bank_id})
            return self._row(conn, "fin_bank_transactions", ctx, txn_id,
                             "bank transaction")

    def import_bank_transactions(self, ctx, bank_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        raw_list = body.get("transactions")
        if not isinstance(raw_list, list) or not raw_list \
                or len(raw_list) > 500:
            raise ApiError(422, "transactions list is required")
        with self.db.tx() as conn:
            bank = self._row(conn, "fin_bank_accounts", ctx, bank_id,
                             "bank account")
            created, skipped = [], 0
            for raw in raw_list:
                txn_id = self._insert_bank_txn(conn, ctx, bank, raw)
                if txn_id is None:
                    skipped += 1
                else:
                    created.append(txn_id)
            self._audit(conn, ctx, "finance.bank_transactions_imported",
                        "fin_bank_account", bank_id,
                        {"created": len(created), "skipped": skipped})
            return {"bank_account_id": bank_id, "created": len(created),
                    "skipped": skipped, "transaction_ids": created}

    def list_bank_transactions(self, ctx, bank_id, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        conn = self.db.connect()
        self._row(conn, "fin_bank_accounts", ctx, bank_id, "bank account")
        where = ["org_id=?", "bank_account_id=?"]
        params = [ctx["org_id"], bank_id]
        status = query.get("status", [""])[0]
        if status:
            self._enum(status, "status",
                       ("unreconciled", "matched", "reconciled", "ignored"))
            where.append("status=?")
            params.append(status)
        date_from = self._query_date(query, "from")
        date_to = self._query_date(query, "to")
        if date_from:
            where.append("txn_date>=?")
            params.append(date_from)
        if date_to:
            where.append("txn_date<=?")
            params.append(date_to)
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_bank_transactions WHERE "
            + clause, params)["c"]
        rows = self.db.query(
            "SELECT * FROM fin_bank_transactions WHERE " + clause +
            " ORDER BY txn_date DESC,id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def _match_candidates(self, conn, ctx, txn, window_days):
        bank = self._row(conn, "fin_bank_accounts", ctx,
                         txn["bank_account_id"], "bank account")
        start = (date.fromisoformat(txn["txn_date"])
                 - timedelta(days=window_days)).isoformat()
        end = (date.fromisoformat(txn["txn_date"])
               + timedelta(days=window_days)).isoformat()
        rows = conn.execute(
            "SELECT l.*,j.entry_no,j.entry_date,j.memo AS journal_memo "
            "FROM fin_journal_lines l JOIN fin_journals j "
            "ON j.id=l.journal_id WHERE l.org_id=? AND l.account_id=? "
            "AND j.status IN ('posted','reversed') "
            "AND (l.debit_cents-l.credit_cents)=? "
            "AND j.entry_date BETWEEN ? AND ? "
            "AND NOT EXISTS (SELECT 1 FROM fin_bank_transactions t "
            "WHERE t.matched_journal_line_id=l.id) "
            "ORDER BY j.entry_date,l.id",
            (ctx["org_id"], bank["gl_account_id"],
             txn["base_amount_cents"], start, end)).fetchall()
        candidates = []
        for row in rows:
            item = dict(row)
            days = abs((date.fromisoformat(item["entry_date"])
                        - date.fromisoformat(txn["txn_date"])).days)
            score = 100 - days * 5
            reference = txn["reference"].strip().lower()
            if reference and reference in (
                    item["journal_memo"] + " " + item["memo"]).lower():
                score += 20
            item["date_distance_days"] = days
            item["score"] = score
            candidates.append(item)
        candidates.sort(key=lambda x: (-x["score"], x["id"]))
        return candidates

    def bank_match_suggestions(self, ctx, txn_id, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        try:
            window = int(query.get("window_days", ["7"])[0])
        except ValueError:
            raise ApiError(422, "window_days must be a number")
        if window < 0 or window > 90:
            raise ApiError(422, "window_days is out of range")
        conn = self.db.connect()
        txn = self._row(conn, "fin_bank_transactions", ctx, txn_id,
                        "bank transaction")
        return {"transaction": txn,
                "items": self._match_candidates(conn, ctx, txn, window)}

    def match_bank_transaction(self, ctx, txn_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        line_id = self._id(body.get("journal_line_id"), "journal_line_id")
        with self.db.tx() as conn:
            txn = self._row(conn, "fin_bank_transactions", ctx, txn_id,
                            "bank transaction")
            if txn["status"] not in ("unreconciled",):
                raise ApiError(409, "transaction is not awaiting a match")
            bank = self._row(conn, "fin_bank_accounts", ctx,
                             txn["bank_account_id"], "bank account")
            line = conn.execute(
                "SELECT l.*,j.status AS journal_status FROM "
                "fin_journal_lines l JOIN fin_journals j "
                "ON j.id=l.journal_id WHERE l.org_id=? AND l.id=?",
                (ctx["org_id"], line_id)).fetchone()
            if not line:
                raise ApiError(404, "journal line not found")
            if line["account_id"] != bank["gl_account_id"]:
                raise ApiError(
                    422, "journal line is not on this bank account")
            if line["journal_status"] not in ("posted", "reversed"):
                raise ApiError(409, "journal is not posted")
            if line["debit_cents"] - line["credit_cents"] \
                    != txn["base_amount_cents"]:
                raise ApiError(409, "amounts do not match")
            taken = conn.execute(
                "SELECT id FROM fin_bank_transactions "
                "WHERE matched_journal_line_id=?", (line_id,)).fetchone()
            if taken:
                raise ApiError(409, "journal line is already matched")
            conn.execute(
                "UPDATE fin_bank_transactions SET status='matched',"
                "matched_journal_line_id=?,journal_id=? WHERE id=?",
                (line_id, line["journal_id"], txn_id))
            self._audit(conn, ctx, "finance.bank_transaction_matched",
                        "fin_bank_transaction", txn_id,
                        {"journal_line_id": line_id})
            return self._row(conn, "fin_bank_transactions", ctx, txn_id,
                             "bank transaction")

    def unmatch_bank_transaction(self, ctx, txn_id):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            txn = self._row(conn, "fin_bank_transactions", ctx, txn_id,
                            "bank transaction")
            if txn["status"] not in ("matched", "reconciled"):
                raise ApiError(409, "transaction is not matched")
            if txn["journal_id"]:
                journal = self._row(conn, "fin_journals", ctx,
                                    txn["journal_id"], "journal")
                if journal["source_type"] == "bank_categorise" \
                        and journal["status"] == "posted":
                    raise ApiError(
                        409,
                        "reverse the categorising journal to unmatch")
            conn.execute(
                "UPDATE fin_bank_transactions SET status='unreconciled',"
                "matched_journal_line_id=NULL,journal_id=NULL WHERE id=?",
                (txn_id,))
            self._audit(conn, ctx, "finance.bank_transaction_unmatched",
                        "fin_bank_transaction", txn_id, {})
            return self._row(conn, "fin_bank_transactions", ctx, txn_id,
                             "bank transaction")

    def ignore_bank_transaction(self, ctx, txn_id):
        return self._bank_txn_status(ctx, txn_id, "ignored")

    def restore_bank_transaction(self, ctx, txn_id):
        return self._bank_txn_status(ctx, txn_id, "unreconciled")

    def _bank_txn_status(self, ctx, txn_id, status):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            txn = self._row(conn, "fin_bank_transactions", ctx, txn_id,
                            "bank transaction")
            if status == "ignored" and txn["status"] != "unreconciled":
                raise ApiError(409, "only an unreconciled transaction "
                                    "can be ignored")
            if status == "unreconciled" and txn["status"] != "ignored":
                raise ApiError(409, "transaction is not ignored")
            conn.execute(
                "UPDATE fin_bank_transactions SET status=? WHERE id=?",
                (status, txn_id))
            self._audit(conn, ctx, "finance.bank_transaction_" + status,
                        "fin_bank_transaction", txn_id, {})
            return self._row(conn, "fin_bank_transactions", ctx, txn_id,
                             "bank transaction")

    def categorise_bank_transaction(self, ctx, txn_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        account_id = self._id(body.get("account_id"), "account_id")
        with self.db.tx() as conn:
            txn = self._row(conn, "fin_bank_transactions", ctx, txn_id,
                            "bank transaction")
            if txn["status"] != "unreconciled":
                raise ApiError(409, "transaction is not awaiting a match")
            bank = self._row(conn, "fin_bank_accounts", ctx,
                             txn["bank_account_id"], "bank account")
            if account_id == bank["gl_account_id"]:
                raise ApiError(
                    422, "choose the other side of the transaction")
            self._account(conn, ctx, account_id)
            amount = abs(txn["base_amount_cents"])
            if txn["base_amount_cents"] > 0:
                simple = [(bank["gl_account_id"], amount, 0,
                           txn["reference"]),
                          (account_id, 0, amount, txn["description"])]
            else:
                simple = [(account_id, amount, 0, txn["description"]),
                          (bank["gl_account_id"], 0, amount,
                           txn["reference"])]
            journal_id = self._post_system_journal(
                conn, ctx, txn["txn_date"],
                "Bank transaction " + txn["description"], simple,
                "bank_categorise", txn_id)
            line = conn.execute(
                "SELECT id FROM fin_journal_lines WHERE journal_id=? "
                "AND account_id=?", (journal_id,
                                     bank["gl_account_id"])).fetchone()
            conn.execute(
                "UPDATE fin_bank_transactions SET status='reconciled',"
                "matched_journal_line_id=?,journal_id=? WHERE id=?",
                (line[0], journal_id, txn_id))
            self._audit(conn, ctx, "finance.bank_transaction_categorised",
                        "fin_bank_transaction", txn_id,
                        {"account_id": account_id,
                         "journal_id": journal_id})
            return self._row(conn, "fin_bank_transactions", ctx, txn_id,
                             "bank transaction")

    def auto_match_bank(self, ctx, bank_id, body=None):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        window = body.get("window_days", 7)
        if isinstance(window, bool) or not isinstance(window, int) \
                or window < 0 or window > 90:
            raise ApiError(422, "window_days is out of range")
        matched, ambiguous, unmatched = 0, 0, 0
        with self.db.tx() as conn:
            self._row(conn, "fin_bank_accounts", ctx, bank_id,
                      "bank account")
            txns = [dict(r) for r in conn.execute(
                "SELECT * FROM fin_bank_transactions WHERE org_id=? "
                "AND bank_account_id=? AND status='unreconciled' "
                "ORDER BY txn_date,id", (ctx["org_id"], bank_id)).fetchall()]
            for txn in txns:
                candidates = self._match_candidates(conn, ctx, txn, window)
                if len(candidates) == 1:
                    line = candidates[0]
                    conn.execute(
                        "UPDATE fin_bank_transactions SET status='matched',"
                        "matched_journal_line_id=?,journal_id=? WHERE id=?",
                        (line["id"], line["journal_id"], txn["id"]))
                    matched += 1
                elif len(candidates) > 1:
                    ambiguous += 1
                else:
                    unmatched += 1
            self._audit(conn, ctx, "finance.bank_auto_matched",
                        "fin_bank_account", bank_id,
                        {"matched": matched, "ambiguous": ambiguous,
                         "unmatched": unmatched})
        return {"bank_account_id": bank_id, "matched": matched,
                "ambiguous": ambiguous, "unmatched": unmatched}

    def bank_reconciliation(self, ctx, bank_id, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        as_of = self._query_date(query, "as_of", date.today().isoformat())
        conn = self.db.connect()
        bank = self._bank_detail(conn, ctx, bank_id)
        book = conn.execute(
            "SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0) "
            "FROM fin_journal_lines l JOIN fin_journals j "
            "ON j.id=l.journal_id WHERE l.org_id=? AND l.account_id=? "
            "AND j.status IN ('posted','reversed') AND j.entry_date<=?",
            (ctx["org_id"], bank["gl_account_id"], as_of)).fetchone()[0]
        statement = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) "
            "FROM fin_bank_transactions WHERE org_id=? "
            "AND bank_account_id=? AND status<>'ignored' AND txn_date<=?",
            (ctx["org_id"], bank_id, as_of)).fetchone()[0]
        cleared = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) "
            "FROM fin_bank_transactions WHERE org_id=? "
            "AND bank_account_id=? AND status IN ('matched','reconciled') "
            "AND txn_date<=?", (ctx["org_id"], bank_id, as_of)).fetchone()[0]
        unreconciled = conn.execute(
            "SELECT COUNT(*),"
            "COALESCE(SUM(CASE WHEN amount_cents>0 THEN amount_cents "
            "ELSE 0 END),0),"
            "COALESCE(SUM(CASE WHEN amount_cents<0 THEN amount_cents "
            "ELSE 0 END),0) FROM fin_bank_transactions WHERE org_id=? "
            "AND bank_account_id=? AND status='unreconciled' "
            "AND txn_date<=?", (ctx["org_id"], bank_id, as_of)).fetchone()
        statement_balance = bank["opening_balance_cents"] + statement
        return {
            "bank_account": bank,
            "currency": bank["currency"],
            "base_currency": self._org(conn, ctx)["currency"],
            "as_of": as_of,
            "book_balance_cents": book,
            "statement_balance_cents": statement_balance,
            "cleared_balance_cents":
                bank["opening_balance_cents"] + cleared,
            "difference_cents": statement_balance - book,
            "unreconciled_count": unreconciled[0],
            "unreconciled_in_cents": unreconciled[1],
            "unreconciled_out_cents": unreconciled[2],
        }

    # ---------- reconciliation rules ----------
    def list_recon_rules(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_recon_rules WHERE org_id=?",
            (ctx["org_id"],))["c"]
        rows = self.db.query(
            "SELECT r.*,a.code AS account_code,a.name AS account_name "
            "FROM fin_recon_rules r JOIN fin_accounts a "
            "ON a.id=r.account_id WHERE r.org_id=? "
            "ORDER BY r.priority,r.id LIMIT ? OFFSET ?",
            (ctx["org_id"], limit, offset))
        return self._list_response(query, rows, total)

    def create_recon_rule(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        account_id = self._id(body.get("account_id"), "account_id")
        with self.db.tx() as conn:
            self._account(conn, ctx, account_id)
            min_amount = body.get("min_amount_cents")
            max_amount = body.get("max_amount_cents")
            if min_amount is not None:
                min_amount = clean_int(min_amount, "min_amount_cents", 0)
            if max_amount is not None:
                max_amount = clean_int(max_amount, "max_amount_cents", 0)
            if min_amount is not None and max_amount is not None \
                    and max_amount < min_amount:
                raise ApiError(422, "amount range is not valid")
            rule_id = conn.execute(
                "INSERT INTO fin_recon_rules"
                "(org_id,name,pattern,match_field,amount_sign,"
                "min_amount_cents,max_amount_cents,account_id,priority,"
                "auto_post) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ctx["org_id"],
                 clean_text(body.get("name"), "name", max_len=160),
                 clean_text(body.get("pattern"), "pattern", max_len=200),
                 self._enum(body.get("match_field") or "description",
                            "match_field",
                            ("description", "reference", "either")),
                 self._enum(body.get("amount_sign") or "any",
                            "amount_sign", ("any", "positive", "negative")),
                 min_amount, max_amount, account_id,
                 clean_int(body.get("priority", 100), "priority", 1, 1000),
                 1 if body.get("auto_post") else 0)).lastrowid
            self._audit(conn, ctx, "finance.recon_rule_created",
                        "fin_recon_rule", rule_id, {})
            return self._row(conn, "fin_recon_rules", ctx, rule_id,
                             "reconciliation rule")

    def update_recon_rule(self, ctx, rule_id, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            rule = self._row(conn, "fin_recon_rules", ctx, rule_id,
                             "reconciliation rule")
            updates = {}
            if "name" in body:
                updates["name"] = clean_text(body["name"], "name",
                                             max_len=160)
            if "pattern" in body:
                updates["pattern"] = clean_text(body["pattern"], "pattern",
                                                max_len=200)
            if "priority" in body:
                updates["priority"] = clean_int(body["priority"],
                                                "priority", 1, 1000)
            if "auto_post" in body:
                updates["auto_post"] = 1 if body["auto_post"] else 0
            if "active" in body:
                updates["active"] = 1 if body["active"] else 0
            if "account_id" in body:
                account_id = self._id(body["account_id"], "account_id")
                self._account(conn, ctx, account_id)
                updates["account_id"] = account_id
            if not updates:
                raise ApiError(422, "nothing to update")
            sets = ",".join(k + "=?" for k in updates)
            conn.execute(
                "UPDATE fin_recon_rules SET %s,version=version+1 "
                "WHERE id=?" % sets, list(updates.values()) + [rule_id])
            self._audit(conn, ctx, "finance.recon_rule_updated",
                        "fin_recon_rule", rule_id, updates)
            return self._row(conn, "fin_recon_rules", ctx, rule_id,
                             "reconciliation rule")

    def _rule_matches(self, rule, txn):
        pattern = rule["pattern"].lower()
        description = txn["description"].lower()
        reference = txn["reference"].lower()
        if rule["match_field"] == "description":
            matched = pattern in description
        elif rule["match_field"] == "reference":
            matched = pattern in reference
        else:
            matched = pattern in description or pattern in reference
        if not matched:
            return False
        if rule["amount_sign"] == "positive" and txn["amount_cents"] <= 0:
            return False
        if rule["amount_sign"] == "negative" and txn["amount_cents"] >= 0:
            return False
        magnitude = abs(txn["amount_cents"])
        if rule["min_amount_cents"] is not None \
                and magnitude < rule["min_amount_cents"]:
            return False
        if rule["max_amount_cents"] is not None \
                and magnitude > rule["max_amount_cents"]:
            return False
        return True

    def apply_recon_rules(self, ctx, bank_id):
        self._require(ctx, "staff", "write")
        suggested, posted, unmatched = 0, 0, 0
        with self.db.tx() as conn:
            bank = self._row(conn, "fin_bank_accounts", ctx, bank_id,
                             "bank account")
            rules = [dict(r) for r in conn.execute(
                "SELECT * FROM fin_recon_rules WHERE org_id=? "
                "AND active=1 ORDER BY priority,id",
                (ctx["org_id"],)).fetchall()]
            txns = [dict(r) for r in conn.execute(
                "SELECT * FROM fin_bank_transactions WHERE org_id=? "
                "AND bank_account_id=? AND status='unreconciled' "
                "ORDER BY txn_date,id",
                (ctx["org_id"], bank_id)).fetchall()]
            for txn in txns:
                rule = next((r for r in rules
                             if self._rule_matches(r, txn)
                             and r["account_id"] != bank["gl_account_id"]),
                            None)
                if rule is None:
                    unmatched += 1
                    continue
                if rule["auto_post"]:
                    amount = abs(txn["base_amount_cents"])
                    if txn["base_amount_cents"] > 0:
                        simple = [(bank["gl_account_id"], amount, 0,
                                   txn["reference"]),
                                  (rule["account_id"], 0, amount,
                                   txn["description"])]
                    else:
                        simple = [(rule["account_id"], amount, 0,
                                   txn["description"]),
                                  (bank["gl_account_id"], 0, amount,
                                   txn["reference"])]
                    journal_id = self._post_system_journal(
                        conn, ctx, txn["txn_date"],
                        "Bank rule " + rule["name"], simple,
                        "bank_categorise", txn["id"])
                    line = conn.execute(
                        "SELECT id FROM fin_journal_lines "
                        "WHERE journal_id=? AND account_id=?",
                        (journal_id, bank["gl_account_id"])).fetchone()
                    conn.execute(
                        "UPDATE fin_bank_transactions "
                        "SET status='reconciled',matched_journal_line_id=?,"
                        "journal_id=?,suggested_account_id=?,"
                        "suggested_rule_id=? WHERE id=?",
                        (line[0], journal_id, rule["account_id"],
                         rule["id"], txn["id"]))
                    posted += 1
                else:
                    conn.execute(
                        "UPDATE fin_bank_transactions "
                        "SET suggested_account_id=?,suggested_rule_id=? "
                        "WHERE id=?",
                        (rule["account_id"], rule["id"], txn["id"]))
                    suggested += 1
            self._audit(conn, ctx, "finance.recon_rules_applied",
                        "fin_bank_account", bank_id,
                        {"suggested": suggested, "posted": posted,
                         "unmatched": unmatched})
        return {"bank_account_id": bank_id, "suggested": suggested,
                "posted": posted, "unmatched": unmatched}

    # ---------- tax ----------
    def list_tax_rates(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_tax_rates WHERE org_id=?",
            (ctx["org_id"],))["c"]
        rows = self.db.query(
            "SELECT * FROM fin_tax_rates WHERE org_id=? "
            "ORDER BY code LIMIT ? OFFSET ?",
            (ctx["org_id"], limit, offset))
        return self._list_response(query, rows, total)

    def create_tax_rate(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        code = clean_text(body.get("code"), "code", max_len=30).upper()
        effective_from = self._date(body, "effective_from")
        effective_to = self._date(body, "effective_to")
        if effective_from and effective_to and effective_to < effective_from:
            raise ApiError(422, "effective dates are not valid")
        try:
            with self.db.tx() as conn:
                rate_id = conn.execute(
                    "INSERT INTO fin_tax_rates"
                    "(org_id,code,name,rate_bps,kind,effective_from,"
                    "effective_to) VALUES(?,?,?,?,?,?,?)",
                    (ctx["org_id"], code,
                     clean_text(body.get("name"), "name", max_len=160),
                     clean_int(body.get("rate_bps"), "rate_bps", 0, 10000),
                     self._enum(body.get("kind") or "both", "kind",
                                ("output", "input", "both")),
                     effective_from, effective_to)).lastrowid
                self._audit(conn, ctx, "finance.tax_rate_created",
                            "fin_tax_rate", rate_id, {"code": code})
                return self._row(conn, "fin_tax_rates", ctx, rate_id,
                                 "tax rate")
        except sqlite3.IntegrityError:
            raise ApiError(409, "tax rate code already exists")

    def update_tax_rate(self, ctx, rate_id, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            self._row(conn, "fin_tax_rates", ctx, rate_id, "tax rate")
            updates = {}
            if "name" in body:
                updates["name"] = clean_text(body["name"], "name",
                                             max_len=160)
            if "rate_bps" in body:
                updates["rate_bps"] = clean_int(body["rate_bps"],
                                                "rate_bps", 0, 10000)
            if "active" in body:
                updates["active"] = 1 if body["active"] else 0
            if "effective_to" in body:
                updates["effective_to"] = self._date(body, "effective_to")
            if not updates:
                raise ApiError(422, "nothing to update")
            sets = ",".join(k + "=?" for k in updates)
            conn.execute(
                "UPDATE fin_tax_rates SET %s,version=version+1 WHERE id=?"
                % sets, list(updates.values()) + [rate_id])
            self._audit(conn, ctx, "finance.tax_rate_updated",
                        "fin_tax_rate", rate_id, updates)
            return self._row(conn, "fin_tax_rates", ctx, rate_id,
                             "tax rate")

    def tax_summary(self, ctx, query=None, starts=None, ends=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        starts = starts or self._query_date(
            query, "from", date.today().replace(day=1).isoformat())
        ends = ends or self._query_date(
            query, "to", date.today().isoformat())
        if ends < starts:
            raise ApiError(422, "tax period end must not precede start")
        conn = self.db.connect()
        sales = conn.execute(
            "SELECT COALESCE(SUM(subtotal_cents-discount_cents),0),"
            "COALESCE(SUM(tax_cents),0),COUNT(*) FROM sales_orders "
            "WHERE org_id=? AND status IN ('reserved','shipped') "
            "AND substr(created_at,1,10) BETWEEN ? AND ?",
            (ctx["org_id"], starts, ends)).fetchone()
        credits = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0),"
            "COALESCE(SUM(tax_cents),0),COUNT(*) FROM fin_credit_notes "
            "WHERE org_id=? AND status IN "
            "('issued','partly_applied','applied') "
            "AND issue_date BETWEEN ? AND ?",
            (ctx["org_id"], starts, ends)).fetchone()
        bills = conn.execute(
            "SELECT COALESCE(SUM(base_subtotal_cents),0),"
            "COALESCE(SUM(base_tax_cents),0),COUNT(*) FROM fin_bills "
            "WHERE org_id=? AND status IN ('open','partly_paid','paid') "
            "AND issue_date BETWEEN ? AND ?",
            (ctx["org_id"], starts, ends)).fetchone()
        expenses = conn.execute(
            "SELECT COALESCE(SUM(base_amount_cents),0),"
            "COALESCE(SUM(base_tax_cents),0),COUNT(*) FROM fin_expenses "
            "WHERE org_id=? AND status IN ('approved','paid') "
            "AND expense_date BETWEEN ? AND ?",
            (ctx["org_id"], starts, ends)).fetchone()
        output_tax = sales[1] - credits[1]
        input_tax = bills[1] + expenses[1]
        payable_balance = 0
        tax_account = conn.execute(
            "SELECT id FROM fin_accounts WHERE org_id=? AND code='2100'",
            (ctx["org_id"],)).fetchone()
        if tax_account:
            payable_balance = conn.execute(
                "SELECT COALESCE(SUM(l.credit_cents-l.debit_cents),0) "
                "FROM fin_journal_lines l JOIN fin_journals j "
                "ON j.id=l.journal_id WHERE l.org_id=? "
                "AND l.account_id=? AND j.status IN ('posted','reversed') "
                "AND j.entry_date<=?",
                (ctx["org_id"], tax_account[0], ends)).fetchone()[0]
        return {
            "from": starts,
            "to": ends,
            "sales_net_cents": sales[0] - credits[0],
            "sales_count": sales[2],
            "credit_note_count": credits[2],
            "output_tax_cents": output_tax,
            "purchases_net_cents": bills[0] + expenses[0],
            "bill_count": bills[2],
            "expense_count": expenses[2],
            "input_tax_cents": input_tax,
            "net_payable_cents": output_tax - input_tax,
            "refund_due_cents": max(input_tax - output_tax, 0),
            "tax_payable_ledger_cents": payable_balance,
        }

    def list_tax_periods(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_tax_periods WHERE org_id=?",
            (ctx["org_id"],))["c"]
        rows = self.db.query(
            "SELECT * FROM fin_tax_periods WHERE org_id=? "
            "ORDER BY starts_on DESC LIMIT ? OFFSET ?",
            (ctx["org_id"], limit, offset))
        return self._list_response(query, rows, total)

    def create_tax_period(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        starts = self._date(body, "starts_on", required=True)
        ends = self._date(body, "ends_on", required=True)
        if ends < starts:
            raise ApiError(422, "tax period end must not precede start")
        try:
            with self.db.tx() as conn:
                overlap = conn.execute(
                    "SELECT id FROM fin_tax_periods WHERE org_id=? "
                    "AND starts_on<=? AND ends_on>=? LIMIT 1",
                    (ctx["org_id"], ends, starts)).fetchone()
                if overlap:
                    raise ApiError(409, "tax period overlaps an existing period")
                period_id = conn.execute(
                    "INSERT INTO fin_tax_periods"
                    "(org_id,name,starts_on,ends_on,due_date) "
                    "VALUES(?,?,?,?,?)",
                    (ctx["org_id"],
                     clean_text(body.get("name"), "name", max_len=120),
                     starts, ends, self._date(body, "due_date"))).lastrowid
                self._audit(conn, ctx, "finance.tax_period_created",
                            "fin_tax_period", period_id,
                            {"starts_on": starts, "ends_on": ends})
                return self._row(conn, "fin_tax_periods", ctx, period_id,
                                 "tax period")
        except sqlite3.IntegrityError:
            raise ApiError(409, "tax period already exists")

    def get_tax_period(self, ctx, period_id):
        self._require(ctx, "viewer", "read")
        conn = self.db.connect()
        period = self._row(conn, "fin_tax_periods", ctx, period_id,
                           "tax period")
        period["summary"] = self.tax_summary(
            ctx, starts=period["starts_on"], ends=period["ends_on"])
        return period

    def file_tax_period(self, ctx, period_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        conn = self.db.connect()
        period = self._row(conn, "fin_tax_periods", ctx, period_id,
                           "tax period")
        if period["status"] != "open":
            raise ApiError(409, "tax period is not open")
        summary = self.tax_summary(ctx, starts=period["starts_on"],
                                   ends=period["ends_on"])
        with self.db.tx() as tx:
            current = self._row(tx, "fin_tax_periods", ctx, period_id,
                                "tax period")
            if current["status"] != "open":
                raise ApiError(409, "tax period is not open")
            tx.execute(
                "UPDATE fin_tax_periods SET status='filed',"
                "output_tax_cents=?,input_tax_cents=?,"
                "net_payable_cents=?,filing_reference=?,filed_by=?,"
                "filed_at=CURRENT_TIMESTAMP,version=version+1 WHERE id=?",
                (summary["output_tax_cents"], summary["input_tax_cents"],
                 summary["net_payable_cents"],
                 clean_text(body.get("filing_reference") or "",
                            "filing_reference", required=False,
                            max_len=160),
                 ctx["user_id"], period_id))
            self._audit(tx, ctx, "finance.tax_period_filed",
                        "fin_tax_period", period_id,
                        {"net_payable_cents":
                         summary["net_payable_cents"]})
            result = self._row(tx, "fin_tax_periods", ctx, period_id,
                               "tax period")
            result["summary"] = summary
            return result

    def pay_tax_period(self, ctx, period_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        pay_date = self._date(body, "payment_date", default_today=True)
        with self.db.tx() as conn:
            period = self._row(conn, "fin_tax_periods", ctx, period_id,
                               "tax period")
            if period["status"] != "filed":
                raise ApiError(409, "file the tax period before paying")
            amount = period["net_payable_cents"] or 0
            if amount <= 0:
                raise ApiError(409, "no tax payment is due for this period")
            bank_id = self._opt_id(body, "bank_account_id")
            credit_account = "1010"
            if bank_id:
                bank = self._row(conn, "fin_bank_accounts", ctx, bank_id,
                                 "bank account")
                if bank["currency"] != self._org(conn, ctx)["currency"]:
                    raise ApiError(
                        422, "tax payment needs a base currency account")
                credit_account = bank["gl_account_id"]
            journal_id = self._post_system_journal(
                conn, ctx, pay_date, "Tax payment " + period["name"],
                [("2100", amount, 0, period["filing_reference"]),
                 (credit_account, 0, amount, "Tax payment")],
                "tax_payment", period_id)
            conn.execute(
                "UPDATE fin_tax_periods SET status='paid',"
                "paid_at=CURRENT_TIMESTAMP,journal_id=?,"
                "version=version+1 WHERE id=?", (journal_id, period_id))
            self._audit(conn, ctx, "finance.tax_period_paid",
                        "fin_tax_period", period_id,
                        {"amount_cents": amount})
            return self._row(conn, "fin_tax_periods", ctx, period_id,
                             "tax period")

    # ---------- budgets ----------
    def list_budgets(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_budgets WHERE org_id=?",
            (ctx["org_id"],))["c"]
        rows = self.db.query(
            "SELECT b.*,COALESCE(SUM(l.amount_cents),0) AS budget_cents "
            "FROM fin_budgets b LEFT JOIN fin_budget_lines l "
            "ON l.budget_id=b.id WHERE b.org_id=? GROUP BY b.id "
            "ORDER BY b.starts_on DESC,b.id DESC LIMIT ? OFFSET ?",
            (ctx["org_id"], limit, offset))
        return self._list_response(query, rows, total)

    def create_budget(self, ctx, body):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        starts = self._date(body, "starts_on", required=True)
        ends = self._date(body, "ends_on", required=True)
        if ends < starts:
            raise ApiError(422, "budget end must not precede budget start")
        raw_lines = body.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines \
                or len(raw_lines) > 500:
            raise ApiError(422, "budget lines are required")
        try:
            with self.db.tx() as conn:
                budget_id = conn.execute(
                    "INSERT INTO fin_budgets"
                    "(org_id,name,starts_on,ends_on,created_by) "
                    "VALUES(?,?,?,?,?)",
                    (ctx["org_id"],
                     clean_text(body.get("name"), "name", max_len=160),
                     starts, ends, ctx["user_id"])).lastrowid
                for raw in raw_lines:
                    if not isinstance(raw, dict):
                        raise ApiError(422, "budget lines must be objects")
                    account_id = self._id(raw.get("account_id"),
                                          "account_id")
                    account = self._account(conn, ctx, account_id)
                    if account["account_type"] not in ("income", "expense"):
                        raise ApiError(
                            422, "budgets cover income and expense accounts")
                    label = clean_text(raw.get("period_label"),
                                       "period_label", max_len=7)
                    if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", label):
                        raise ApiError(
                            422, "period_label must look like 2027 01")
                    month_start = label + "-01"
                    month_end = (date(int(label[:4]), int(label[5:7]) % 12 + 1,
                                      1) if label[5:7] != "12"
                                 else date(int(label[:4]) + 1, 1, 1)) \
                        - timedelta(days=1)
                    if month_end.isoformat() < starts \
                            or month_start > ends:
                        raise ApiError(
                            422, "budget month falls outside the budget")
                    conn.execute(
                        "INSERT INTO fin_budget_lines"
                        "(org_id,budget_id,account_id,period_label,"
                        "amount_cents,notes) VALUES(?,?,?,?,?,?)",
                        (ctx["org_id"], budget_id, account_id, label,
                         self._money(raw, "amount_cents", 0),
                         clean_text(raw.get("notes") or "", "notes",
                                    required=False, max_len=300)))
                self._audit(conn, ctx, "finance.budget_created",
                            "fin_budget", budget_id, {"lines": len(raw_lines)})
                return self._budget_detail(conn, ctx, budget_id)
        except sqlite3.IntegrityError:
            raise ApiError(
                409, "budget name or budget line already exists")

    def _budget_detail(self, conn, ctx, budget_id):
        budget = self._row(conn, "fin_budgets", ctx, budget_id, "budget")
        lines = [dict(r) for r in conn.execute(
            "SELECT l.*,a.code AS account_code,a.name AS account_name,"
            "a.account_type FROM fin_budget_lines l "
            "JOIN fin_accounts a ON a.id=l.account_id "
            "WHERE l.org_id=? AND l.budget_id=? "
            "ORDER BY l.period_label,a.code",
            (ctx["org_id"], budget_id)).fetchall()]
        for line in lines:
            actual_row = conn.execute(
                "SELECT COALESCE(SUM(l.debit_cents),0),"
                "COALESCE(SUM(l.credit_cents),0) "
                "FROM fin_journal_lines l JOIN fin_journals j "
                "ON j.id=l.journal_id WHERE l.org_id=? "
                "AND l.account_id=? AND j.status IN ('posted','reversed') "
                "AND substr(j.entry_date,1,7)=?",
                (ctx["org_id"], line["account_id"],
                 line["period_label"])).fetchone()
            if line["account_type"] == "income":
                actual = actual_row[1] - actual_row[0]
                variance = actual - line["amount_cents"]
            else:
                actual = actual_row[0] - actual_row[1]
                variance = line["amount_cents"] - actual
            line["actual_cents"] = actual
            line["variance_cents"] = variance
            line["variance_bps"] = (
                variance * 10000 // line["amount_cents"]
                if line["amount_cents"] else None)
            line["used_bps"] = (
                actual * 10000 // line["amount_cents"]
                if line["amount_cents"] else None)
        budget["lines"] = lines
        budget["budget_cents"] = sum(l["amount_cents"] for l in lines)
        budget["actual_cents"] = sum(l["actual_cents"] for l in lines)
        budget["variance_cents"] = sum(l["variance_cents"] for l in lines)
        return budget

    def get_budget(self, ctx, budget_id):
        self._require(ctx, "viewer", "read")
        return self._budget_detail(self.db.connect(), ctx, budget_id)

    def approve_budget(self, ctx, budget_id):
        self._require(ctx, "admin", "write")
        with self.db.tx() as conn:
            budget = self._row(conn, "fin_budgets", ctx, budget_id,
                               "budget")
            if budget["status"] != "draft":
                raise ApiError(409, "only a draft budget can be approved")
            conn.execute(
                "UPDATE fin_budgets SET status='approved',approved_by=?,"
                "version=version+1 WHERE id=?", (ctx["user_id"], budget_id))
            self._audit(conn, ctx, "finance.budget_approved", "fin_budget",
                        budget_id, {})
            return self._budget_detail(conn, ctx, budget_id)

    def archive_budget(self, ctx, budget_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            budget = self._row(conn, "fin_budgets", ctx, budget_id,
                               "budget")
            if budget["status"] == "archived":
                raise ApiError(409, "budget is already archived")
            conn.execute(
                "UPDATE fin_budgets SET status='archived',"
                "version=version+1 WHERE id=?", (budget_id,))
            self._audit(conn, ctx, "finance.budget_archived", "fin_budget",
                        budget_id, {})
            return self._budget_detail(conn, ctx, budget_id)

    # ---------- currency rates ----------
    def list_currency_rates(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        where, params = ["org_id=?"], [ctx["org_id"]]
        for field in ("from_currency", "to_currency"):
            value = query.get(field, [""])[0].strip().upper()
            if value:
                where.append(field + "=?")
                params.append(self._currency(value, "NGN"))
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_currency_rates WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT * FROM fin_currency_rates WHERE " + clause +
            " ORDER BY effective_date DESC,id DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def create_currency_rate(self, ctx, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        from_currency = self._currency(body.get("from_currency"), "")
        to_currency = self._currency(body.get("to_currency"), "")
        if from_currency == to_currency:
            raise ApiError(422, "currencies must differ")
        effective = self._date(body, "effective_date", default_today=True)
        rate = clean_int(body.get("rate_micro"), "rate_micro", 1,
                         100000000000)
        try:
            with self.db.tx() as conn:
                rate_id = conn.execute(
                    "INSERT INTO fin_currency_rates"
                    "(org_id,from_currency,to_currency,rate_micro,"
                    "effective_date,source,created_by) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (ctx["org_id"], from_currency, to_currency, rate,
                     effective,
                     clean_text(body.get("source") or "manual", "source",
                                max_len=80),
                     ctx["user_id"])).lastrowid
                self._audit(conn, ctx, "finance.currency_rate_created",
                            "fin_currency_rate", rate_id,
                            {"from_currency": from_currency,
                             "to_currency": to_currency,
                             "rate_micro": rate})
                return self._row(conn, "fin_currency_rates", ctx, rate_id,
                                 "currency rate")
        except sqlite3.IntegrityError:
            raise ApiError(409, "rate already exists for that date")

    def convert_currency(self, ctx, body):
        self._require(ctx, "viewer", "read")
        body = self._body(body)
        amount = body.get("amount_cents")
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ApiError(422, "amount_cents must be a whole number")
        from_currency = self._currency(body.get("from_currency"), "")
        to_currency = self._currency(body.get("to_currency"), "")
        on_date = self._date(body, "date", default_today=True)
        conn = self.db.connect()
        rate = self._rate_for(conn, ctx, from_currency, to_currency,
                              on_date, body.get("rate_micro"))
        return {
            "amount_cents": amount,
            "from_currency": from_currency,
            "to_currency": to_currency,
            "date": on_date,
            "rate_micro": rate,
            "converted_cents": convert_cents(amount, rate),
        }

    # ---------- existing order posting ----------
    def _existing_source_journal(self, conn, ctx, source_type, source_id):
        row = conn.execute(
            "SELECT * FROM fin_journals WHERE org_id=? AND source_type=? "
            "AND source_id=? AND status IN ('posted','reversed') "
            "ORDER BY id DESC LIMIT 1",
            (ctx["org_id"], source_type, source_id)).fetchone()
        return dict(row) if row else None

    def post_sales_order(self, ctx, sales_order_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            order = self._row(conn, "sales_orders", ctx, sales_order_id,
                              "sales order")
            if order["status"] not in ("reserved", "shipped"):
                raise ApiError(
                    409, "only a reserved or shipped order can be posted")
            if self._existing_source_journal(
                    conn, ctx, "sales_order", sales_order_id):
                raise ApiError(409, "sales order is already posted")
            entry_date = self._date(body, "entry_date") or str(
                order["shipped_at"] or order["created_at"])[:10]
            net = order["subtotal_cents"] - order["discount_cents"]
            journal_id = self._post_system_journal(
                conn, ctx, entry_date,
                "Sales order " + str(sales_order_id),
                [("1100", order["total_cents"], 0, "Customer balance",
                  "customer", order["customer_id"]),
                 ("4000", 0, net, "Sales revenue"),
                 ("2100", 0, order["tax_cents"], "Output tax")],
                "sales_order", sales_order_id)
            if journal_id is None:
                raise ApiError(409, "sales order total is zero")
            self._audit(conn, ctx, "finance.sales_order_posted",
                        "sales_order", sales_order_id,
                        {"journal_id": journal_id,
                         "total_cents": order["total_cents"]})
            return self._journal_detail(conn, ctx, journal_id)

    def post_purchase_order(self, ctx, purchase_order_id, body=None):
        self._require(ctx, "manager", "write")
        body = self._body(body)
        with self.db.tx() as conn:
            order = self._row(conn, "purchase_orders", ctx,
                              purchase_order_id, "purchase order")
            if order["status"] != "received":
                raise ApiError(
                    409,
                    "only a fully received purchase order can be posted")
            if self._existing_source_journal(
                    conn, ctx, "purchase_order", purchase_order_id):
                raise ApiError(409, "purchase order is already posted")
            linked_bill = conn.execute(
                "SELECT id FROM fin_bills WHERE org_id=? "
                "AND purchase_order_id=? AND status<>'void' LIMIT 1",
                (ctx["org_id"], purchase_order_id)).fetchone()
            if linked_bill:
                raise ApiError(
                    409, "a supplier bill already covers this order")
            entry_date = self._date(body, "entry_date") or str(
                order["created_at"])[:10]
            journal_id = self._post_system_journal(
                conn, ctx, entry_date,
                "Purchase order " + str(purchase_order_id),
                [("1200", order["subtotal_cents"], 0, "Inventory received"),
                 ("1300", order["tax_cents"], 0, "Input tax"),
                 ("2000", 0, order["total_cents"], "Supplier balance",
                  "supplier", order["supplier_id"])],
                "purchase_order", purchase_order_id)
            if journal_id is None:
                raise ApiError(409, "purchase order total is zero")
            self._audit(conn, ctx, "finance.purchase_order_posted",
                        "purchase_order", purchase_order_id,
                        {"journal_id": journal_id,
                         "total_cents": order["total_cents"]})
            return self._journal_detail(conn, ctx, journal_id)

    def customer_receipt(self, ctx, sales_order_id, body):
        self._require(ctx, "staff", "write")
        body = self._body(body)
        amount = self._money(body, "amount_cents", 1)
        reference = clean_text(body.get("reference"), "reference",
                               max_len=120)
        method = clean_text(body.get("method") or "bank", "method",
                            max_len=60)
        receipt_date = self._date(body, "receipt_date", default_today=True)
        try:
            with self.db.tx() as conn:
                order = self._row(conn, "sales_orders", ctx, sales_order_id,
                                  "sales order")
                if order["status"] == "cancelled":
                    raise ApiError(409, "cancelled order cannot take payment")
                if amount > self._order_outstanding(conn, ctx, order):
                    raise ApiError(409, "receipt exceeds the order balance")
                bank_id = self._opt_id(body, "bank_account_id")
                debit_account = "1000"
                if bank_id:
                    bank = self._row(conn, "fin_bank_accounts", ctx,
                                     bank_id, "bank account")
                    if not bank["active"]:
                        raise ApiError(409, "bank account is inactive")
                    if bank["currency"] != self._org(conn, ctx)["currency"]:
                        raise ApiError(
                            422,
                            "receipt needs a base currency account")
                    debit_account = bank["gl_account_id"]
                payment_id = conn.execute(
                    "INSERT INTO payments"
                    "(org_id,sales_order_id,amount_cents,method,reference,"
                    "created_by) VALUES(?,?,?,?,?,?)",
                    (ctx["org_id"], sales_order_id, amount, method,
                     reference, ctx["user_id"])).lastrowid
                conn.execute(
                    "UPDATE sales_orders SET paid_cents=paid_cents+?,"
                    "version=version+1 WHERE id=?",
                    (amount, sales_order_id))
                journal_id = self._post_system_journal(
                    conn, ctx, receipt_date,
                    "Customer receipt " + reference,
                    [(debit_account, amount, 0, reference),
                     ("1100", 0, amount, "Customer receipt", "customer",
                      order["customer_id"])],
                    "customer_receipt", payment_id)
                self._audit(conn, ctx, "finance.customer_receipt_recorded",
                            "payment", payment_id,
                            {"sales_order_id": sales_order_id,
                             "amount_cents": amount,
                             "journal_id": journal_id})
                updated = self._row(conn, "sales_orders", ctx,
                                    sales_order_id, "sales order")
                updated["balance_cents"] = self._order_outstanding(
                    conn, ctx, updated)
                updated["payment_id"] = payment_id
                updated["journal_id"] = journal_id
                return updated
        except sqlite3.IntegrityError:
            raise ApiError(409, "payment reference already used")

    # ---------- reports ----------
    def _account_balances(self, conn, ctx, date_from=None, date_to=None):
        where = ["a.org_id=?"]
        join_params = []
        join_dates = ""
        if date_from:
            join_dates += " AND j.entry_date>=?"
            join_params.append(date_from)
        if date_to:
            join_dates += " AND j.entry_date<=?"
            join_params.append(date_to)
        params = join_params + [ctx["org_id"]]
        rows = conn.execute(
            "SELECT a.*,COALESCE(SUM(CASE WHEN j.id IS NOT NULL "
            "THEN l.debit_cents ELSE 0 END),0) AS debit_cents,"
            "COALESCE(SUM(CASE WHEN j.id IS NOT NULL "
            "THEN l.credit_cents ELSE 0 END),0) AS credit_cents "
            "FROM fin_accounts a "
            "LEFT JOIN fin_journal_lines l ON l.account_id=a.id "
            "LEFT JOIN fin_journals j ON j.id=l.journal_id "
            "AND j.status IN ('posted','reversed')" + join_dates +
            " WHERE " + " AND ".join(where) +
            " GROUP BY a.id ORDER BY a.code", params).fetchall()
        balances = []
        for row in rows:
            item = dict(row)
            item["net_debit_cents"] = item["debit_cents"] \
                - item["credit_cents"]
            item["balance_cents"] = item["net_debit_cents"] \
                if item["normal_balance"] == "debit" \
                else -item["net_debit_cents"]
            balances.append(item)
        return balances

    def trial_balance(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        as_of = self._query_date(query, "as_of", date.today().isoformat())
        balances = self._account_balances(self.db.connect(), ctx,
                                          date_to=as_of)
        rows = []
        debit_total, credit_total = 0, 0
        for item in balances:
            if item["net_debit_cents"] == 0:
                continue
            debit_balance = max(item["net_debit_cents"], 0)
            credit_balance = max(-item["net_debit_cents"], 0)
            debit_total += debit_balance
            credit_total += credit_balance
            rows.append({
                "account_id": item["id"],
                "code": item["code"],
                "name": item["name"],
                "account_type": item["account_type"],
                "debit_cents": debit_balance,
                "credit_cents": credit_balance,
            })
        return {"as_of": as_of, "items": rows,
                "total_debit_cents": debit_total,
                "total_credit_cents": credit_total,
                "balanced": debit_total == credit_total}

    def profit_loss(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        date_from = self._query_date(
            query, "from", date.today().replace(day=1).isoformat())
        date_to = self._query_date(query, "to", date.today().isoformat())
        if date_to < date_from:
            raise ApiError(422, "report end must not precede report start")
        balances = self._account_balances(self.db.connect(), ctx,
                                          date_from, date_to)
        income, expenses = [], []
        revenue, cogs, other_income = 0, 0, 0
        operating_expenses = 0
        for item in balances:
            if item["account_type"] == "income":
                amount = item["credit_cents"] - item["debit_cents"]
                if amount:
                    income.append({"account_id": item["id"],
                                   "code": item["code"],
                                   "name": item["name"],
                                   "amount_cents": amount})
                if item["subtype"] in ("revenue", "contra_revenue"):
                    revenue += amount
                else:
                    other_income += amount
            elif item["account_type"] == "expense":
                amount = item["debit_cents"] - item["credit_cents"]
                if amount:
                    expenses.append({"account_id": item["id"],
                                     "code": item["code"],
                                     "name": item["name"],
                                     "amount_cents": amount})
                if item["subtype"] == "cogs":
                    cogs += amount
                else:
                    operating_expenses += amount
        gross_profit = revenue - cogs
        net_profit = gross_profit + other_income - operating_expenses
        return {
            "from": date_from,
            "to": date_to,
            "income": income,
            "expenses": expenses,
            "revenue_cents": revenue,
            "cost_of_goods_sold_cents": cogs,
            "gross_profit_cents": gross_profit,
            "other_income_cents": other_income,
            "operating_expenses_cents": operating_expenses,
            "net_profit_cents": net_profit,
            "gross_margin_bps": (gross_profit * 10000 // revenue
                                 if revenue else None),
            "net_margin_bps": (net_profit * 10000 // revenue
                               if revenue else None),
        }

    def balance_sheet(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        as_of = self._query_date(query, "as_of", date.today().isoformat())
        balances = self._account_balances(self.db.connect(), ctx,
                                          date_to=as_of)
        sections = {"asset": [], "liability": [], "equity": []}
        totals = {"asset": 0, "liability": 0, "equity": 0}
        current_earnings = 0
        for item in balances:
            if item["account_type"] in sections:
                amount = item["balance_cents"]
                totals[item["account_type"]] += amount
                if amount:
                    sections[item["account_type"]].append({
                        "account_id": item["id"], "code": item["code"],
                        "name": item["name"], "amount_cents": amount})
            elif item["account_type"] == "income":
                current_earnings += item["credit_cents"] \
                    - item["debit_cents"]
            elif item["account_type"] == "expense":
                current_earnings -= item["debit_cents"] \
                    - item["credit_cents"]
        liabilities_equity = totals["liability"] + totals["equity"] \
            + current_earnings
        return {
            "as_of": as_of,
            "assets": sections["asset"],
            "liabilities": sections["liability"],
            "equity": sections["equity"],
            "total_assets_cents": totals["asset"],
            "total_liabilities_cents": totals["liability"],
            "total_equity_cents": totals["equity"],
            "current_earnings_cents": current_earnings,
            "total_liabilities_equity_cents": liabilities_equity,
            "balanced": totals["asset"] == liabilities_equity,
        }

    def cashflow(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        date_from = self._query_date(
            query, "from", date.today().replace(day=1).isoformat())
        date_to = self._query_date(query, "to", date.today().isoformat())
        if date_to < date_from:
            raise ApiError(422, "report end must not precede report start")
        conn = self.db.connect()
        cash_accounts = [r[0] for r in conn.execute(
            "SELECT id FROM fin_accounts WHERE org_id=? "
            "AND subtype IN ('cash','bank')", (ctx["org_id"],)).fetchall()]
        opening = 0
        if cash_accounts:
            marks = ",".join("?" for _ in cash_accounts)
            opening = conn.execute(
                "SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0) "
                "FROM fin_journal_lines l JOIN fin_journals j "
                "ON j.id=l.journal_id WHERE l.org_id=? "
                "AND l.account_id IN (%s) "
                "AND j.status IN ('posted','reversed') "
                "AND j.entry_date<?" % marks,
                [ctx["org_id"]] + cash_accounts + [date_from]).fetchone()[0]
        journals = conn.execute(
            "SELECT DISTINCT j.id FROM fin_journals j "
            "JOIN fin_journal_lines l ON l.journal_id=j.id "
            "JOIN fin_accounts a ON a.id=l.account_id "
            "WHERE j.org_id=? AND a.subtype IN ('cash','bank') "
            "AND j.status IN ('posted','reversed') "
            "AND j.entry_date BETWEEN ? AND ? ORDER BY j.id",
            (ctx["org_id"], date_from, date_to)).fetchall()
        categories = {
            "operating": {"in_cents": 0, "out_cents": 0, "net_cents": 0},
            "investing": {"in_cents": 0, "out_cents": 0, "net_cents": 0},
            "financing": {"in_cents": 0, "out_cents": 0, "net_cents": 0},
        }
        detail = []
        for journal_row in journals:
            journal_id = journal_row[0]
            lines = conn.execute(
                "SELECT l.*,a.subtype,a.account_type,a.code,a.name "
                "FROM fin_journal_lines l JOIN fin_accounts a "
                "ON a.id=l.account_id WHERE l.journal_id=?",
                (journal_id,)).fetchall()
            cash_net = sum(
                r["debit_cents"] - r["credit_cents"] for r in lines
                if r["subtype"] in ("cash", "bank"))
            if cash_net == 0:
                continue
            others = [r for r in lines
                      if r["subtype"] not in ("cash", "bank")]
            category = "operating"
            if any(r["subtype"] in ("loan", "capital", "retained",
                                    "opening") for r in others):
                category = "financing"
            elif any(r["subtype"] in ("fixed_asset", "contra_asset")
                     for r in others):
                category = "investing"
            bucket = categories[category]
            if cash_net > 0:
                bucket["in_cents"] += cash_net
            else:
                bucket["out_cents"] += -cash_net
            bucket["net_cents"] += cash_net
            journal = conn.execute(
                "SELECT entry_no,entry_date,memo FROM fin_journals "
                "WHERE id=?", (journal_id,)).fetchone()
            detail.append({
                "journal_id": journal_id,
                "entry_no": journal[0],
                "entry_date": journal[1],
                "memo": journal[2],
                "category": category,
                "net_cents": cash_net,
            })
        net_change = sum(v["net_cents"] for v in categories.values())
        return {
            "from": date_from,
            "to": date_to,
            "opening_cash_cents": opening,
            "categories": categories,
            "net_change_cents": net_change,
            "closing_cash_cents": opening + net_change,
            "items": detail,
        }

    def _age_bucket(self, due_date, as_of):
        days_overdue = (date.fromisoformat(as_of)
                        - date.fromisoformat(due_date)).days
        if days_overdue <= 0:
            return "not_due", days_overdue
        if days_overdue <= 30:
            return "days_1_30", days_overdue
        if days_overdue <= 60:
            return "days_31_60", days_overdue
        if days_overdue <= 90:
            return "days_61_90", days_overdue
        return "over_90", days_overdue

    def _empty_buckets(self):
        return {"not_due": 0, "days_1_30": 0, "days_31_60": 0,
                "days_61_90": 0, "over_90": 0}

    def aged_payables(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        as_of = self._query_date(query, "as_of", date.today().isoformat())
        conn = self.db.connect()
        items, buckets = [], self._empty_buckets()
        bills = conn.execute(
            "SELECT b.*,s.name AS supplier_name FROM fin_bills b "
            "JOIN suppliers s ON s.id=b.supplier_id WHERE b.org_id=? "
            "AND b.status IN ('open','partly_paid') "
            "ORDER BY b.due_date,b.id", (ctx["org_id"],)).fetchall()
        for bill in bills:
            balance = bill["total_cents"] - bill["paid_cents"]
            if balance <= 0:
                continue
            bucket, days = self._age_bucket(bill["due_date"], as_of)
            buckets[bucket] += balance
            items.append({
                "source": "bill",
                "id": bill["id"],
                "reference": bill["bill_no"],
                "supplier_id": bill["supplier_id"],
                "supplier_name": bill["supplier_name"],
                "issue_date": bill["issue_date"],
                "due_date": bill["due_date"],
                "currency": bill["currency"],
                "total_cents": bill["total_cents"],
                "paid_cents": bill["paid_cents"],
                "balance_cents": balance,
                "bucket": bucket,
                "days_overdue": max(days, 0),
            })
        # Received purchase orders with no linked bill are still money
        # owed. Orders already covered by a bill are excluded so the
        # same debt is never counted twice.
        orders = conn.execute(
            "SELECT p.*,s.name AS supplier_name,"
            "COALESCE((SELECT SUM(pl.qty_received*pl.unit_cost_cents) "
            "FROM purchase_lines pl WHERE pl.purchase_order_id=p.id),0) "
            "AS received_subtotal_cents FROM purchase_orders p "
            "JOIN suppliers s ON s.id=p.supplier_id WHERE p.org_id=? "
            "AND p.status IN ('approved','partly_received','received') "
            "AND NOT EXISTS (SELECT 1 FROM fin_bills b "
            "WHERE b.purchase_order_id=p.id AND b.status<>'void') "
            "ORDER BY p.id", (ctx["org_id"],)).fetchall()
        for order in orders:
            if order["status"] == "approved":
                continue
            created = str(order["created_at"])[:10]
            due = order["expected_date"] or (
                date.fromisoformat(created) + timedelta(days=30)
            ).isoformat()
            # A partly received order only owes for what arrived, with
            # tax in the same proportion as the full order.
            received_subtotal = order["received_subtotal_cents"]
            if order["subtotal_cents"]:
                received_tax = (
                    received_subtotal * order["tax_cents"]
                    + order["subtotal_cents"] // 2) \
                    // order["subtotal_cents"]
            else:
                received_tax = 0
            owed = received_subtotal + received_tax
            if owed <= 0:
                continue
            bucket, days = self._age_bucket(due, as_of)
            buckets[bucket] += owed
            items.append({
                "source": "purchase_order",
                "id": order["id"],
                "reference": "PO" + str(order["id"]),
                "supplier_id": order["supplier_id"],
                "supplier_name": order["supplier_name"],
                "issue_date": created,
                "due_date": due,
                "currency": self._org(conn, ctx)["currency"],
                "total_cents": owed,
                "paid_cents": 0,
                "balance_cents": owed,
                "bucket": bucket,
                "days_overdue": max(days, 0),
            })
        items.sort(key=lambda x: (x["due_date"], x["source"], x["id"]))
        return {"as_of": as_of, "items": items, "buckets": buckets,
                "total_cents": sum(buckets.values())}

    def aged_receivables(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        as_of = self._query_date(query, "as_of", date.today().isoformat())
        conn = self.db.connect()
        orders = conn.execute(
            "SELECT s.*,c.name AS customer_name,"
            "COALESCE((SELECT SUM(a.amount_cents) "
            "FROM fin_credit_applications a WHERE a.org_id=s.org_id "
            "AND a.sales_order_id=s.id AND a.status='active'),0) "
            "AS credit_cents FROM sales_orders s "
            "LEFT JOIN customers c ON c.id=s.customer_id "
            "WHERE s.org_id=? AND s.status IN ('reserved','shipped') "
            "ORDER BY s.id", (ctx["org_id"],)).fetchall()
        items, buckets = [], self._empty_buckets()
        for order in orders:
            balance = order["total_cents"] - order["paid_cents"] \
                - order["credit_cents"]
            if balance <= 0:
                continue
            created = str(order["created_at"])[:10]
            due = (date.fromisoformat(created)
                   + timedelta(days=30)).isoformat()
            bucket, days = self._age_bucket(due, as_of)
            buckets[bucket] += balance
            items.append({
                "source": "sales_order",
                "id": order["id"],
                "reference": "SO" + str(order["id"]),
                "customer_id": order["customer_id"],
                "customer_name": order["customer_name"] or "",
                "issue_date": created,
                "due_date": due,
                "status": order["status"],
                "total_cents": order["total_cents"],
                "paid_cents": order["paid_cents"],
                "credit_cents": order["credit_cents"],
                "balance_cents": balance,
                "bucket": bucket,
                "days_overdue": max(days, 0),
            })
        items.sort(key=lambda x: (x["due_date"], x["id"]))
        unapplied = conn.execute(
            "SELECT COALESCE(SUM(total_cents-applied_cents),0),COUNT(*) "
            "FROM fin_credit_notes WHERE org_id=? "
            "AND status IN ('issued','partly_applied')",
            (ctx["org_id"],)).fetchone()
        return {"as_of": as_of, "items": items, "buckets": buckets,
                "total_cents": sum(buckets.values()),
                "unapplied_credit_cents": unapplied[0],
                "unapplied_credit_count": unapplied[1]}

    def general_ledger(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        query = query or {}
        limit, offset = self._page(query)
        date_from = self._query_date(query, "from")
        date_to = self._query_date(query, "to")
        where = ["l.org_id=?", "j.status IN ('posted','reversed')"]
        params = [ctx["org_id"]]
        if date_from:
            where.append("j.entry_date>=?")
            params.append(date_from)
        if date_to:
            where.append("j.entry_date<=?")
            params.append(date_to)
        if query.get("account_id", [""])[0]:
            where.append("l.account_id=?")
            params.append(self._query_id(query, "account_id"))
        clause = " AND ".join(where)
        total = self.db.one(
            "SELECT COUNT(*) AS c FROM fin_journal_lines l "
            "JOIN fin_journals j ON j.id=l.journal_id WHERE " + clause,
            params)["c"]
        rows = self.db.query(
            "SELECT l.*,j.entry_no,j.entry_date,j.memo AS journal_memo,"
            "j.source_type,a.code AS account_code,a.name AS account_name "
            "FROM fin_journal_lines l JOIN fin_journals j "
            "ON j.id=l.journal_id JOIN fin_accounts a "
            "ON a.id=l.account_id WHERE " + clause +
            " ORDER BY j.entry_date,j.id,l.id LIMIT ? OFFSET ?",
            params + [limit, offset])
        return self._list_response(query, rows, total)

    def dashboard(self, ctx):
        self._require(ctx, "viewer", "read")
        conn = self.db.connect()
        org = self._org(conn, ctx)
        today = date.today()
        month_start = today.replace(day=1).isoformat()
        balances = self._account_balances(conn, ctx)
        by_code = {b["code"]: b for b in balances}
        by_subtype = {}
        for item in balances:
            by_subtype[item["subtype"]] = by_subtype.get(
                item["subtype"], 0) + item["balance_cents"]
        month = self.profit_loss(ctx, {"from": [month_start],
                                       "to": [today.isoformat()]})
        open_bills = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(total_cents-paid_cents),0) "
            "FROM fin_bills WHERE org_id=? "
            "AND status IN ('open','partly_paid')",
            (ctx["org_id"],)).fetchone()
        overdue_bills = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(total_cents-paid_cents),0) "
            "FROM fin_bills WHERE org_id=? "
            "AND status IN ('open','partly_paid') AND due_date<?",
            (ctx["org_id"], today.isoformat())).fetchone()
        pending_expenses = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(base_total_cents),0) "
            "FROM fin_expenses WHERE org_id=? AND status='submitted'",
            (ctx["org_id"],)).fetchone()
        draft_journals = conn.execute(
            "SELECT COUNT(*) FROM fin_journals WHERE org_id=? "
            "AND status='draft'", (ctx["org_id"],)).fetchone()[0]
        unreconciled = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(amount_cents),0) "
            "FROM fin_bank_transactions WHERE org_id=? "
            "AND status='unreconciled'", (ctx["org_id"],)).fetchone()
        receivables = self.aged_receivables(ctx)
        top_expenses = sorted(
            month["expenses"], key=lambda x: -x["amount_cents"])[:5]
        return {
            "currency": org["currency"],
            "cash_cents": by_subtype.get("cash", 0),
            "bank_cents": by_subtype.get("bank", 0),
            "cash_and_bank_cents": by_subtype.get("cash", 0)
                + by_subtype.get("bank", 0),
            "receivable_ledger_cents": by_code.get("1100", {})
                .get("balance_cents", 0),
            "payable_ledger_cents": by_code.get("2000", {})
                .get("balance_cents", 0),
            "tax_payable_cents": by_code.get("2100", {})
                .get("balance_cents", 0),
            "month": {
                "from": month_start,
                "to": today.isoformat(),
                "revenue_cents": month["revenue_cents"],
                "expenses_cents": month["operating_expenses_cents"]
                    + month["cost_of_goods_sold_cents"],
                "net_profit_cents": month["net_profit_cents"],
            },
            "open_bills": {"count": open_bills[0],
                           "balance_cents": open_bills[1]},
            "overdue_bills": {"count": overdue_bills[0],
                              "balance_cents": overdue_bills[1]},
            "pending_expenses": {"count": pending_expenses[0],
                                 "total_cents": pending_expenses[1]},
            "draft_journals": draft_journals,
            "unreconciled_bank": {"count": unreconciled[0],
                                  "net_cents": unreconciled[1]},
            "receivables_due_cents": receivables["total_cents"],
            "unapplied_credit_cents":
                receivables["unapplied_credit_cents"],
            "top_expenses": top_expenses,
            "chart_seeded": bool(balances),
            "account_count": len(balances),
        }

    # ---------- routing ----------
    def handle(self, ctx, method, path, query, body):
        """Return a status and data pair, or None when unmatched."""
        if not path or not path.startswith("/api/finance"):
            return None
        rest = path[len("/api/finance"):]
        if rest and not rest.startswith("/"):
            return None
        query = query or {}
        body = self._body(body)
        method = (method or "GET").upper()

        simple_get = {
            "/dashboard": lambda: self.dashboard(ctx),
            "/overview": lambda: self.dashboard(ctx),
            "/accounts": lambda: self.list_accounts(ctx, query),
            "/periods": lambda: self.list_periods(ctx, query),
            "/journals": lambda: self.list_journals(ctx, query),
            "/expenses": lambda: self.list_expenses(ctx, query),
            "/bills": lambda: self.list_bills(ctx, query),
            "/supplier_payments":
                lambda: self.list_supplier_payments(ctx, query),
            "/credit_notes": lambda: self.list_credit_notes(ctx, query),
            "/bank_accounts": lambda: self.list_bank_accounts(ctx, query),
            "/recon_rules": lambda: self.list_recon_rules(ctx, query),
            "/tax_rates": lambda: self.list_tax_rates(ctx, query),
            "/tax_periods": lambda: self.list_tax_periods(ctx, query),
            "/tax_summary": lambda: self.tax_summary(ctx, query),
            "/budgets": lambda: self.list_budgets(ctx, query),
            "/currency_rates":
                lambda: self.list_currency_rates(ctx, query),
            "/reports/trial_balance":
                lambda: self.trial_balance(ctx, query),
            "/reports/profit_loss": lambda: self.profit_loss(ctx, query),
            "/reports/balance_sheet":
                lambda: self.balance_sheet(ctx, query),
            "/reports/cashflow": lambda: self.cashflow(ctx, query),
            "/reports/aged_payables":
                lambda: self.aged_payables(ctx, query),
            "/reports/aged_receivables":
                lambda: self.aged_receivables(ctx, query),
            "/reports/general_ledger":
                lambda: self.general_ledger(ctx, query),
        }
        if method == "GET" and rest in simple_get:
            return 200, simple_get[rest]()

        simple_post = {
            "/accounts": lambda: self.create_account(ctx, body),
            "/accounts/seed": lambda: self.seed_accounts(ctx),
            "/periods": lambda: self.create_period(ctx, body),
            "/periods/generate": lambda: self.generate_periods(ctx, body),
            "/journals": lambda: self.create_journal(ctx, body),
            "/opening_balances": lambda: self.opening_balances(ctx, body),
            "/expenses": lambda: self.create_expense(ctx, body),
            "/bills": lambda: self.create_bill(ctx, body),
            "/supplier_payments":
                lambda: self.create_supplier_payment(ctx, body),
            "/credit_notes": lambda: self.create_credit_note(ctx, body),
            "/bank_accounts": lambda: self.create_bank_account(ctx, body),
            "/recon_rules": lambda: self.create_recon_rule(ctx, body),
            "/tax_rates": lambda: self.create_tax_rate(ctx, body),
            "/tax_periods": lambda: self.create_tax_period(ctx, body),
            "/budgets": lambda: self.create_budget(ctx, body),
            "/currency_rates":
                lambda: self.create_currency_rate(ctx, body),
            "/currency/convert": lambda: self.convert_currency(ctx, body),
        }
        if method == "POST" and rest in simple_post:
            status = 200 if rest in ("/accounts/seed", "/periods/generate",
                                     "/currency/convert") else 201
            return status, simple_post[rest]()

        match = re.match(r"^/accounts/(\d+)(?:/(ledger))?$", rest)
        if match:
            account_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and action == "ledger":
                return 200, self.account_ledger(ctx, account_id, query)
            if method == "GET" and not action:
                self._require(ctx, "viewer", "read")
                return 200, self._row(self.db.connect(), "fin_accounts",
                                      ctx, account_id, "account")
            if method == "PATCH" and not action:
                return 200, self.update_account(ctx, account_id, body)
            return None

        match = re.match(
            r"^/periods/(\d+)/(lock|unlock|close)$", rest)
        if match and method == "POST":
            period_id, action = int(match.group(1)), match.group(2)
            if action == "lock":
                return 200, self.lock_period(ctx, period_id)
            if action == "unlock":
                return 200, self.unlock_period(ctx, period_id)
            return 200, self.close_period(ctx, period_id, body)

        match = re.match(
            r"^/journals/(\d+)(?:/(post|reverse|void))?$", rest)
        if match:
            journal_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                return 200, self.get_journal(ctx, journal_id)
            if method == "PATCH" and not action:
                return 200, self.update_journal(ctx, journal_id, body)
            if method == "POST" and action == "post":
                return 200, self.post_journal(ctx, journal_id)
            if method == "POST" and action == "reverse":
                return 201, self.reverse_journal(ctx, journal_id, body)
            if method == "POST" and action == "void":
                return 200, self.void_journal(ctx, journal_id)
            return None

        match = re.match(
            r"^/expenses/(\d+)(?:/(submit|approve|reject|pay|void))?$",
            rest)
        if match:
            expense_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                return 200, self.get_expense(ctx, expense_id)
            if method == "POST" and action:
                return 200, self._expense_transition(
                    ctx, expense_id, action, body)
            return None

        match = re.match(
            r"^/bills/(\d+)(?:/(approve|void|payments))?$", rest)
        if match:
            bill_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                return 200, self.get_bill(ctx, bill_id)
            if method == "POST" and action == "approve":
                return 200, self.approve_bill(ctx, bill_id)
            if method == "POST" and action == "void":
                return 200, self.void_bill(ctx, bill_id, body)
            if method == "POST" and action == "payments":
                return 201, self.pay_bill(ctx, bill_id, body)
            return None

        match = re.match(
            r"^/supplier_payments/(\d+)(?:/(allocate|void))?$", rest)
        if match:
            payment_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                self._require(ctx, "viewer", "read")
                return 200, self._payment_detail(
                    self.db.connect(), ctx, payment_id)
            if method == "POST" and action == "allocate":
                return 200, self.allocate_supplier_payment(
                    ctx, payment_id, body)
            if method == "POST" and action == "void":
                return 200, self.void_supplier_payment(
                    ctx, payment_id, body)
            return None

        match = re.match(
            r"^/credit_notes/(\d+)"
            r"(?:/(issue|apply|unapply|void))?$", rest)
        if match:
            credit_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                return 200, self.get_credit_note(ctx, credit_id)
            if method == "POST" and action == "issue":
                return 200, self.issue_credit_note(ctx, credit_id)
            if method == "POST" and action == "apply":
                return 200, self.apply_credit_note(ctx, credit_id, body)
            if method == "POST" and action == "unapply":
                return 200, self.unapply_credit_note(ctx, credit_id, body)
            if method == "POST" and action == "void":
                return 200, self.void_credit_note(ctx, credit_id, body)
            return None

        match = re.match(
            r"^/bank_accounts/(\d+)"
            r"(?:/(transactions|import|reconciliation|auto_match|"
            r"apply_rules))?$", rest)
        if match:
            bank_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                return 200, self.get_bank_account(ctx, bank_id)
            if method == "GET" and action == "transactions":
                return 200, self.list_bank_transactions(
                    ctx, bank_id, query)
            if method == "POST" and action == "transactions":
                return 201, self.create_bank_transaction(
                    ctx, bank_id, body)
            if method == "POST" and action == "import":
                return 200, self.import_bank_transactions(
                    ctx, bank_id, body)
            if method == "GET" and action == "reconciliation":
                return 200, self.bank_reconciliation(ctx, bank_id, query)
            if method == "POST" and action == "auto_match":
                return 200, self.auto_match_bank(ctx, bank_id, body)
            if method == "POST" and action == "apply_rules":
                return 200, self.apply_recon_rules(ctx, bank_id)
            return None

        match = re.match(
            r"^/bank_transactions/(\d+)"
            r"(?:/(suggestions|match|unmatch|ignore|restore|"
            r"categorise))?$", rest)
        if match:
            txn_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                self._require(ctx, "viewer", "read")
                return 200, self._row(
                    self.db.connect(), "fin_bank_transactions", ctx,
                    txn_id, "bank transaction")
            if method == "GET" and action == "suggestions":
                return 200, self.bank_match_suggestions(ctx, txn_id, query)
            if method == "POST" and action == "match":
                return 200, self.match_bank_transaction(ctx, txn_id, body)
            if method == "POST" and action == "unmatch":
                return 200, self.unmatch_bank_transaction(ctx, txn_id)
            if method == "POST" and action == "ignore":
                return 200, self.ignore_bank_transaction(ctx, txn_id)
            if method == "POST" and action == "restore":
                return 200, self.restore_bank_transaction(ctx, txn_id)
            if method == "POST" and action == "categorise":
                return 200, self.categorise_bank_transaction(
                    ctx, txn_id, body)
            return None

        match = re.match(r"^/recon_rules/(\d+)$", rest)
        if match and method == "PATCH":
            return 200, self.update_recon_rule(
                ctx, int(match.group(1)), body)

        match = re.match(r"^/tax_rates/(\d+)$", rest)
        if match and method == "PATCH":
            return 200, self.update_tax_rate(
                ctx, int(match.group(1)), body)

        match = re.match(
            r"^/tax_periods/(\d+)(?:/(file|pay|summary))?$", rest)
        if match:
            period_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and not action:
                return 200, self.get_tax_period(ctx, period_id)
            if method == "GET" and action == "summary":
                period = self.get_tax_period(ctx, period_id)
                return 200, period["summary"]
            if method == "POST" and action == "file":
                return 200, self.file_tax_period(ctx, period_id, body)
            if method == "POST" and action == "pay":
                return 200, self.pay_tax_period(ctx, period_id, body)
            return None

        match = re.match(
            r"^/budgets/(\d+)(?:/(approve|archive|variance))?$", rest)
        if match:
            budget_id, action = int(match.group(1)), match.group(2)
            if method == "GET" and action in (None, "variance"):
                return 200, self.get_budget(ctx, budget_id)
            if method == "POST" and action == "approve":
                return 200, self.approve_budget(ctx, budget_id)
            if method == "POST" and action == "archive":
                return 200, self.archive_budget(ctx, budget_id)
            return None

        match = re.match(
            r"^/sales_orders/(\d+)/(post_journal|receipts)$", rest)
        if match and method == "POST":
            order_id, action = int(match.group(1)), match.group(2)
            if action == "post_journal":
                return 201, self.post_sales_order(ctx, order_id, body)
            return 201, self.customer_receipt(ctx, order_id, body)

        match = re.match(r"^/purchase_orders/(\d+)/post_journal$", rest)
        if match and method == "POST":
            return 201, self.post_purchase_order(
                ctx, int(match.group(1)), body)

        return None
