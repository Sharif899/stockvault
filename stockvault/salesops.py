"""Sales operations for StockVault.

Quotes, pricing, promotions, credit control, returns, recurring orders,
delivery proof, commissions, segments, follow up tasks, backorders,
invoice documents and customer statements. Money is always integer cents.
Every write runs in one database transaction with an audit entry, and every
query is scoped to the organisation in the caller context.
"""

import json
import re
import sqlite3
from calendar import monthrange
from datetime import date, timedelta

from .app import ApiError, clean_date, clean_int, clean_text


SCHEMA = r"""
CREATE TABLE IF NOT EXISTS so_price_lists( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT '', discount_bps INTEGER NOT NULL DEFAULT 0 CHECK(discount_bps BETWEEN 0 AND 10000), priority INTEGER NOT NULL DEFAULT
    100, is_default INTEGER NOT NULL DEFAULT 0, starts_on TEXT, ends_on TEXT, active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES
    users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,name));
CREATE TABLE IF NOT EXISTS so_price_list_items( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, price_list_id INTEGER NOT NULL REFERENCES
    so_price_lists(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), min_qty INTEGER NOT NULL DEFAULT 1 CHECK(min_qty>0),
    unit_price_cents INTEGER NOT NULL CHECK(unit_price_cents>=0), UNIQUE(price_list_id,product_id,min_qty));
CREATE TABLE IF NOT EXISTS so_customer_pricing( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, customer_id INTEGER NOT NULL REFERENCES customers(id)
    ON DELETE CASCADE, tier TEXT NOT NULL DEFAULT '', price_list_id INTEGER REFERENCES so_price_lists(id), notes TEXT NOT NULL DEFAULT '', updated_at
    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,customer_id));
CREATE TABLE IF NOT EXISTS so_promotions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('percent','fixed','bogo')), value_bps INTEGER NOT NULL DEFAULT 0 CHECK(value_bps BETWEEN 0 AND 10000),
    value_cents INTEGER NOT NULL DEFAULT 0 CHECK(value_cents>=0), buy_qty INTEGER NOT NULL DEFAULT 0 CHECK(buy_qty>=0), get_qty INTEGER NOT NULL
    DEFAULT 0 CHECK(get_qty>=0), product_id INTEGER REFERENCES products(id), category TEXT NOT NULL DEFAULT '', segment_id INTEGER, min_subtotal_cents
    INTEGER NOT NULL DEFAULT 0 CHECK(min_subtotal_cents>=0), max_discount_cents INTEGER CHECK(max_discount_cents IS NULL OR max_discount_cents>=0),
    starts_on TEXT, ends_on TEXT, usage_limit INTEGER CHECK(usage_limit IS NULL OR usage_limit>0), per_customer_limit INTEGER CHECK(per_customer_limit
    IS NULL OR per_customer_limit>0), stackable INTEGER NOT NULL DEFAULT 1, priority INTEGER NOT NULL DEFAULT 100, coupon_required INTEGER NOT NULL
    DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_coupons( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, promotion_id INTEGER NOT NULL REFERENCES so_promotions(id) ON
    DELETE CASCADE, code TEXT NOT NULL, usage_limit INTEGER CHECK(usage_limit IS NULL OR usage_limit>0), per_customer_limit INTEGER
    CHECK(per_customer_limit IS NULL OR per_customer_limit>0), starts_on TEXT, ends_on TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT
    NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,code));
CREATE TABLE IF NOT EXISTS so_promotion_redemptions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, promotion_id INTEGER NOT NULL REFERENCES
    so_promotions(id), coupon_id INTEGER REFERENCES so_coupons(id), customer_id INTEGER REFERENCES customers(id), quote_id INTEGER, sales_order_id
    INTEGER REFERENCES sales_orders(id), discount_cents INTEGER NOT NULL CHECK(discount_cents>=0), created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_applied_promotions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, quote_id INTEGER, sales_order_id INTEGER REFERENCES
    sales_orders(id), promotion_id INTEGER NOT NULL REFERENCES so_promotions(id), coupon_id INTEGER REFERENCES so_coupons(id), code TEXT NOT NULL
    DEFAULT '', discount_cents INTEGER NOT NULL CHECK(discount_cents>=0), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_quotes( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, number TEXT NOT NULL
    DEFAULT '', customer_id INTEGER NOT NULL REFERENCES customers(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), price_list_id INTEGER
    REFERENCES so_price_lists(id), status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN
    ('draft','sent','accepted','rejected','expired','cancelled','converted')), subtotal_cents INTEGER NOT NULL DEFAULT 0, line_discount_cents INTEGER
    NOT NULL DEFAULT 0, promotion_cents INTEGER NOT NULL DEFAULT 0, discount_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0,
    total_cents INTEGER NOT NULL DEFAULT 0, valid_until TEXT, terms TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', converted_order_id
    INTEGER REFERENCES sales_orders(id), created_by INTEGER REFERENCES users(id), sent_at TEXT, decided_at TEXT, created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, UNIQUE(org_id,number));
CREATE TABLE IF NOT EXISTS so_quote_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, quote_id INTEGER NOT NULL REFERENCES so_quotes(id) ON
    DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK(qty>0), unit_price_cents INTEGER NOT NULL
    CHECK(unit_price_cents>=0), discount_bps INTEGER NOT NULL DEFAULT 0 CHECK(discount_bps BETWEEN 0 AND 10000), line_total_cents INTEGER NOT NULL
    DEFAULT 0, price_source TEXT NOT NULL DEFAULT 'product');
CREATE TABLE IF NOT EXISTS so_credit_profiles( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, customer_id INTEGER NOT NULL REFERENCES customers(id)
    ON DELETE CASCADE, limit_cents INTEGER NOT NULL DEFAULT 0 CHECK(limit_cents>=0), terms_days INTEGER NOT NULL DEFAULT 0 CHECK(terms_days>=0), tier
    TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended')), notes TEXT NOT NULL DEFAULT '',
    updated_by INTEGER REFERENCES users(id), updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,customer_id));
CREATE TABLE IF NOT EXISTS so_credit_holds( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, customer_id INTEGER NOT NULL REFERENCES customers(id) ON
    DELETE CASCADE, amount_cents INTEGER NOT NULL DEFAULT 0 CHECK(amount_cents>=0), block_orders INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','released','expired')), expires_on TEXT, created_by INTEGER REFERENCES users(id),
    released_by INTEGER REFERENCES users(id), released_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_returns( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, number TEXT NOT NULL
    DEFAULT '', sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), customer_id INTEGER REFERENCES customers(id), warehouse_id INTEGER NOT
    NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'requested' CHECK(status IN
    ('requested','approved','received','inspected','completed','rejected','cancelled')), reason TEXT NOT NULL DEFAULT '', resolution TEXT NOT NULL
    DEFAULT 'credit' CHECK(resolution IN ('credit','refund','none')), refund_cents INTEGER NOT NULL DEFAULT 0, credit_cents INTEGER NOT NULL DEFAULT
    0, created_by INTEGER REFERENCES users(id), approved_by INTEGER REFERENCES users(id), completed_at TEXT, created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, UNIQUE(org_id,number));
CREATE TABLE IF NOT EXISTS so_return_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, return_id INTEGER NOT NULL REFERENCES so_returns(id) ON
    DELETE CASCADE, sales_line_id INTEGER NOT NULL REFERENCES sales_lines(id), product_id INTEGER NOT NULL REFERENCES products(id), qty_requested
    INTEGER NOT NULL CHECK(qty_requested>0), qty_received INTEGER NOT NULL DEFAULT 0 CHECK(qty_received>=0), qty_restock INTEGER NOT NULL DEFAULT 0
    CHECK(qty_restock>=0), qty_quarantine INTEGER NOT NULL DEFAULT 0 CHECK(qty_quarantine>=0), qty_scrap INTEGER NOT NULL DEFAULT 0
    CHECK(qty_scrap>=0), unit_price_cents INTEGER NOT NULL DEFAULT 0, condition TEXT NOT NULL DEFAULT '', disposition TEXT NOT NULL DEFAULT '',
    restock_batch_id INTEGER REFERENCES batches(id), restock_lot TEXT NOT NULL DEFAULT '', expiry_date TEXT);
CREATE TABLE IF NOT EXISTS so_credit_notes( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, number TEXT NOT NULL DEFAULT '', customer_id INTEGER
    REFERENCES customers(id), sales_order_id INTEGER REFERENCES sales_orders(id), return_id INTEGER REFERENCES so_returns(id), amount_cents INTEGER
    NOT NULL CHECK(amount_cents>0), applied_cents INTEGER NOT NULL DEFAULT 0 CHECK(applied_cents>=0), status TEXT NOT NULL DEFAULT 'issued'
    CHECK(status IN ('issued','partly_applied','applied','void','expired')), issued_on TEXT NOT NULL, expires_on TEXT, created_by INTEGER REFERENCES
    users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,number));
CREATE TABLE IF NOT EXISTS so_refunds( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, customer_id INTEGER REFERENCES customers(id), sales_order_id
    INTEGER REFERENCES sales_orders(id), return_id INTEGER REFERENCES so_returns(id), amount_cents INTEGER NOT NULL CHECK(amount_cents>0), method TEXT
    NOT NULL, reference TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'recorded', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL
    DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,reference));
CREATE TABLE IF NOT EXISTS so_quarantine_items( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, return_line_id INTEGER REFERENCES
    so_return_lines(id), product_id INTEGER NOT NULL REFERENCES products(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), qty INTEGER NOT
    NULL CHECK(qty>0), status TEXT NOT NULL DEFAULT 'held' CHECK(status IN ('held','released','disposed')), lot TEXT NOT NULL DEFAULT '', note TEXT
    NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, closed_at TEXT);
CREATE TABLE IF NOT EXISTS so_recurring_orders( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, customer_id
    INTEGER NOT NULL REFERENCES customers(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), price_list_id INTEGER REFERENCES
    so_price_lists(id), name TEXT NOT NULL, frequency TEXT NOT NULL CHECK(frequency IN ('weekly','monthly','quarterly','yearly','custom')),
    interval_count INTEGER NOT NULL DEFAULT 1 CHECK(interval_count>0), custom_days INTEGER CHECK(custom_days IS NULL OR custom_days>0), next_run_on
    TEXT NOT NULL, anchor_day INTEGER NOT NULL DEFAULT 1, end_on TEXT, max_runs INTEGER CHECK(max_runs IS NULL OR max_runs>0), runs_done INTEGER NOT
    NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'order' CHECK(mode IN ('order','quote')), coupon_codes TEXT NOT NULL DEFAULT '[]', allow_backorder
    INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused','cancelled','completed')), note TEXT NOT NULL
    DEFAULT '', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_recurring_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, recurring_id INTEGER NOT NULL REFERENCES
    so_recurring_orders(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK(qty>0),
    unit_price_cents INTEGER CHECK(unit_price_cents IS NULL OR unit_price_cents>=0), discount_bps INTEGER NOT NULL DEFAULT 0 CHECK(discount_bps
    BETWEEN 0 AND 10000));
CREATE TABLE IF NOT EXISTS so_recurring_runs( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, recurring_id INTEGER NOT NULL REFERENCES
    so_recurring_orders(id) ON DELETE CASCADE, scheduled_for TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('created','failed','skipped')),
    quote_id INTEGER REFERENCES so_quotes(id), sales_order_id INTEGER REFERENCES sales_orders(id), error TEXT NOT NULL DEFAULT '', created_at TEXT NOT
    NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(recurring_id,scheduled_for));
CREATE TABLE IF NOT EXISTS so_delivery_notes( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, number TEXT NOT
    NULL DEFAULT '', sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), customer_id INTEGER REFERENCES customers(id), warehouse_id INTEGER
    NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN
    ('draft','dispatched','delivered','partly_delivered','failed','cancelled')), carrier TEXT NOT NULL DEFAULT '', tracking TEXT NOT NULL DEFAULT '',
    scheduled_on TEXT, address TEXT NOT NULL DEFAULT '', dispatched_at TEXT, delivered_at TEXT, received_by TEXT NOT NULL DEFAULT '', signature_ref
    TEXT NOT NULL DEFAULT '', pod_note TEXT NOT NULL DEFAULT '', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, UNIQUE(org_id,number));
CREATE TABLE IF NOT EXISTS so_delivery_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, delivery_id INTEGER NOT NULL REFERENCES
    so_delivery_notes(id) ON DELETE CASCADE, sales_line_id INTEGER NOT NULL REFERENCES sales_lines(id), product_id INTEGER NOT NULL REFERENCES
    products(id), qty_planned INTEGER NOT NULL CHECK(qty_planned>0), qty_delivered INTEGER NOT NULL DEFAULT 0 CHECK(qty_delivered>=0), condition TEXT
    NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS so_delivery_exceptions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, delivery_id INTEGER NOT NULL REFERENCES
    so_delivery_notes(id) ON DELETE CASCADE, delivery_line_id INTEGER REFERENCES so_delivery_lines(id), kind TEXT NOT NULL CHECK(kind IN
    ('damaged','shortage','refused','late','address','other')), qty INTEGER NOT NULL DEFAULT 0 CHECK(qty>=0), description TEXT NOT NULL, status TEXT
    NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved')), resolution TEXT NOT NULL DEFAULT '', return_id INTEGER REFERENCES so_returns(id),
    created_by INTEGER REFERENCES users(id), resolved_by INTEGER REFERENCES users(id), resolved_at TEXT, created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_commission_plans( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT
    NULL, basis TEXT NOT NULL DEFAULT 'revenue' CHECK(basis IN ('revenue','margin')), active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES
    users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,name));
CREATE TABLE IF NOT EXISTS so_commission_tiers( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, plan_id INTEGER NOT NULL REFERENCES
    so_commission_plans(id) ON DELETE CASCADE, threshold_cents INTEGER NOT NULL DEFAULT 0 CHECK(threshold_cents>=0), rate_bps INTEGER NOT NULL
    CHECK(rate_bps BETWEEN 0 AND 10000), UNIQUE(plan_id,threshold_cents));
CREATE TABLE IF NOT EXISTS so_commission_payouts( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
    period_start TEXT NOT NULL, period_end TEXT NOT NULL, total_cents INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN
    ('draft','approved','paid','cancelled')), reference TEXT NOT NULL DEFAULT '', created_by INTEGER REFERENCES users(id), approved_by INTEGER
    REFERENCES users(id), paid_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_commissions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, plan_id INTEGER NOT NULL REFERENCES
    so_commission_plans(id), user_id INTEGER NOT NULL REFERENCES users(id), sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), return_id
    INTEGER REFERENCES so_returns(id), kind TEXT NOT NULL DEFAULT 'accrual' CHECK(kind IN ('accrual','adjustment','clawback')), basis_cents INTEGER
    NOT NULL DEFAULT 0, amount_cents INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN
    ('pending','approved','paid','rejected','cancelled')), payout_id INTEGER REFERENCES so_commission_payouts(id), period TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE UNIQUE INDEX IF NOT EXISTS idx_so_commission_accrual ON so_commissions(org_id,plan_id,user_id,sales_order_id) WHERE kind='accrual';
CREATE TABLE IF NOT EXISTS so_segments( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'manual' CHECK(mode IN ('manual','rules')), rules TEXT NOT NULL DEFAULT '{}',
    active INTEGER NOT NULL DEFAULT 1, refreshed_at TEXT, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(org_id,name));
CREATE TABLE IF NOT EXISTS so_segment_members( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, segment_id INTEGER NOT NULL REFERENCES so_segments(id)
    ON DELETE CASCADE, customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE, source TEXT NOT NULL DEFAULT 'manual', added_at TEXT
    NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(segment_id,customer_id));
CREATE TABLE IF NOT EXISTS so_followups( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, customer_id INTEGER
    NOT NULL REFERENCES customers(id) ON DELETE CASCADE, assignee_id INTEGER REFERENCES users(id), title TEXT NOT NULL, details TEXT NOT NULL DEFAULT
    '', due_on TEXT, priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('low','normal','high','urgent')), status TEXT NOT NULL DEFAULT 'open'
    CHECK(status IN ('open','done','cancelled')), source_type TEXT NOT NULL DEFAULT '', source_id INTEGER, created_by INTEGER REFERENCES users(id),
    completed_by INTEGER REFERENCES users(id), completed_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_backorders( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, customer_id INTEGER
    REFERENCES customers(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), product_id INTEGER NOT NULL REFERENCES products(id),
    qty_ordered INTEGER NOT NULL CHECK(qty_ordered>0), qty_allocated INTEGER NOT NULL DEFAULT 0 CHECK(qty_allocated>=0), unit_price_cents INTEGER NOT
    NULL DEFAULT 0 CHECK(unit_price_cents>=0), priority INTEGER NOT NULL DEFAULT 100, promised_on TEXT, status TEXT NOT NULL DEFAULT 'open'
    CHECK(status IN ('open','partly_allocated','allocated','fulfilled','cancelled')), source_type TEXT NOT NULL DEFAULT 'manual', source_id INTEGER,
    sales_line_id INTEGER REFERENCES sales_lines(id), allocated_order_id INTEGER REFERENCES sales_orders(id), note TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS so_invoices( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, number TEXT NOT NULL
    DEFAULT '', sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), customer_id INTEGER REFERENCES customers(id), status TEXT NOT NULL
    DEFAULT 'issued' CHECK(status IN ('issued','void')), issued_on TEXT NOT NULL, due_on TEXT NOT NULL, subtotal_cents INTEGER NOT NULL DEFAULT 0,
    discount_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0, total_cents INTEGER NOT NULL DEFAULT 0, snapshot TEXT NOT NULL
    DEFAULT '{}', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,sales_order_id),
    UNIQUE(org_id,number));
CREATE TABLE IF NOT EXISTS so_statements( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, customer_id INTEGER NOT NULL REFERENCES customers(id),
    period_start TEXT NOT NULL, period_end TEXT NOT NULL, opening_cents INTEGER NOT NULL DEFAULT 0, closing_cents INTEGER NOT NULL DEFAULT 0, snapshot
    TEXT NOT NULL DEFAULT '{}', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_so_quotes_org_status ON so_quotes(org_id,status,valid_until);
CREATE INDEX IF NOT EXISTS idx_so_quotes_customer ON so_quotes(org_id,customer_id,id);
CREATE INDEX IF NOT EXISTS idx_so_price_items ON so_price_list_items(org_id,product_id,min_qty);
CREATE INDEX IF NOT EXISTS idx_so_promos_org ON so_promotions(org_id,active,priority);
CREATE INDEX IF NOT EXISTS idx_so_redemptions ON so_promotion_redemptions(org_id,promotion_id,customer_id);
CREATE INDEX IF NOT EXISTS idx_so_holds_customer ON so_credit_holds(org_id,customer_id,status);
CREATE INDEX IF NOT EXISTS idx_so_returns_order ON so_returns(org_id,sales_order_id,status);
CREATE INDEX IF NOT EXISTS idx_so_credit_notes_customer ON so_credit_notes(org_id,customer_id,status);
CREATE INDEX IF NOT EXISTS idx_so_recurring_due ON so_recurring_orders(org_id,status,next_run_on);
CREATE INDEX IF NOT EXISTS idx_so_delivery_order ON so_delivery_notes(org_id,sales_order_id,status);
CREATE INDEX IF NOT EXISTS idx_so_exceptions_open ON so_delivery_exceptions(org_id,status,id);
CREATE INDEX IF NOT EXISTS idx_so_commissions_user ON so_commissions(org_id,user_id,status,period);
CREATE INDEX IF NOT EXISTS idx_so_followups_due ON so_followups(org_id,status,due_on);
CREATE INDEX IF NOT EXISTS idx_so_backorders_open ON so_backorders(org_id,status,priority,id);
CREATE INDEX IF NOT EXISTS idx_so_invoices_customer ON so_invoices(org_id,customer_id,due_on);;;
"""


def _bps(amount, bps):
    """Rounded basis point share of a cent amount."""
    if amount <= 0 or bps <= 0:
        return 0
    return (amount * bps + 5000) // 10000


def _today(value=None):
    if value:
        return date.fromisoformat(clean_date(value, "date", required=True))
    return date.today()


def _add_months(day, months, anchor_day=None):
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    wanted = anchor_day or day.day
    return date(year, month, min(wanted, monthrange(year, month)[1]))


def _advance(day, frequency, interval, custom_days=None, anchor_day=None):
    if frequency == "weekly":
        return day + timedelta(days=7 * interval)
    if frequency == "monthly":
        return _add_months(day, interval, anchor_day)
    if frequency == "quarterly":
        return _add_months(day, 3 * interval, anchor_day)
    if frequency == "yearly":
        return _add_months(day, 12 * interval, anchor_day)
    if frequency == "custom":
        if not custom_days:
            raise ApiError(422, "custom days are required for a custom schedule")
        return day + timedelta(days=custom_days * interval)
    raise ApiError(422, "frequency is not allowed")


class SalesOpsService:
    def __init__(self, app):
        self.app = app
        self.db = app.db

    # ---------- shared helpers ----------
    def _require(self, ctx, role="viewer", scope="read"):
        self.app.require(ctx, role, scope)

    def _query_value(self, query, name, default=None):
        value = (query or {}).get(name, default)
        if isinstance(value, (list, tuple)):
            return value[0] if value else default
        return value

    def _pagination(self, query):
        normalised = {}
        for key, value in (query or {}).items():
            normalised[key] = value if isinstance(value, list) else [value]
        return self.app.pagination(normalised)

    def _list(self, query, sql, params, count_sql=None):
        limit, offset = self._pagination(query)
        rows = self.db.query(sql + " LIMIT ? OFFSET ?", tuple(params) + (limit, offset))
        if count_sql:
            total = self.db.one(count_sql, tuple(params))["n"]
        else:
            total = len(rows)
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def _get(self, conn, table, org_id, row_id, label="record"):
        row = conn.execute( "SELECT * FROM %s WHERE org_id=? AND id=?" % table, (org_id, row_id) ).fetchone()
        if not row:
            raise ApiError(404, label + " not found")
        return dict(row)

    def _get_read(self, table, org_id, row_id, label="record"):
        return self._get(self.db.connect(), table, org_id, row_id, label)

    def _choice(self, value, field, allowed, default=None):
        if value is None or value == "":
            value = default
        value = clean_text(value, field, max_len=60)
        if value not in allowed:
            raise ApiError(422, field + " is not allowed")
        return value

    def _bool(self, value, field, default=False):
        if value is None:
            return 1 if default else 0
        if isinstance(value, bool):
            return 1 if value else 0
        if value in (0, 1):
            return int(value)
        raise ApiError(422, field + " must be true or false")

    def _optional_int(self, value, field, minimum=0, maximum=10_000_000_000):
        if value is None or value == "":
            return None
        return clean_int(value, field, minimum, maximum)

    def _date_range(self, starts, ends):
        starts = clean_date(starts, "starts_on")
        ends = clean_date(ends, "ends_on")
        if starts and ends and ends < starts:
            raise ApiError(422, "ends_on must not be before starts_on")
        return starts, ends

    def _audit(self, conn, ctx, action, entity, entity_id, details=None):
        self.app.audit(conn, ctx["org_id"], ctx["user_id"], action, entity, entity_id, details or {})

    def _number(self, conn, table, row_id, prefix):
        number = "%s%06d" % (prefix, row_id)
        conn.execute("UPDATE %s SET number=? WHERE id=?" % table, (number, row_id))
        return number

    def _org(self, conn, org_id):
        row = conn.execute("SELECT * FROM orgs WHERE id=?", (org_id,)).fetchone()
        if not row:
            raise ApiError(404, "organisation not found")
        return dict(row)

    def _member(self, conn, org_id, user_id):
        row = conn.execute( """SELECT u.id,u.name,u.email,m.role FROM memberships m
               JOIN users u ON u.id=m.user_id WHERE m.org_id=? AND m.user_id=?""", (org_id, user_id)).fetchone()
        if not row:
            raise ApiError(422, "user is not a member of this organisation")
        return dict(row)

    def _body_lines(self, body, field="lines", maximum=200):
        lines = (body or {}).get(field)
        if not isinstance(lines, list) or not lines or len(lines) > maximum:
            raise ApiError(422, field + " are required")
        for line in lines:
            if not isinstance(line, dict):
                raise ApiError(422, field + " must be objects")
        return lines

    def _codes(self, body):
        raw = (body or {}).get("coupon_codes") or []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or len(raw) > 20:
            raise ApiError(422, "coupon codes must be a list")
        codes = []
        for item in raw:
            code = clean_text(item, "coupon code", max_len=80).upper()
            if code not in codes:
                codes.append(code)
        single = (body or {}).get("coupon_code")
        if single:
            code = clean_text(single, "coupon code", max_len=80).upper()
            if code not in codes:
                codes.append(code)
        return codes

    # ---------- price lists and pricing ----------
    def create_price_list(self, ctx, body):
        self._require(ctx, "manager", "write")
        name = clean_text(body.get("name"), "name", max_len=160)
        tier = clean_text(body.get("tier") or "", "tier", required=False, max_len=80)
        discount = clean_int(body.get("discount_bps", 0), "discount_bps", 0, 10000)
        priority = clean_int(body.get("priority", 100), "priority", 0, 100000)
        is_default = self._bool(body.get("is_default"), "is_default")
        active = self._bool(body.get("active"), "active", default=True)
        starts, ends = self._date_range(body.get("starts_on"), body.get("ends_on"))
        items = body.get("items") or []
        if not isinstance(items, list) or len(items) > 500:
            raise ApiError(422, "items must be a list")
        try:
            with self.db.tx() as conn:
                if is_default:
                    conn.execute("UPDATE so_price_lists SET is_default=0 WHERE org_id=?", (ctx["org_id"],))
                list_id = conn.execute( """INSERT INTO so_price_lists(org_id,name,tier,discount_bps,priority,
                       is_default,starts_on,ends_on,active,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], name, tier, discount, priority, is_default, starts, ends, active, ctx["user_id"])).lastrowid
                for item in items:
                    self._insert_price_item(conn, ctx, list_id, item)
                self._audit(conn, ctx, "salesops.price_list.created", "price_list", list_id, {"name": name, "tier": tier, "items": len(items)})
        except sqlite3.IntegrityError:
            raise ApiError(409, "that price list or item already exists")
        return self.price_list_detail(ctx, list_id)

    def _insert_price_item(self, conn, ctx, list_id, item):
        if not isinstance(item, dict):
            raise ApiError(422, "items must be objects")
        product_id = clean_int(item.get("product_id"), "product_id", 1)
        self._get(conn, "products", ctx["org_id"], product_id, "product")
        min_qty = clean_int(item.get("min_qty", 1), "min_qty", 1, 1000000)
        price = clean_int(item.get("unit_price_cents"), "unit_price_cents", 0)
        return conn.execute( """INSERT INTO so_price_list_items(org_id,price_list_id,product_id,min_qty,
               unit_price_cents) VALUES(?,?,?,?,?)""", (ctx["org_id"], list_id, product_id, min_qty, price)).lastrowid

    def add_price_item(self, ctx, list_id, body):
        self._require(ctx, "manager", "write")
        try:
            with self.db.tx() as conn:
                self._get(conn, "so_price_lists", ctx["org_id"], list_id, "price list")
                item_id = self._insert_price_item(conn, ctx, list_id, body)
                self._audit(conn, ctx, "salesops.price_item.created", "price_list", list_id, {"item_id": item_id})
        except sqlite3.IntegrityError:
            raise ApiError(409, "that quantity break already exists")
        return self.price_list_detail(ctx, list_id)

    def remove_price_item(self, ctx, list_id, item_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            self._get(conn, "so_price_lists", ctx["org_id"], list_id, "price list")
            cur = conn.execute( "DELETE FROM so_price_list_items WHERE org_id=? AND price_list_id=? AND id=?", (ctx["org_id"], list_id, item_id))
            if not cur.rowcount:
                raise ApiError(404, "price item not found")
            self._audit(conn, ctx, "salesops.price_item.removed", "price_list", list_id, {"item_id": item_id})
        return self.price_list_detail(ctx, list_id)

    def update_price_list(self, ctx, list_id, body):
        self._require(ctx, "manager", "write")
        updates, params = [], []
        if "name" in body:
            updates.append("name=?")
            params.append(clean_text(body.get("name"), "name", max_len=160))
        if "tier" in body:
            updates.append("tier=?")
            params.append(clean_text(body.get("tier") or "", "tier", required=False, max_len=80))
        if "discount_bps" in body:
            updates.append("discount_bps=?")
            params.append(clean_int(body.get("discount_bps"), "discount_bps", 0, 10000))
        if "priority" in body:
            updates.append("priority=?")
            params.append(clean_int(body.get("priority"), "priority", 0, 100000))
        if "active" in body:
            updates.append("active=?")
            params.append(self._bool(body.get("active"), "active"))
        if "starts_on" in body or "ends_on" in body:
            current = self._get_read("so_price_lists", ctx["org_id"], list_id, "price list")
            starts, ends = self._date_range(body.get("starts_on", current["starts_on"]), body.get("ends_on", current["ends_on"]))
            updates.extend(["starts_on=?", "ends_on=?"])
            params.extend([starts, ends])
        if not updates:
            raise ApiError(422, "nothing to update")
        try:
            with self.db.tx() as conn:
                self._get(conn, "so_price_lists", ctx["org_id"], list_id, "price list")
                if self._bool(body.get("is_default"), "is_default"):
                    conn.execute("UPDATE so_price_lists SET is_default=0 WHERE org_id=?", (ctx["org_id"],))
                    updates.append("is_default=1")
                conn.execute("UPDATE so_price_lists SET %s WHERE org_id=? AND id=?" % ",".join(updates), tuple(params) + (ctx["org_id"], list_id))
                self._audit(conn, ctx, "salesops.price_list.updated", "price_list", list_id, {"fields": sorted(body.keys())})
        except sqlite3.IntegrityError:
            raise ApiError(409, "that price list already exists")
        return self.price_list_detail(ctx, list_id)

    def list_price_lists(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT l.*,(SELECT COUNT(*) FROM so_price_list_items i
                 WHERE i.price_list_id=l.id) AS item_count
                 FROM so_price_lists l WHERE l.org_id=?"""
        params = [ctx["org_id"]]
        tier = self._query_value(query, "tier")
        if tier:
            sql += " AND l.tier=?"
            params.append(tier)
        active = self._query_value(query, "active")
        if active is not None and active != "":
            sql += " AND l.active=?"
            params.append(1 if str(active).lower() in ("1", "true", "yes") else 0)
        count = "SELECT COUNT(*) AS n FROM so_price_lists l WHERE l.org_id=?" + ( " AND l.tier=?" if tier else "") + (
            " AND l.active=?" if active is not None and active != "" else "")
        return self._list(query, sql + " ORDER BY l.priority,l.id", params, count)

    def price_list_detail(self, ctx, list_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_price_lists", ctx["org_id"], list_id, "price list")
        row["items"] = self.db.query( """SELECT i.*,p.sku,p.name AS product_name,p.price_cents AS base_price_cents
               FROM so_price_list_items i JOIN products p ON p.id=i.product_id WHERE i.org_id=? AND i.price_list_id=?
               ORDER BY p.name,i.min_qty""", (ctx["org_id"], list_id))
        row["customers"] = self.db.query( """SELECT cp.customer_id,c.name,cp.tier FROM so_customer_pricing cp
               JOIN customers c ON c.id=cp.customer_id WHERE cp.org_id=? AND cp.price_list_id=? ORDER BY c.name""", (ctx["org_id"], list_id))
        return row

    def assign_customer_pricing(self, ctx, customer_id, body):
        self._require(ctx, "manager", "write")
        tier = clean_text(body.get("tier") or "", "tier", required=False, max_len=80)
        list_id = self._optional_int(body.get("price_list_id"), "price_list_id", 1)
        notes = clean_text(body.get("notes") or "", "notes", required=False, max_len=500)
        with self.db.tx() as conn:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            if list_id:
                self._get(conn, "so_price_lists", ctx["org_id"], list_id, "price list")
            conn.execute( """INSERT INTO so_customer_pricing(org_id,customer_id,tier,price_list_id,notes)
                   VALUES(?,?,?,?,?) ON CONFLICT(org_id,customer_id) DO UPDATE SET tier=excluded.tier,
                   price_list_id=excluded.price_list_id,notes=excluded.notes, updated_at=CURRENT_TIMESTAMP""",
                (ctx["org_id"], customer_id, tier, list_id, notes))
            if tier:
                conn.execute( """INSERT INTO so_credit_profiles(org_id,customer_id,tier)
                       VALUES(?,?,?) ON CONFLICT(org_id,customer_id) DO UPDATE SET tier=excluded.tier""", (ctx["org_id"], customer_id, tier))
            self._audit(conn, ctx, "salesops.customer_pricing.assigned", "customer", customer_id, {"tier": tier, "price_list_id": list_id})
        return self.customer_pricing(ctx, customer_id)

    def customer_pricing(self, ctx, customer_id):
        self._require(ctx, "viewer", "read")
        customer = self._get_read("customers", ctx["org_id"], customer_id, "customer")
        row = self.db.one( """SELECT cp.*,l.name AS price_list_name FROM so_customer_pricing cp LEFT JOIN so_price_lists l ON l.id=cp.price_list_id
               WHERE cp.org_id=? AND cp.customer_id=?""", (ctx["org_id"], customer_id))
        return {"customer": customer, "pricing": row}

    def _list_in_date(self, price_list, on_date):
        if not price_list or not price_list["active"]:
            return False
        if price_list["starts_on"] and on_date.isoformat() < price_list["starts_on"]:
            return False
        if price_list["ends_on"] and on_date.isoformat() > price_list["ends_on"]:
            return False
        return True

    def _price_from_list(self, conn, org_id, price_list, product, qty, source):
        item = conn.execute( """SELECT * FROM so_price_list_items WHERE org_id=? AND price_list_id=?
               AND product_id=? AND min_qty<=? ORDER BY min_qty DESC LIMIT 1""", (org_id, price_list["id"], product["id"], qty)).fetchone()
        if item:
            return {"unit_price_cents": item["unit_price_cents"], "source": source,
                    "price_list_id": price_list["id"], "min_qty": item["min_qty"], "list_discount_bps": 0}
        if price_list["discount_bps"]:
            price = product["price_cents"] - _bps(product["price_cents"], price_list["discount_bps"])
            return {"unit_price_cents": price, "source": source, "price_list_id": price_list["id"], "min_qty": None,
                    "list_discount_bps": price_list["discount_bps"]}
        return None

    def resolve_price(self, conn, org_id, customer_id, product, qty, on_date, price_list_id=None):
        """Explicit list, then customer list, then tier list, then default."""
        if price_list_id:
            price_list = self._get(conn, "so_price_lists", org_id, price_list_id, "price list")
            if not self._list_in_date(price_list, on_date):
                raise ApiError(409, "price list is not active on that date")
            found = self._price_from_list(conn, org_id, price_list, product, qty, "explicit_list")
            if found:
                return found
            return {"unit_price_cents": product["price_cents"], "source": "product",
                    "price_list_id": price_list_id, "min_qty": None, "list_discount_bps": 0}
        assignment = None
        if customer_id:
            row = conn.execute( "SELECT * FROM so_customer_pricing WHERE org_id=? AND customer_id=?", (org_id, customer_id)).fetchone()
            assignment = dict(row) if row else None
        if assignment and assignment["price_list_id"]:
            row = conn.execute("SELECT * FROM so_price_lists WHERE org_id=? AND id=?", (org_id, assignment["price_list_id"])).fetchone()
            if row and self._list_in_date(dict(row), on_date):
                found = self._price_from_list(conn, org_id, dict(row), product, qty, "customer_list")
                if found:
                    return found
        tier = assignment["tier"] if assignment else ""
        if not tier and customer_id:
            row = conn.execute( "SELECT tier FROM so_credit_profiles WHERE org_id=? AND customer_id=?", (org_id, customer_id)).fetchone()
            tier = row["tier"] if row else ""
        if tier:
            rows = conn.execute( """SELECT * FROM so_price_lists WHERE org_id=? AND tier=? AND active=1
                   ORDER BY priority,id""", (org_id, tier)).fetchall()
            for row in rows:
                if self._list_in_date(dict(row), on_date):
                    found = self._price_from_list(conn, org_id, dict(row), product, qty, "tier_list")
                    if found:
                        return found
        rows = conn.execute( """SELECT * FROM so_price_lists WHERE org_id=? AND is_default=1 AND active=1
               ORDER BY priority,id""", (org_id,)).fetchall()
        for row in rows:
            if self._list_in_date(dict(row), on_date):
                found = self._price_from_list(conn, org_id, dict(row), product, qty, "default_list")
                if found:
                    return found
        return {"unit_price_cents": product["price_cents"], "source": "product", "price_list_id": None, "min_qty": None, "list_discount_bps": 0}

    def price_preview(self, ctx, body):
        self._require(ctx, "viewer", "read")
        customer_id = self._optional_int(body.get("customer_id"), "customer_id", 1)
        list_id = self._optional_int(body.get("price_list_id"), "price_list_id", 1)
        on_date = _today(body.get("on_date"))
        lines = self._body_lines(body)
        conn = self.db.connect()
        if customer_id:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
        priced = self._price_lines(conn, ctx["org_id"], customer_id, lines, on_date, list_id)
        subtotal = sum(line["qty"] * line["unit_price_cents"] for line in priced)
        line_discount = sum(line["gross_cents"] - line["line_total_cents"] for line in priced)
        return {"on_date": on_date.isoformat(), "lines": priced, "subtotal_cents": subtotal, "line_discount_cents": line_discount,
                "net_cents": subtotal - line_discount}

    def _price_lines(self, conn, org_id, customer_id, lines, on_date, list_id=None):
        priced = []
        for line in lines:
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            product = self._get(conn, "products", org_id, product_id, "product")
            if not product["active"]:
                raise ApiError(409, "product is not active")
            qty = clean_int(line.get("qty"), "qty", 1, 1000000)
            if line.get("unit_price_cents") is not None:
                price = clean_int(line.get("unit_price_cents"), "unit_price_cents", 0)
                source, used_list = "manual", list_id
            else:
                resolved = self.resolve_price(conn, org_id, customer_id, product, qty, on_date, list_id)
                price = resolved["unit_price_cents"]
                source, used_list = resolved["source"], resolved["price_list_id"]
            discount_bps = clean_int(line.get("discount_bps", 0), "discount_bps", 0, 10000)
            gross = qty * price
            discount = _bps(gross, discount_bps)
            priced.append({ "product_id": product_id, "sku": product["sku"],
                "name": product["name"], "category": product["category"], "qty": qty, "unit_price_cents": price,
                "discount_bps": discount_bps, "gross_cents": gross, "line_discount_cents": discount, "line_total_cents": gross - discount,
                "price_source": source, "price_list_id": used_list})
        return priced

    # ---------- promotions and coupons ----------
    def create_promotion(self, ctx, body):
        self._require(ctx, "manager", "write")
        name = clean_text(body.get("name"), "name", max_len=160)
        kind = self._choice(body.get("kind"), "kind", ("percent", "fixed", "bogo"))
        value_bps = clean_int(body.get("value_bps", 0), "value_bps", 0, 10000)
        value_cents = clean_int(body.get("value_cents", 0), "value_cents", 0)
        buy_qty = clean_int(body.get("buy_qty", 0), "buy_qty", 0, 1000000)
        get_qty = clean_int(body.get("get_qty", 0), "get_qty", 0, 1000000)
        if kind == "percent" and not value_bps:
            raise ApiError(422, "value_bps is required for a percent promotion")
        if kind == "fixed" and not value_cents:
            raise ApiError(422, "value_cents is required for a fixed promotion")
        if kind == "bogo" and (not buy_qty or not get_qty):
            raise ApiError(422, "buy_qty and get_qty are required for a bogo promotion")
        product_id = self._optional_int(body.get("product_id"), "product_id", 1)
        segment_id = self._optional_int(body.get("segment_id"), "segment_id", 1)
        category = clean_text(body.get("category") or "", "category", required=False, max_len=120)
        starts, ends = self._date_range(body.get("starts_on"), body.get("ends_on"))
        with self.db.tx() as conn:
            if product_id:
                self._get(conn, "products", ctx["org_id"], product_id, "product")
            if segment_id:
                self._get(conn, "so_segments", ctx["org_id"], segment_id, "segment")
            promo_id = conn.execute( """INSERT INTO so_promotions(org_id,name,kind,value_bps,value_cents,
                   buy_qty,get_qty,product_id,category,segment_id,min_subtotal_cents,
                   max_discount_cents,starts_on,ends_on,usage_limit,per_customer_limit, stackable,priority,coupon_required,active,created_by)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (ctx["org_id"], name, kind, value_bps, value_cents, buy_qty, get_qty,
                 product_id, category, segment_id, clean_int(body.get("min_subtotal_cents", 0), "min_subtotal_cents", 0),
                 self._optional_int(body.get("max_discount_cents"), "max_discount_cents", 0), starts, ends,
                 self._optional_int(body.get("usage_limit"), "usage_limit", 1),
                 self._optional_int(body.get("per_customer_limit"), "per_customer_limit", 1),
                 self._bool(body.get("stackable"), "stackable", default=True), clean_int(body.get("priority", 100), "priority", 0, 100000),
                 self._bool(body.get("coupon_required"), "coupon_required"),
                 self._bool(body.get("active"), "active", default=True), ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "salesops.promotion.created", "promotion", promo_id, {"name": name, "kind": kind})
        return self.promotion_detail(ctx, promo_id)

    def update_promotion(self, ctx, promo_id, body):
        self._require(ctx, "manager", "write")
        allowed = {"active": ("active", lambda v: self._bool(v, "active")),
                   "stackable": ("stackable", lambda v: self._bool(v, "stackable")), "priority": ("priority",
                                lambda v: clean_int(v, "priority", 0, 100000)), "usage_limit": ("usage_limit",
                                   lambda v: self._optional_int(v, "usage_limit", 1)), "max_discount_cents": (
                       "max_discount_cents", lambda v: self._optional_int(v, "max_discount_cents", 0))}
        updates, params = [], []
        for key, (column, clean) in allowed.items():
            if key in body:
                updates.append(column + "=?")
                params.append(clean(body[key]))
        if not updates:
            raise ApiError(422, "nothing to update")
        with self.db.tx() as conn:
            self._get(conn, "so_promotions", ctx["org_id"], promo_id, "promotion")
            conn.execute("UPDATE so_promotions SET %s WHERE org_id=? AND id=?" % ",".join(updates), tuple(params) + (ctx["org_id"], promo_id))
            self._audit(conn, ctx, "salesops.promotion.updated", "promotion", promo_id, {"fields": sorted(body.keys())})
        return self.promotion_detail(ctx, promo_id)

    def list_promotions(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT p.*,(SELECT COUNT(*) FROM so_promotion_redemptions r
                 WHERE r.promotion_id=p.id) AS redemption_count,
                 (SELECT COALESCE(SUM(discount_cents),0) FROM so_promotion_redemptions r
                 WHERE r.promotion_id=p.id) AS redeemed_cents
                 FROM so_promotions p WHERE p.org_id=?"""
        return self._list(query, sql + " ORDER BY p.priority,p.id", [ctx["org_id"]], "SELECT COUNT(*) AS n FROM so_promotions WHERE org_id=?")

    def promotion_detail(self, ctx, promo_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_promotions", ctx["org_id"], promo_id, "promotion")
        row["coupons"] = self.db.query( """SELECT c.*,(SELECT COUNT(*) FROM so_promotion_redemptions r
               WHERE r.coupon_id=c.id) AS redemption_count FROM so_coupons c
               WHERE c.org_id=? AND c.promotion_id=? ORDER BY c.code""", (ctx["org_id"], promo_id))
        usage = self.db.one( """SELECT COUNT(*) AS redemptions, COALESCE(SUM(discount_cents),0) AS discount_cents
               FROM so_promotion_redemptions WHERE org_id=? AND promotion_id=?""", (ctx["org_id"], promo_id))
        row.update(usage)
        return row

    def create_coupon(self, ctx, promo_id, body):
        self._require(ctx, "manager", "write")
        code = clean_text(body.get("code"), "code", max_len=80).upper()
        if not re.match(r"^[A-Z0-9_]+$", code):
            raise ApiError(422, "code may use letters numbers and underscores")
        starts, ends = self._date_range(body.get("starts_on"), body.get("ends_on"))
        try:
            with self.db.tx() as conn:
                self._get(conn, "so_promotions", ctx["org_id"], promo_id, "promotion")
                coupon_id = conn.execute( """INSERT INTO so_coupons(org_id,promotion_id,code,usage_limit,
                       per_customer_limit,starts_on,ends_on,active) VALUES(?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], promo_id, code, self._optional_int(body.get("usage_limit"), "usage_limit", 1),
                     self._optional_int(body.get("per_customer_limit"), "per_customer_limit", 1), starts, ends,
                     self._bool(body.get("active"), "active", default=True))).lastrowid
                self._audit(conn, ctx, "salesops.coupon.created", "coupon", coupon_id, {"promotion_id": promo_id, "code": code})
        except sqlite3.IntegrityError:
            raise ApiError(409, "that coupon code already exists")
        return self.promotion_detail(ctx, promo_id)

    def _redemption_counts(self, conn, org_id, promotion_id, coupon_id, customer_id):
        total = conn.execute( "SELECT COUNT(*) AS n FROM so_promotion_redemptions WHERE org_id=? AND promotion_id=?",
            (org_id, promotion_id)).fetchone()["n"]
        coupon_total = 0
        if coupon_id:
            coupon_total = conn.execute( "SELECT COUNT(*) AS n FROM so_promotion_redemptions WHERE org_id=? AND coupon_id=?",
                (org_id, coupon_id)).fetchone()["n"]
        customer_total = 0
        if customer_id:
            customer_total = conn.execute( """SELECT COUNT(*) AS n FROM so_promotion_redemptions
                   WHERE org_id=? AND promotion_id=? AND customer_id=?""", (org_id, promotion_id, customer_id)).fetchone()["n"]
        return total, coupon_total, customer_total

    def _promo_eligible_lines(self, promo, priced):
        eligible = []
        for index, line in enumerate(priced):
            if promo["product_id"] and line["product_id"] != promo["product_id"]:
                continue
            if promo["category"] and line["category"] != promo["category"]:
                continue
            eligible.append(index)
        return eligible

    def _promo_discount(self, promo, priced, remaining):
        indexes = self._promo_eligible_lines(promo, priced)
        eligible_remaining = sum(remaining[i] for i in indexes)
        if eligible_remaining <= 0:
            return 0, indexes
        if promo["kind"] == "percent":
            discount = _bps(eligible_remaining, promo["value_bps"])
        elif promo["kind"] == "fixed":
            discount = min(promo["value_cents"], eligible_remaining)
        else:
            qty = sum(priced[i]["qty"] for i in indexes)
            group = promo["buy_qty"] + promo["get_qty"]
            free_units = (qty // group) * promo["get_qty"] if group else 0
            if not free_units:
                return 0, indexes
            unit_values = []
            for i in indexes:
                unit = priced[i]["line_total_cents"] // priced[i]["qty"]
                unit_values.extend([unit] * min(priced[i]["qty"], free_units))
            unit_values.sort()
            discount = sum(unit_values[:free_units])
        discount = min(discount, eligible_remaining)
        if promo["max_discount_cents"] is not None:
            discount = min(discount, promo["max_discount_cents"])
        return discount, indexes

    def _apply_promo_set(self, candidates, priced, cap_cents):
        remaining = [line["line_total_cents"] for line in priced]
        applied = []
        total = 0
        for promo, coupon in candidates:
            if cap_cents is not None and total >= cap_cents:
                break
            discount, indexes = self._promo_discount(promo, priced, remaining)
            if cap_cents is not None:
                discount = min(discount, cap_cents - total)
            if discount <= 0:
                continue
            left = discount
            for index in indexes:
                take = min(left, remaining[index])
                remaining[index] -= take
                left -= take
                if not left:
                    break
            total += discount
            applied.append({"promotion_id": promo["id"], "name": promo["name"], "kind": promo["kind"],
                            "coupon_id": coupon["id"] if coupon else None, "code": coupon["code"] if coupon else "",
                            "discount_cents": discount, "stackable": bool(promo["stackable"])})
        return applied, total

    def evaluate_promotions(self, conn, org_id, customer_id, priced, codes, on_date, cap_cents=None, cap_bps=None, strict_codes=True):
        net = sum(line["line_total_cents"] for line in priced)
        caps = [net]
        if cap_cents is not None:
            caps.append(clean_int(cap_cents, "max_promotion_cents", 0))
        if cap_bps is not None:
            caps.append(_bps(net, clean_int(cap_bps, "max_promotion_bps", 0, 10000)))
        cap = min(caps)
        coupon_by_promo = {}
        for code in codes:
            row = conn.execute( """SELECT c.*,p.active AS promo_active FROM so_coupons c JOIN so_promotions p ON p.id=c.promotion_id
                   WHERE c.org_id=? AND c.code=?""", (org_id, code)).fetchone()
            if not row:
                if strict_codes:
                    raise ApiError(422, "coupon code is not valid")
                continue
            coupon = dict(row)
            if not coupon["active"] or not coupon["promo_active"]:
                raise ApiError(409, "coupon is not active")
            if coupon["starts_on"] and on_date.isoformat() < coupon["starts_on"]:
                raise ApiError(409, "coupon is not active yet")
            if coupon["ends_on"] and on_date.isoformat() > coupon["ends_on"]:
                raise ApiError(409, "coupon has expired")
            coupon_by_promo[coupon["promotion_id"]] = coupon
        rows = conn.execute( "SELECT * FROM so_promotions WHERE org_id=? AND active=1 ORDER BY priority,id", (org_id,)).fetchall()
        candidates = []
        for row in rows:
            promo = dict(row)
            coupon = coupon_by_promo.get(promo["id"])
            if promo["coupon_required"] and not coupon:
                continue
            if promo["starts_on"] and on_date.isoformat() < promo["starts_on"]:
                if coupon:
                    raise ApiError(409, "promotion is not active yet")
                continue
            if promo["ends_on"] and on_date.isoformat() > promo["ends_on"]:
                if coupon:
                    raise ApiError(409, "promotion has expired")
                continue
            if net < promo["min_subtotal_cents"]:
                if coupon:
                    raise ApiError(409, "order does not reach the promotion minimum")
                continue
            if promo["segment_id"]:
                member = False
                if customer_id:
                    member = bool(conn.execute( """SELECT id FROM so_segment_members WHERE org_id=? AND segment_id=? AND customer_id=?""",
                        (org_id, promo["segment_id"], customer_id)).fetchone())
                if not member:
                    if coupon:
                        raise ApiError(409, "customer is not in the promotion segment")
                    continue
            total_used, coupon_used, customer_used = self._redemption_counts(
                conn, org_id, promo["id"], coupon["id"] if coupon else None, customer_id)
            limits = [(promo["usage_limit"], total_used), (promo["per_customer_limit"], customer_used)]
            if coupon:
                limits.extend([(coupon["usage_limit"], coupon_used), (coupon["per_customer_limit"], customer_used)])
            exhausted = any(limit is not None and used >= limit for limit, used in limits)
            if exhausted:
                if coupon:
                    raise ApiError(409, "coupon usage limit has been reached")
                continue
            candidates.append((promo, coupon))
        stackable = [item for item in candidates if item[0]["stackable"]]
        single = [item for item in candidates if not item[0]["stackable"]]
        best_applied, best_total = self._apply_promo_set(stackable, priced, cap)
        for item in single:
            applied, total = self._apply_promo_set([item], priced, cap)
            if total > best_total:
                best_applied, best_total = applied, total
        return {"applied": best_applied, "discount_cents": best_total, "net_before_promotions_cents": net, "cap_cents": cap}

    def promotion_preview(self, ctx, body):
        self._require(ctx, "viewer", "read")
        customer_id = self._optional_int(body.get("customer_id"), "customer_id", 1)
        list_id = self._optional_int(body.get("price_list_id"), "price_list_id", 1)
        on_date = _today(body.get("on_date"))
        conn = self.db.connect()
        if customer_id:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
        priced = self._price_lines(conn, ctx["org_id"], customer_id, self._body_lines(body), on_date, list_id)
        result = self.evaluate_promotions( conn, ctx["org_id"], customer_id, priced, self._codes(body), on_date,
            body.get("max_promotion_cents"), body.get("max_promotion_bps"))
        result["lines"] = priced
        result["net_cents"] = result["net_before_promotions_cents"] - result["discount_cents"]
        return result

    def _record_promotions(self, conn, org_id, customer_id, applied, quote_id=None, sales_order_id=None, redeem=False):
        for item in applied:
            conn.execute( """INSERT INTO so_applied_promotions(org_id,quote_id,sales_order_id,
                   promotion_id,coupon_id,code,discount_cents) VALUES(?,?,?,?,?,?,?)""", (org_id, quote_id, sales_order_id, item["promotion_id"],
                 item["coupon_id"], item["code"], item["discount_cents"]))
            if redeem:
                conn.execute( """INSERT INTO so_promotion_redemptions(org_id,promotion_id,coupon_id,
                       customer_id,quote_id,sales_order_id,discount_cents) VALUES(?,?,?,?,?,?,?)""",
                    (org_id, item["promotion_id"], item["coupon_id"], customer_id, quote_id, sales_order_id, item["discount_cents"]))

    # ---------- customer credit ----------
    def set_credit_profile(self, ctx, customer_id, body):
        self._require(ctx, "manager", "write")
        limit = clean_int(body.get("limit_cents"), "limit_cents", 0)
        terms = clean_int(body.get("terms_days", 0), "terms_days", 0, 3650)
        tier = clean_text(body.get("tier") or "", "tier", required=False, max_len=80)
        status = self._choice(body.get("status"), "status", ("active", "suspended"), default="active")
        notes = clean_text(body.get("notes") or "", "notes", required=False, max_len=500)
        with self.db.tx() as conn:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            conn.execute( """INSERT INTO so_credit_profiles(org_id,customer_id,limit_cents,terms_days,
                   tier,status,notes,updated_by) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(org_id,customer_id) DO UPDATE SET
                   limit_cents=excluded.limit_cents,terms_days=excluded.terms_days, tier=excluded.tier,status=excluded.status,notes=excluded.notes,
                   updated_by=excluded.updated_by,updated_at=CURRENT_TIMESTAMP""",
                (ctx["org_id"], customer_id, limit, terms, tier, status, notes, ctx["user_id"]))
            if tier:
                conn.execute( """INSERT INTO so_customer_pricing(org_id,customer_id,tier)
                       VALUES(?,?,?) ON CONFLICT(org_id,customer_id) DO UPDATE SET tier=excluded.tier""", (ctx["org_id"], customer_id, tier))
            self._audit(conn, ctx, "salesops.credit_profile.saved", "customer",
                        customer_id, {"limit_cents": limit, "terms_days": terms, "status": status})
        return self.credit_status(ctx, customer_id)

    def exposure(self, conn, org_id, customer_id, on_date=None):
        on_date = on_date or date.today()
        orders = conn.execute( """SELECT COALESCE(SUM(total_cents-paid_cents),0) AS amount,COUNT(*) AS n
               FROM sales_orders WHERE org_id=? AND customer_id=? AND status<>'cancelled'
               AND total_cents>paid_cents""", (org_id, customer_id)).fetchone()
        quotes = conn.execute( """SELECT COALESCE(SUM(total_cents),0) AS amount,COUNT(*) AS n
               FROM so_quotes WHERE org_id=? AND customer_id=? AND status='accepted'""", (org_id, customer_id)).fetchone()
        holds = conn.execute( """SELECT COALESCE(SUM(amount_cents),0) AS amount,COUNT(*) AS n,
               COALESCE(SUM(block_orders),0) AS blocking FROM so_credit_holds
               WHERE org_id=? AND customer_id=? AND status='active' AND (expires_on IS NULL OR expires_on>=?)""",
            (org_id, customer_id, on_date.isoformat())).fetchone()
        credit = conn.execute( """SELECT COALESCE(SUM(amount_cents-applied_cents),0) AS amount
               FROM so_credit_notes WHERE org_id=? AND customer_id=? AND status IN ('issued','partly_applied')
               AND (expires_on IS NULL OR expires_on>=?)""", (org_id, customer_id, on_date.isoformat())).fetchone()
        total = orders["amount"] + quotes["amount"] + holds["amount"] - credit["amount"]
        return {"open_orders_cents": orders["amount"], "open_order_count": orders["n"],
                "accepted_quotes_cents": quotes["amount"], "accepted_quote_count": quotes["n"],
                "holds_cents": holds["amount"], "hold_count": holds["n"], "blocking_holds": holds["blocking"],
                "unapplied_credit_cents": credit["amount"], "exposure_cents": max(total, 0)}

    def credit_check(self, conn, org_id, customer_id, additional_cents=0, on_date=None, raise_on_block=False):
        on_date = on_date or date.today()
        if not customer_id:
            result = {"controlled": False, "allowed": True, "limit_cents": None, "available_cents": None, "additional_cents": additional_cents,
                      "exposure": None, "reason": "no customer"}
            return result
        row = conn.execute( "SELECT * FROM so_credit_profiles WHERE org_id=? AND customer_id=?", (org_id, customer_id)).fetchone()
        exposure = self.exposure(conn, org_id, customer_id, on_date)
        if not row:
            return {"controlled": False, "allowed": not exposure["blocking_holds"], "limit_cents": None, "available_cents": None,
                    "additional_cents": additional_cents, "exposure": exposure,
                    "reason": "blocking hold" if exposure["blocking_holds"] else "no credit profile"}
        profile = dict(row)
        available = profile["limit_cents"] - exposure["exposure_cents"]
        allowed = True
        reason = "within limit"
        if profile["status"] == "suspended" and additional_cents > 0:
            allowed, reason = False, "credit is suspended"
        elif exposure["blocking_holds"] and additional_cents > 0:
            allowed, reason = False, "a blocking credit hold is active"
        elif additional_cents > available:
            allowed, reason = False, "credit limit would be exceeded"
        result = {"controlled": True, "allowed": allowed, "limit_cents": profile["limit_cents"],
                  "available_cents": available, "additional_cents": additional_cents, "terms_days": profile["terms_days"], "tier": profile["tier"],
                  "status": profile["status"], "exposure": exposure, "reason": reason}
        if raise_on_block and not allowed:
            raise ApiError(409, reason)
        return result

    def credit_status(self, ctx, customer_id, query=None):
        self._require(ctx, "viewer", "read")
        customer = self._get_read("customers", ctx["org_id"], customer_id, "customer")
        on_date = _today(self._query_value(query, "on_date"))
        conn = self.db.connect()
        profile_row = conn.execute( "SELECT * FROM so_credit_profiles WHERE org_id=? AND customer_id=?", (ctx["org_id"], customer_id)).fetchone()
        holds = self.db.query( """SELECT * FROM so_credit_holds WHERE org_id=? AND customer_id=?
               ORDER BY id DESC LIMIT 50""", (ctx["org_id"], customer_id))
        check = self.credit_check(conn, ctx["org_id"], customer_id, 0, on_date)
        aging = self._aging(conn, ctx["org_id"], customer_id, on_date)
        return {"customer": customer, "profile": dict(profile_row) if profile_row else None, "check": check, "holds": holds, "aging": aging}

    def credit_check_endpoint(self, ctx, customer_id, body):
        self._require(ctx, "viewer", "read")
        self._get_read("customers", ctx["org_id"], customer_id, "customer")
        additional = clean_int(body.get("additional_cents", 0), "additional_cents", 0)
        return self.credit_check(self.db.connect(), ctx["org_id"], customer_id, additional, _today(body.get("on_date")))

    def place_credit_hold(self, ctx, customer_id, body):
        self._require(ctx, "manager", "write")
        amount = clean_int(body.get("amount_cents", 0), "amount_cents", 0)
        block = self._bool(body.get("block_orders"), "block_orders")
        if not amount and not block:
            raise ApiError(422, "amount_cents or block_orders is required")
        reason = clean_text(body.get("reason"), "reason", max_len=500)
        expires = clean_date(body.get("expires_on"), "expires_on")
        with self.db.tx() as conn:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            hold_id = conn.execute( """INSERT INTO so_credit_holds(org_id,customer_id,amount_cents,
                   block_orders,reason,expires_on,created_by) VALUES(?,?,?,?,?,?,?)""",
                (ctx["org_id"], customer_id, amount, block, reason, expires, ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "salesops.credit_hold.placed", "credit_hold", hold_id,
                        {"customer_id": customer_id, "amount_cents": amount, "block_orders": bool(block)})
        return self.credit_status(ctx, customer_id)

    def release_credit_hold(self, ctx, hold_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            hold = self._get(conn, "so_credit_holds", ctx["org_id"], hold_id, "credit hold")
            if hold["status"] != "active":
                raise ApiError(409, "credit hold is not active")
            conn.execute( """UPDATE so_credit_holds SET status='released',released_by=?,
                   released_at=CURRENT_TIMESTAMP WHERE id=?""", (ctx["user_id"], hold_id))
            self._audit(conn, ctx, "salesops.credit_hold.released", "credit_hold", hold_id, {"customer_id": hold["customer_id"]})
            customer_id = hold["customer_id"]
        return self.credit_status(ctx, customer_id)

    def expire_credit_holds(self, ctx, body):
        self._require(ctx, "manager", "write")
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            cur = conn.execute( """UPDATE so_credit_holds SET status='expired' WHERE org_id=? AND status='active' AND expires_on IS NOT NULL
                   AND expires_on<?""", (ctx["org_id"], on_date.isoformat()))
            count = cur.rowcount
            self._audit(conn, ctx, "salesops.credit_holds.expired", "credit_hold", None, {"count": count, "on_date": on_date.isoformat()})
        return {"expired": count, "on_date": on_date.isoformat()}

    def _aging(self, conn, org_id, customer_id, on_date):
        profile = conn.execute( "SELECT terms_days FROM so_credit_profiles WHERE org_id=? AND customer_id=?", (org_id, customer_id)).fetchone()
        terms = profile["terms_days"] if profile else 0
        rows = conn.execute( """SELECT o.id,o.total_cents,o.paid_cents,o.created_at,i.due_on
               FROM sales_orders o LEFT JOIN so_invoices i ON i.sales_order_id=o.id AND i.status='issued'
               WHERE o.org_id=? AND o.customer_id=? AND o.status<>'cancelled' AND o.total_cents>o.paid_cents""", (org_id, customer_id)).fetchall()
        buckets = {"current_cents": 0, "days_1_30_cents": 0, "days_31_60_cents": 0, "days_61_90_cents": 0, "over_90_cents": 0, "total_cents": 0}
        for row in rows:
            balance = row["total_cents"] - row["paid_cents"]
            if row["due_on"]:
                due = date.fromisoformat(row["due_on"])
            else:
                created = date.fromisoformat(str(row["created_at"])[:10])
                due = created + timedelta(days=terms)
            overdue = (on_date - due).days
            if overdue <= 0:
                key = "current_cents"
            elif overdue <= 30:
                key = "days_1_30_cents"
            elif overdue <= 60:
                key = "days_31_60_cents"
            elif overdue <= 90:
                key = "days_61_90_cents"
            else:
                key = "over_90_cents"
            buckets[key] += balance
            buckets["total_cents"] += balance
        return buckets

    # ---------- quotes ----------
    def _quote_totals(self, conn, ctx, customer_id, priced, body, on_date):
        org = self._org(conn, ctx["org_id"])
        subtotal = sum(line["gross_cents"] for line in priced)
        line_discount = sum(line["line_discount_cents"] for line in priced)
        promo = self.evaluate_promotions( conn, ctx["org_id"], customer_id, priced, self._codes(body), on_date,
            body.get("max_promotion_cents"), body.get("max_promotion_bps"))
        discount = line_discount + promo["discount_cents"]
        taxable = subtotal - discount
        tax = _bps(taxable, org["tax_bps"])
        return {"subtotal_cents": subtotal, "line_discount_cents": line_discount,
                "promotion_cents": promo["discount_cents"], "discount_cents": discount, "tax_cents": tax,
                "total_cents": taxable + tax, "promotions": promo["applied"]}

    def create_quote(self, ctx, body):
        self._require(ctx, "staff", "write")
        customer_id = clean_int(body.get("customer_id"), "customer_id", 1)
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        list_id = self._optional_int(body.get("price_list_id"), "price_list_id", 1)
        valid_until = clean_date(body.get("valid_until"), "valid_until")
        on_date = _today(body.get("on_date"))
        if valid_until and valid_until < on_date.isoformat():
            raise ApiError(422, "valid_until must not be in the past")
        terms = clean_text(body.get("terms") or "", "terms", required=False, max_len=1000)
        note = clean_text(body.get("note") or "", "note", required=False, max_len=1000)
        with self.db.tx() as conn:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            self._get(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            priced = self._price_lines(conn, ctx["org_id"], customer_id, self._body_lines(body), on_date, list_id)
            totals = self._quote_totals(conn, ctx, customer_id, priced, body, on_date)
            quote_id = conn.execute( """INSERT INTO so_quotes(org_id,customer_id,warehouse_id,price_list_id,
                   subtotal_cents,line_discount_cents,promotion_cents,discount_cents,
                   tax_cents,total_cents,valid_until,terms,note,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], customer_id, warehouse_id, list_id, totals["subtotal_cents"], totals["line_discount_cents"],
                 totals["promotion_cents"], totals["discount_cents"],
                 totals["tax_cents"], totals["total_cents"], valid_until, terms, note, ctx["user_id"])).lastrowid
            self._number(conn, "so_quotes", quote_id, "Q")
            for line in priced:
                conn.execute( """INSERT INTO so_quote_lines(org_id,quote_id,product_id,qty,
                       unit_price_cents,discount_bps,line_total_cents,price_source) VALUES(?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], quote_id, line["product_id"], line["qty"],
                     line["unit_price_cents"], line["discount_bps"], line["line_total_cents"], line["price_source"]))
            self._record_promotions(conn, ctx["org_id"], customer_id, totals["promotions"], quote_id=quote_id)
            self._audit(conn, ctx, "salesops.quote.created", "quote", quote_id, {"customer_id": customer_id, "total_cents": totals["total_cents"]})
        return self.quote_detail(ctx, quote_id)

    def quote_detail(self, ctx, quote_id):
        self._require(ctx, "viewer", "read")
        quote = self._get_read("so_quotes", ctx["org_id"], quote_id, "quote")
        quote["lines"] = self.db.query( """SELECT l.*,p.sku,p.name FROM so_quote_lines l
               JOIN products p ON p.id=l.product_id WHERE l.org_id=? AND l.quote_id=? ORDER BY l.id""", (ctx["org_id"], quote_id))
        quote["promotions"] = self.db.query( """SELECT a.*,p.name FROM so_applied_promotions a
               JOIN so_promotions p ON p.id=a.promotion_id WHERE a.org_id=? AND a.quote_id=? ORDER BY a.id""", (ctx["org_id"], quote_id))
        quote["customer"] = self._get_read("customers", ctx["org_id"], quote["customer_id"], "customer")
        quote["credit"] = self.credit_check(self.db.connect(), ctx["org_id"], quote["customer_id"], quote["total_cents"])
        return quote

    def list_quotes(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT q.*,c.name AS customer_name,w.name AS warehouse_name
                 FROM so_quotes q JOIN customers c ON c.id=q.customer_id
                 JOIN warehouses w ON w.id=q.warehouse_id WHERE q.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_quotes q WHERE q.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND q.status=?"
            count += " AND q.status=?"
            params.append(status)
        customer_id = self._query_value(query, "customer_id")
        if customer_id:
            sql += " AND q.customer_id=?"
            count += " AND q.customer_id=?"
            params.append(clean_int(int(customer_id), "customer_id", 1))
        return self._list(query, sql + " ORDER BY q.id DESC", params, count)

    def quote_transition(self, ctx, quote_id, action, body=None):
        body = body or {}
        role = "manager" if action in ("cancel",) else "staff"
        self._require(ctx, role, "write")
        allowed = {"send": (("draft",), "sent"), "accept": (("sent", "draft"), "accepted"),
                   "reject": (("sent", "draft"), "rejected"), "cancel": (("draft", "sent", "accepted"), "cancelled"),
                   "expire": (("draft", "sent"), "expired")}
        if action not in allowed:
            raise ApiError(404, "quote action not found")
        from_status, to_status = allowed[action]
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            quote = self._get(conn, "so_quotes", ctx["org_id"], quote_id, "quote")
            if quote["status"] not in from_status:
                raise ApiError(409, "quote cannot move from %s to %s" % (quote["status"], to_status))
            if action in ("send", "accept") and quote["valid_until"] and quote["valid_until"] < on_date.isoformat():
                conn.execute("UPDATE so_quotes SET status='expired' WHERE id=?", (quote_id,))
                raise ApiError(409, "quote has expired")
            if action == "accept" and body.get("check_credit", True):
                self.credit_check(conn, ctx["org_id"], quote["customer_id"], quote["total_cents"], on_date, raise_on_block=True)
            updates = "status=?"
            params = [to_status]
            if action == "send":
                updates += ",sent_at=CURRENT_TIMESTAMP"
            if action in ("accept", "reject"):
                updates += ",decided_at=CURRENT_TIMESTAMP"
            conn.execute("UPDATE so_quotes SET %s WHERE id=?" % updates, tuple(params) + (quote_id,))
            self._audit(conn, ctx, "salesops.quote." + to_status, "quote", quote_id, {"from": quote["status"]})
        return self.quote_detail(ctx, quote_id)

    def expire_quotes(self, ctx, body):
        self._require(ctx, "staff", "write")
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            cur = conn.execute( """UPDATE so_quotes SET status='expired' WHERE org_id=? AND status IN ('draft','sent') AND valid_until IS NOT NULL
                   AND valid_until<?""", (ctx["org_id"], on_date.isoformat()))
            count = cur.rowcount
            self._audit(conn, ctx, "salesops.quotes.expired", "quote", None, {"count": count})
        return {"expired": count, "on_date": on_date.isoformat()}

    def clone_quote(self, ctx, quote_id, body):
        self._require(ctx, "staff", "write")
        source = self.quote_detail(ctx, quote_id)
        lines = [{"product_id": line["product_id"], "qty": line["qty"], "unit_price_cents": line["unit_price_cents"],
                  "discount_bps": line["discount_bps"]} for line in source["lines"]]
        payload = {"customer_id": body.get("customer_id", source["customer_id"]), "warehouse_id": body.get("warehouse_id", source["warehouse_id"]),
                   "price_list_id": source["price_list_id"], "lines": lines, "valid_until": body.get("valid_until"),
                   "terms": source["terms"], "note": source["note"], "coupon_codes": [p["code"] for p in source["promotions"] if p["code"]],
                   "on_date": body.get("on_date")}
        return self.create_quote(ctx, payload)

    def _reserve_for_lines(self, conn, ctx, order_id, warehouse_id, line_rows, allow_backorder, customer_id, source_type, source_id):
        balances = self.app.batch_balances(conn, ctx["org_id"], warehouse_id=warehouse_id)
        by_product = {}
        for batch in balances:
            by_product.setdefault(batch["product_id"], []).append(batch)
        today = date.today().isoformat()
        backorders = []
        fully_reserved = True
        for line in line_rows:
            remaining = line["qty"]
            for batch in by_product.get(line["product_id"], []):
                if not remaining:
                    break
                if batch["expiry_date"] and batch["expiry_date"] < today:
                    continue
                take = min(remaining, max(batch["available"], 0))
                if take > 0:
                    conn.execute( """INSERT INTO reservations(org_id,sales_order_id,sales_line_id, batch_id,qty) VALUES(?,?,?,?,?)""",
                        (ctx["org_id"], order_id, line["id"], batch["id"], take))
                    batch["available"] -= take
                    remaining -= take
            if remaining:
                fully_reserved = False
                if not allow_backorder:
                    raise ApiError(409, "not enough available stock for product %d" % line["product_id"])
                backorder_id = conn.execute( """INSERT INTO so_backorders(org_id,customer_id,warehouse_id,
                       product_id,qty_ordered,unit_price_cents,source_type,source_id,
                       sales_line_id,allocated_order_id,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], customer_id, warehouse_id, line["product_id"], remaining, line["unit_price_cents"], source_type, source_id,
                     line["id"], order_id, ctx["user_id"])).lastrowid
                backorders.append(backorder_id)
        return fully_reserved, backorders

    def _create_order_from_priced(self, conn, ctx, customer_id, warehouse_id, priced,
                                  totals, reserve=True, allow_backorder=False, source_type="manual", source_id=None):
        status = "draft"
        order_id = conn.execute( """INSERT INTO sales_orders(org_id,customer_id,warehouse_id,status,
               subtotal_cents,discount_cents,tax_cents,total_cents,created_by) VALUES(?,?,?,?,?,?,?,?,?)""",
            (ctx["org_id"], customer_id, warehouse_id, status, totals["subtotal_cents"], totals["discount_cents"], totals["tax_cents"],
             totals["total_cents"], ctx["user_id"])).lastrowid
        line_rows = []
        for line in priced:
            line_id = conn.execute( """INSERT INTO sales_lines(org_id,sales_order_id,product_id,qty,
                   unit_price_cents,discount_bps,line_total_cents) VALUES(?,?,?,?,?,?,?)""",
                (ctx["org_id"], order_id, line["product_id"], line["qty"],
                 line["unit_price_cents"], line["discount_bps"], line["line_total_cents"])).lastrowid
            line_rows.append(dict(line, id=line_id))
        backorders = []
        if reserve:
            fully, backorders = self._reserve_for_lines(
                conn, ctx, order_id, warehouse_id, line_rows, allow_backorder, customer_id, source_type, source_id)
            if fully:
                conn.execute("UPDATE sales_orders SET status='reserved' WHERE id=?", (order_id,))
                status = "reserved"
        return order_id, status, backorders

    def convert_quote(self, ctx, quote_id, body):
        self._require(ctx, "staff", "write")
        reserve = body.get("reserve", True)
        allow_backorder = bool(body.get("allow_backorder"))
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            quote = self._get(conn, "so_quotes", ctx["org_id"], quote_id, "quote")
            if quote["status"] not in ("accepted", "sent", "draft"):
                raise ApiError(409, "quote cannot be converted now")
            if quote["valid_until"] and quote["valid_until"] < on_date.isoformat():
                raise ApiError(409, "quote has expired")
            if body.get("check_credit", True):
                additional = 0 if quote["status"] == "accepted" else quote["total_cents"]
                check = self.credit_check(conn, ctx["org_id"], quote["customer_id"], additional, on_date)
                if not check["allowed"]:
                    raise ApiError(409, check["reason"])
            lines = [dict(r) for r in conn.execute( """SELECT l.*,p.category,p.sku,p.name FROM so_quote_lines l
                   JOIN products p ON p.id=l.product_id WHERE l.quote_id=? ORDER BY l.id""", (quote_id,)).fetchall()]
            for line in lines:
                line["gross_cents"] = line["qty"] * line["unit_price_cents"]
                line["line_discount_cents"] = line["gross_cents"] - line["line_total_cents"]
            applied = [dict(r) for r in conn.execute( """SELECT a.*,p.name,p.kind FROM so_applied_promotions a
                   JOIN so_promotions p ON p.id=a.promotion_id WHERE a.quote_id=?""", (quote_id,)).fetchall()]
            codes = [item["code"] for item in applied if item["code"]]
            if codes or applied:
                fresh = self.evaluate_promotions(conn, ctx["org_id"], quote["customer_id"], lines, codes, on_date)
                if fresh["discount_cents"] < quote["promotion_cents"]:
                    raise ApiError(409, "promotion is no longer available")
            totals = {"subtotal_cents": quote["subtotal_cents"], "discount_cents": quote["discount_cents"],
                      "tax_cents": quote["tax_cents"], "total_cents": quote["total_cents"]}
            order_id, status, backorders = self._create_order_from_priced( conn, ctx, quote["customer_id"], quote["warehouse_id"], lines, totals,
                reserve=bool(reserve), allow_backorder=allow_backorder, source_type="quote", source_id=quote_id)
            for item in applied:
                conn.execute( """INSERT INTO so_applied_promotions(org_id,sales_order_id,
                       promotion_id,coupon_id,code,discount_cents) VALUES(?,?,?,?,?,?)""",
                    (ctx["org_id"], order_id, item["promotion_id"], item["coupon_id"], item["code"], item["discount_cents"]))
                conn.execute( """INSERT INTO so_promotion_redemptions(org_id,promotion_id,coupon_id,
                       customer_id,quote_id,sales_order_id,discount_cents) VALUES(?,?,?,?,?,?,?)""",
                    (ctx["org_id"], item["promotion_id"], item["coupon_id"], quote["customer_id"], quote_id, order_id, item["discount_cents"]))
            conn.execute( """UPDATE so_quotes SET status='converted',converted_order_id=? WHERE id=?""", (order_id, quote_id))
            self._audit(conn, ctx, "salesops.quote.converted", "quote", quote_id,
                        {"sales_order_id": order_id, "status": status, "backorders": backorders})
        order = self.app.sales_order_detail(ctx, order_id)
        order["quote_id"] = quote_id
        order["backorder_ids"] = backorders
        return order

    def apply_promotions_to_order(self, ctx, order_id, body):
        self._require(ctx, "staff", "write")
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            order = self._get(conn, "sales_orders", ctx["org_id"], order_id, "sales order")
            if order["status"] in ("shipped", "cancelled"):
                raise ApiError(409, "promotions cannot change a shipped or cancelled order")
            if order["paid_cents"]:
                raise ApiError(409, "promotions cannot change a paid order")
            existing = conn.execute( "SELECT id FROM so_applied_promotions WHERE sales_order_id=?", (order_id,)).fetchone()
            if existing:
                raise ApiError(409, "promotions are already applied to this order")
            lines = [dict(r) for r in conn.execute( """SELECT l.*,p.category,p.sku,p.name FROM sales_lines l
                   JOIN products p ON p.id=l.product_id WHERE l.sales_order_id=? ORDER BY l.id""", (order_id,)).fetchall()]
            promo = self.evaluate_promotions( conn, ctx["org_id"], order["customer_id"], lines, self._codes(body),
                on_date, body.get("max_promotion_cents"), body.get("max_promotion_bps"))
            if not promo["discount_cents"]:
                raise ApiError(422, "no promotion applies to this order")
            org = self._org(conn, ctx["org_id"])
            discount = order["discount_cents"] + promo["discount_cents"]
            taxable = order["subtotal_cents"] - discount
            tax = _bps(taxable, org["tax_bps"])
            conn.execute( """UPDATE sales_orders SET discount_cents=?,tax_cents=?,total_cents=?,
                   version=version+1 WHERE id=?""", (discount, tax, taxable + tax, order_id))
            self._record_promotions(conn, ctx["org_id"], order["customer_id"], promo["applied"], sales_order_id=order_id, redeem=True)
            self._audit(conn, ctx, "salesops.order.promotions_applied", "sales_order", order_id, {"discount_cents": promo["discount_cents"]})
        result = self.app.sales_order_detail(ctx, order_id)
        result["promotions"] = promo["applied"]
        return result

    # ---------- returns, refunds and credit notes ----------
    def create_return(self, ctx, body):
        self._require(ctx, "staff", "write")
        order_id = clean_int(body.get("sales_order_id"), "sales_order_id", 1)
        reason = clean_text(body.get("reason") or "", "reason", required=False, max_len=500)
        resolution = self._choice(body.get("resolution"), "resolution", ("credit", "refund", "none"), default="credit")
        lines = self._body_lines(body)
        with self.db.tx() as conn:
            order = self._get(conn, "sales_orders", ctx["org_id"], order_id, "sales order")
            if order["status"] != "shipped":
                raise ApiError(409, "only a shipped order can be returned")
            return_id = conn.execute( """INSERT INTO so_returns(org_id,sales_order_id,customer_id,warehouse_id,
                   reason,resolution,created_by) VALUES(?,?,?,?,?,?,?)""", (ctx["org_id"], order_id, order["customer_id"], order["warehouse_id"],
                 reason, resolution, ctx["user_id"])).lastrowid
            self._number(conn, "so_returns", return_id, "RMA")
            seen = set()
            for item in lines:
                line_id = clean_int(item.get("sales_line_id"), "sales_line_id", 1)
                if line_id in seen:
                    raise ApiError(422, "each sales line may appear once")
                seen.add(line_id)
                qty = clean_int(item.get("qty"), "qty", 1, 1000000)
                line = conn.execute( """SELECT * FROM sales_lines WHERE org_id=? AND id=? AND sales_order_id=?""",
                    (ctx["org_id"], line_id, order_id)).fetchone()
                if not line:
                    raise ApiError(404, "sales line not found on this order")
                already = conn.execute( """SELECT COALESCE(SUM(rl.qty_requested),0) AS n
                       FROM so_return_lines rl JOIN so_returns r ON r.id=rl.return_id
                       WHERE rl.org_id=? AND rl.sales_line_id=? AND r.status NOT IN ('rejected','cancelled')""",
                    (ctx["org_id"], line_id)).fetchone()["n"]
                if already + qty > line["qty"]:
                    raise ApiError(409, "return quantity exceeds the quantity sold")
                conn.execute( """INSERT INTO so_return_lines(org_id,return_id,sales_line_id,
                       product_id,qty_requested,unit_price_cents,condition) VALUES(?,?,?,?,?,?,?)""",
                    (ctx["org_id"], return_id, line_id, line["product_id"], qty, line["unit_price_cents"],
                     clean_text(item.get("condition") or "", "condition", required=False, max_len=200)))
            self._audit(conn, ctx, "salesops.return.created", "return", return_id, {"sales_order_id": order_id, "lines": len(lines)})
        return self.return_detail(ctx, return_id)

    def return_detail(self, ctx, return_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_returns", ctx["org_id"], return_id, "return")
        row["lines"] = self.db.query( """SELECT rl.*,p.sku,p.name FROM so_return_lines rl
               JOIN products p ON p.id=rl.product_id WHERE rl.org_id=? AND rl.return_id=? ORDER BY rl.id""", (ctx["org_id"], return_id))
        row["credit_notes"] = self.db.query( "SELECT * FROM so_credit_notes WHERE org_id=? AND return_id=?", (ctx["org_id"], return_id))
        row["refunds"] = self.db.query( "SELECT * FROM so_refunds WHERE org_id=? AND return_id=?", (ctx["org_id"], return_id))
        row["quarantine"] = self.db.query( """SELECT q.* FROM so_quarantine_items q JOIN so_return_lines rl ON rl.id=q.return_line_id
               WHERE q.org_id=? AND rl.return_id=?""", (ctx["org_id"], return_id))
        return row

    def list_returns(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT r.*,c.name AS customer_name FROM so_returns r
                 LEFT JOIN customers c ON c.id=r.customer_id WHERE r.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_returns r WHERE r.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND r.status=?"
            count += " AND r.status=?"
            params.append(status)
        return self._list(query, sql + " ORDER BY r.id DESC", params, count)

    def return_transition(self, ctx, return_id, action, body=None):
        body = body or {}
        role = "manager" if action in ("approve", "reject") else "staff"
        self._require(ctx, role, "write")
        allowed = {"approve": (("requested",), "approved"), "reject": (("requested", "approved"), "rejected"),
                   "cancel": (("requested", "approved"), "cancelled")}
        if action not in allowed:
            raise ApiError(404, "return action not found")
        from_status, to_status = allowed[action]
        with self.db.tx() as conn:
            row = self._get(conn, "so_returns", ctx["org_id"], return_id, "return")
            if row["status"] not in from_status:
                raise ApiError(409, "return cannot move from %s to %s" % (row["status"], to_status))
            extra = ",approved_by=?" if action == "approve" else ""
            params = [to_status] + ([ctx["user_id"]] if action == "approve" else [])
            conn.execute("UPDATE so_returns SET status=?%s WHERE id=?" % extra, tuple(params) + (return_id,))
            self._audit(conn, ctx, "salesops.return." + to_status, "return", return_id, {"from": row["status"]})
        return self.return_detail(ctx, return_id)

    def receive_return(self, ctx, return_id, body):
        self._require(ctx, "staff", "write")
        lines = self._body_lines(body)
        with self.db.tx() as conn:
            row = self._get(conn, "so_returns", ctx["org_id"], return_id, "return")
            if row["status"] not in ("approved", "received"):
                raise ApiError(409, "only an approved return can be received")
            for item in lines:
                line_id = clean_int(item.get("return_line_id"), "return_line_id", 1)
                qty = clean_int(item.get("qty"), "qty", 0, 1000000)
                line = conn.execute( "SELECT * FROM so_return_lines WHERE org_id=? AND id=? AND return_id=?",
                    (ctx["org_id"], line_id, return_id)).fetchone()
                if not line:
                    raise ApiError(404, "return line not found")
                if line["qty_received"] + qty > line["qty_requested"]:
                    raise ApiError(409, "received quantity exceeds the authorised quantity")
                conn.execute( """UPDATE so_return_lines SET qty_received=qty_received+?,
                       condition=CASE WHEN ?<>'' THEN ? ELSE condition END WHERE id=?""",
                    (qty, clean_text(item.get("condition") or "", "condition", required=False, max_len=200),
                     clean_text(item.get("condition") or "", "condition", required=False, max_len=200), line_id))
            conn.execute("UPDATE so_returns SET status='received' WHERE id=?", (return_id,))
            self._audit(conn, ctx, "salesops.return.received", "return", return_id, {"lines": len(lines)})
        return self.return_detail(ctx, return_id)

    def inspect_return(self, ctx, return_id, body):
        self._require(ctx, "staff", "write")
        lines = self._body_lines(body)
        with self.db.tx() as conn:
            row = self._get(conn, "so_returns", ctx["org_id"], return_id, "return")
            if row["status"] not in ("received", "inspected"):
                raise ApiError(409, "only a received return can be inspected")
            for item in lines:
                line_id = clean_int(item.get("return_line_id"), "return_line_id", 1)
                restock = clean_int(item.get("qty_restock", 0), "qty_restock", 0, 1000000)
                quarantine = clean_int(item.get("qty_quarantine", 0), "qty_quarantine", 0, 1000000)
                scrap = clean_int(item.get("qty_scrap", 0), "qty_scrap", 0, 1000000)
                line = conn.execute( "SELECT * FROM so_return_lines WHERE org_id=? AND id=? AND return_id=?",
                    (ctx["org_id"], line_id, return_id)).fetchone()
                if not line:
                    raise ApiError(404, "return line not found")
                if restock + quarantine + scrap > line["qty_received"]:
                    raise ApiError(409, "inspected quantity exceeds the received quantity")
                batch_id = self._optional_int(item.get("batch_id"), "batch_id", 1)
                if batch_id:
                    batch = self._get(conn, "batches", ctx["org_id"], batch_id, "batch")
                    if batch["product_id"] != line["product_id"] or batch["warehouse_id"] != row["warehouse_id"]:
                        raise ApiError(422, "batch does not match the returned product")
                conn.execute( """UPDATE so_return_lines SET qty_restock=?,qty_quarantine=?,
                       qty_scrap=?,disposition=?,restock_batch_id=?,restock_lot=?, expiry_date=? WHERE id=?""",
                    (restock, quarantine, scrap, clean_text(item.get("disposition") or "", "disposition",
                                required=False, max_len=200), batch_id, clean_text(item.get("lot") or "", "lot", required=False, max_len=80),
                     clean_date(item.get("expiry_date"), "expiry_date"), line_id))
            conn.execute("UPDATE so_returns SET status='inspected' WHERE id=?", (return_id,))
            self._audit(conn, ctx, "salesops.return.inspected", "return", return_id, {"lines": len(lines)})
        return self.return_detail(ctx, return_id)

    def _return_value(self, conn, row, lines):
        order = self._get(conn, "sales_orders", row["org_id"], row["sales_order_id"], "sales order")
        net = 0
        for line in lines:
            sales_line = conn.execute("SELECT * FROM sales_lines WHERE id=?", (line["sales_line_id"],)).fetchone()
            accepted = line["qty_restock"] + line["qty_quarantine"] + line["qty_scrap"]
            if sales_line and sales_line["qty"]:
                net += (sales_line["line_total_cents"] * accepted) // sales_line["qty"]
        promotion_share = 0
        taxable = order["subtotal_cents"] - order["discount_cents"]
        if taxable > 0:
            applied = conn.execute( """SELECT COALESCE(SUM(discount_cents),0) AS n
                   FROM so_applied_promotions WHERE sales_order_id=?""", (order["id"],)).fetchone()["n"]
            if applied:
                promotion_share = (applied * net) // max( order["subtotal_cents"] - (order["discount_cents"] - applied), 1)
        net = max(net - promotion_share, 0)
        tax = 0
        if taxable > 0:
            tax = (order["tax_cents"] * net) // taxable
        return net + tax, order

    def complete_return(self, ctx, return_id, body):
        self._require(ctx, "manager", "write")
        resolution = None
        if body.get("resolution"):
            resolution = self._choice(body.get("resolution"), "resolution", ("credit", "refund", "none"))
        try:
            with self.db.tx() as conn:
                row = self._get(conn, "so_returns", ctx["org_id"], return_id, "return")
                if row["status"] != "inspected":
                    raise ApiError(409, "only an inspected return can be completed")
                resolution = resolution or row["resolution"]
                lines = [dict(r) for r in conn.execute( "SELECT * FROM so_return_lines WHERE return_id=? ORDER BY id", (return_id,)).fetchall()]
                accepted_total = sum(line["qty_restock"] + line["qty_quarantine"] + line["qty_scrap"] for line in lines)
                if not accepted_total:
                    raise ApiError(409, "inspect at least one received unit first")
                value, order = self._return_value(conn, row, lines)
                prior = conn.execute( """SELECT COALESCE(SUM(refund_cents+credit_cents),0) AS n
                       FROM so_returns WHERE org_id=? AND sales_order_id=? AND status='completed'""", (ctx["org_id"], order["id"])).fetchone()["n"]
                amount = body.get("amount_cents")
                amount = value if amount is None else clean_int(amount, "amount_cents", 0)
                if resolution == "none":
                    amount = 0
                if amount > value:
                    raise ApiError(409, "settlement exceeds the inspected return value")
                if prior + amount > order["total_cents"]:
                    raise ApiError(409, "settlement exceeds the order total")
                refund_id = credit_note_id = None
                if resolution == "refund" and amount:
                    prior_refunds = conn.execute( """SELECT COALESCE(SUM(amount_cents),0) AS n FROM so_refunds
                           WHERE org_id=? AND sales_order_id=?""", (ctx["org_id"], order["id"])).fetchone()["n"]
                    if amount > order["paid_cents"] - prior_refunds:
                        raise ApiError(409, "refund exceeds the amount paid")
                    method = clean_text(body.get("method") or "bank", "method", max_len=60)
                    reference = clean_text( body.get("reference") or ("REF%d" % return_id), "reference", max_len=120)
                    refund_id = conn.execute( """INSERT INTO so_refunds(org_id,customer_id,sales_order_id,
                           return_id,amount_cents,method,reference,created_by) VALUES(?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], row["customer_id"], order["id"], return_id, amount, method, reference, ctx["user_id"])).lastrowid
                if resolution == "credit" and amount:
                    issued = _today(body.get("on_date"))
                    expires = clean_date(body.get("credit_expires_on"), "credit_expires_on")
                    credit_note_id = conn.execute( """INSERT INTO so_credit_notes(org_id,customer_id,sales_order_id,
                           return_id,amount_cents,issued_on,expires_on,created_by) VALUES(?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], row["customer_id"], order["id"], return_id, amount, issued.isoformat(), expires, ctx["user_id"])).lastrowid
                    self._number(conn, "so_credit_notes", credit_note_id, "CN")
                for line in lines:
                    product = self._get(conn, "products", ctx["org_id"], line["product_id"], "product")
                    if line["qty_restock"]:
                        if line["restock_batch_id"]:
                            batch_id = line["restock_batch_id"]
                        else:
                            lot = line["restock_lot"] or ( "RMA%dL%d" % (return_id, line["id"]))
                            batch = self.app.get_or_create_batch( conn, ctx["org_id"], line["product_id"],
                                row["warehouse_id"], lot, line["expiry_date"], product["cost_cents"])
                            batch_id = batch["id"]
                        self.app.move_stock(conn, ctx, line["product_id"], row["warehouse_id"], batch_id,
                                            line["qty_restock"], "return_restock", "return", return_id)
                    if line["qty_quarantine"]:
                        conn.execute( """INSERT INTO so_quarantine_items(org_id,return_line_id,
                               product_id,warehouse_id,qty,lot,note) VALUES(?,?,?,?,?,?,?)""", (ctx["org_id"], line["id"], line["product_id"],
                             row["warehouse_id"], line["qty_quarantine"], line["restock_lot"], line["disposition"]))
                conn.execute( """UPDATE so_returns SET status='completed',resolution=?,
                       refund_cents=?,credit_cents=?,completed_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (resolution, amount if resolution == "refund" else 0, amount if resolution == "credit" else 0, return_id))
                self._clawback_commissions(conn, ctx, order, return_id, value)
                self._audit(conn, ctx, "salesops.return.completed", "return", return_id, {"resolution": resolution, "amount_cents": amount,
                             "refund_id": refund_id, "credit_note_id": credit_note_id})
        except sqlite3.IntegrityError:
            raise ApiError(409, "refund reference already used")
        return self.return_detail(ctx, return_id)

    def _clawback_commissions(self, conn, ctx, order, return_id, value):
        if not value or not order["total_cents"]:
            return
        rows = conn.execute( """SELECT * FROM so_commissions WHERE org_id=? AND sales_order_id=?
               AND kind='accrual' AND status IN ('pending','approved','paid')""", (ctx["org_id"], order["id"])).fetchall()
        for row in rows:
            share = (row["amount_cents"] * value) // order["total_cents"]
            if not share:
                continue
            if row["status"] == "paid":
                conn.execute( """INSERT INTO so_commissions(org_id,plan_id,user_id,sales_order_id,
                       return_id,kind,basis_cents,amount_cents,status,period,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], row["plan_id"], row["user_id"], order["id"],
                     return_id, "clawback", 0, -share, "pending", row["period"], "return clawback"))
            else:
                conn.execute( "UPDATE so_commissions SET amount_cents=amount_cents-? WHERE id=?", (share, row["id"]))

    def list_quarantine(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT q.*,p.sku,p.name AS product_name,w.name AS warehouse_name
                 FROM so_quarantine_items q JOIN products p ON p.id=q.product_id
                 JOIN warehouses w ON w.id=q.warehouse_id WHERE q.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_quarantine_items q WHERE q.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND q.status=?"
            count += " AND q.status=?"
            params.append(status)
        return self._list(query, sql + " ORDER BY q.id DESC", params, count)

    def quarantine_action(self, ctx, item_id, action, body):
        self._require(ctx, "manager", "write")
        if action not in ("release", "dispose"):
            raise ApiError(404, "quarantine action not found")
        with self.db.tx() as conn:
            item = self._get(conn, "so_quarantine_items", ctx["org_id"], item_id, "quarantine item")
            if item["status"] != "held":
                raise ApiError(409, "quarantine item is not held")
            if action == "release":
                product = self._get(conn, "products", ctx["org_id"], item["product_id"], "product")
                lot = clean_text(body.get("lot") or item["lot"] or ("Q%d" % item_id), "lot", max_len=80)
                batch = self.app.get_or_create_batch( conn, ctx["org_id"], item["product_id"], item["warehouse_id"], lot,
                    clean_date(body.get("expiry_date"), "expiry_date"), product["cost_cents"])
                self.app.move_stock(conn, ctx, item["product_id"], item["warehouse_id"],
                                    batch["id"], item["qty"], "quarantine_release", "quarantine", item_id)
                new_status = "released"
            else:
                new_status = "disposed"
            conn.execute( """UPDATE so_quarantine_items SET status=?,closed_at=CURRENT_TIMESTAMP WHERE id=?""", (new_status, item_id))
            self._audit(conn, ctx, "salesops.quarantine." + new_status, "quarantine", item_id, {"qty": item["qty"]})
        return self._get_read("so_quarantine_items", ctx["org_id"], item_id, "quarantine item")

    def list_credit_notes(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT n.*,c.name AS customer_name,
                 n.amount_cents-n.applied_cents AS remaining_cents
                 FROM so_credit_notes n LEFT JOIN customers c ON c.id=n.customer_id
                 WHERE n.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_credit_notes n WHERE n.org_id=?"
        customer_id = self._query_value(query, "customer_id")
        if customer_id:
            sql += " AND n.customer_id=?"
            count += " AND n.customer_id=?"
            params.append(int(customer_id))
        status = self._query_value(query, "status")
        if status:
            sql += " AND n.status=?"
            count += " AND n.status=?"
            params.append(status)
        return self._list(query, sql + " ORDER BY n.id DESC", params, count)

    def apply_credit_note(self, ctx, note_id, body):
        self._require(ctx, "staff", "write")
        order_id = clean_int(body.get("sales_order_id"), "sales_order_id", 1)
        on_date = _today(body.get("on_date"))
        try:
            with self.db.tx() as conn:
                note = self._get(conn, "so_credit_notes", ctx["org_id"], note_id, "credit note")
                if note["status"] not in ("issued", "partly_applied"):
                    raise ApiError(409, "credit note cannot be applied")
                if note["expires_on"] and note["expires_on"] < on_date.isoformat():
                    conn.execute("UPDATE so_credit_notes SET status='expired' WHERE id=?", (note_id,))
                    raise ApiError(409, "credit note has expired")
                order = self._get(conn, "sales_orders", ctx["org_id"], order_id, "sales order")
                if order["status"] == "cancelled":
                    raise ApiError(409, "cancelled order cannot take credit")
                if note["customer_id"] and order["customer_id"] != note["customer_id"]:
                    raise ApiError(409, "credit note belongs to another customer")
                remaining = note["amount_cents"] - note["applied_cents"]
                balance = order["total_cents"] - order["paid_cents"]
                amount = body.get("amount_cents")
                amount = min(remaining, balance) if amount is None else clean_int( amount, "amount_cents", 1)
                if amount > remaining:
                    raise ApiError(409, "amount exceeds the credit note balance")
                if amount > balance:
                    raise ApiError(409, "amount exceeds the order balance")
                if amount <= 0:
                    raise ApiError(409, "order has no balance to apply credit to")
                applications = conn.execute( "SELECT COUNT(*) AS n FROM payments WHERE org_id=? AND reference LIKE ?",
                    (ctx["org_id"], note["number"] + "A%")).fetchone()["n"]
                reference = "%sA%d" % (note["number"], applications + 1)
                payment_id = conn.execute( """INSERT INTO payments(org_id,sales_order_id,amount_cents,method,
                       reference,created_by) VALUES(?,?,?,?,?,?)""",
                    (ctx["org_id"], order_id, amount, "credit_note", reference, ctx["user_id"])).lastrowid
                conn.execute( "UPDATE sales_orders SET paid_cents=paid_cents+?,version=version+1 WHERE id=?", (amount, order_id))
                applied = note["applied_cents"] + amount
                status = "applied" if applied == note["amount_cents"] else "partly_applied"
                conn.execute( "UPDATE so_credit_notes SET applied_cents=?,status=? WHERE id=?", (applied, status, note_id))
                self._audit(conn, ctx, "salesops.credit_note.applied", "credit_note",
                            note_id, {"sales_order_id": order_id, "amount_cents": amount, "payment_id": payment_id})
        except sqlite3.IntegrityError:
            raise ApiError(409, "credit application reference already used")
        result = self.app.sales_order_detail(ctx, order_id)
        result["credit_note"] = self._get_read("so_credit_notes", ctx["org_id"], note_id, "credit note")
        return result

    def void_credit_note(self, ctx, note_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            note = self._get(conn, "so_credit_notes", ctx["org_id"], note_id, "credit note")
            if note["applied_cents"]:
                raise ApiError(409, "a partly applied credit note cannot be voided")
            if note["status"] != "issued":
                raise ApiError(409, "credit note cannot be voided")
            conn.execute("UPDATE so_credit_notes SET status='void' WHERE id=?", (note_id,))
            self._audit(conn, ctx, "salesops.credit_note.voided", "credit_note", note_id, {})
        return self._get_read("so_credit_notes", ctx["org_id"], note_id, "credit note")

    # ---------- recurring orders ----------
    def create_recurring(self, ctx, body):
        self._require(ctx, "staff", "write")
        customer_id = clean_int(body.get("customer_id"), "customer_id", 1)
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        list_id = self._optional_int(body.get("price_list_id"), "price_list_id", 1)
        name = clean_text(body.get("name"), "name", max_len=160)
        frequency = self._choice(body.get("frequency"), "frequency", ("weekly", "monthly", "quarterly", "yearly", "custom"))
        interval = clean_int(body.get("interval_count", 1), "interval_count", 1, 366)
        custom_days = self._optional_int(body.get("custom_days"), "custom_days", 1, 3650)
        if frequency == "custom" and not custom_days:
            raise ApiError(422, "custom_days is required for a custom schedule")
        next_run = clean_date(body.get("next_run_on"), "next_run_on", required=True)
        end_on = clean_date(body.get("end_on"), "end_on")
        if end_on and end_on < next_run:
            raise ApiError(422, "end_on must not be before next_run_on")
        mode = self._choice(body.get("mode"), "mode", ("order", "quote"), default="order")
        lines = self._body_lines(body)
        with self.db.tx() as conn:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            self._get(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            if list_id:
                self._get(conn, "so_price_lists", ctx["org_id"], list_id, "price list")
            recurring_id = conn.execute( """INSERT INTO so_recurring_orders(org_id,customer_id,warehouse_id,
                   price_list_id,name,frequency,interval_count,custom_days,next_run_on,
                   anchor_day,end_on,max_runs,mode,coupon_codes,allow_backorder,note, created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], customer_id, warehouse_id, list_id, name, frequency,
                 interval, custom_days, next_run, date.fromisoformat(next_run).day,
                 end_on, self._optional_int(body.get("max_runs"), "max_runs", 1), mode, json.dumps(self._codes(body)),
                 self._bool(body.get("allow_backorder"), "allow_backorder"),
                 clean_text(body.get("note") or "", "note", required=False, max_len=500), ctx["user_id"])).lastrowid
            for line in lines:
                product_id = clean_int(line.get("product_id"), "product_id", 1)
                self._get(conn, "products", ctx["org_id"], product_id, "product")
                conn.execute( """INSERT INTO so_recurring_lines(org_id,recurring_id,product_id,qty,
                       unit_price_cents,discount_bps) VALUES(?,?,?,?,?,?)""",
                    (ctx["org_id"], recurring_id, product_id, clean_int(line.get("qty"), "qty", 1, 1000000),
                     self._optional_int(line.get("unit_price_cents"), "unit_price_cents", 0),
                     clean_int(line.get("discount_bps", 0), "discount_bps", 0, 10000)))
            self._audit(conn, ctx, "salesops.recurring.created", "recurring_order",
                        recurring_id, {"name": name, "frequency": frequency, "mode": mode})
        return self.recurring_detail(ctx, recurring_id)

    def recurring_detail(self, ctx, recurring_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_recurring_orders", ctx["org_id"], recurring_id, "recurring order")
        row["coupon_codes"] = json.loads(row["coupon_codes"] or "[]")
        row["lines"] = self.db.query( """SELECT l.*,p.sku,p.name FROM so_recurring_lines l
               JOIN products p ON p.id=l.product_id WHERE l.org_id=? AND l.recurring_id=? ORDER BY l.id""", (ctx["org_id"], recurring_id))
        row["runs"] = self.db.query( """SELECT * FROM so_recurring_runs WHERE org_id=? AND recurring_id=?
               ORDER BY scheduled_for DESC,id DESC LIMIT 50""", (ctx["org_id"], recurring_id))
        return row

    def list_recurring(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT r.*,c.name AS customer_name FROM so_recurring_orders r
                 JOIN customers c ON c.id=r.customer_id WHERE r.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_recurring_orders r WHERE r.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND r.status=?"
            count += " AND r.status=?"
            params.append(status)
        due = self._query_value(query, "due_on")
        if due:
            sql += " AND r.next_run_on<=?"
            count += " AND r.next_run_on<=?"
            params.append(clean_date(due, "due_on", required=True))
        rows = self._list(query, sql + " ORDER BY r.next_run_on,r.id", params, count)
        for row in rows["items"]:
            row["coupon_codes"] = json.loads(row["coupon_codes"] or "[]")
        return rows

    def recurring_transition(self, ctx, recurring_id, action):
        self._require(ctx, "staff", "write")
        allowed = {"pause": (("active",), "paused"), "resume": (("paused",), "active"), "cancel": (("active", "paused"), "cancelled")}
        if action not in allowed:
            raise ApiError(404, "recurring action not found")
        from_status, to_status = allowed[action]
        with self.db.tx() as conn:
            row = self._get(conn, "so_recurring_orders", ctx["org_id"], recurring_id, "recurring order")
            if row["status"] not in from_status:
                raise ApiError(409, "recurring order cannot move from %s to %s" % (row["status"], to_status))
            conn.execute("UPDATE so_recurring_orders SET status=? WHERE id=?", (to_status, recurring_id))
            self._audit(conn, ctx, "salesops.recurring." + to_status, "recurring_order", recurring_id, {"from": row["status"]})
        return self.recurring_detail(ctx, recurring_id)

    def _generate_one_recurring(self, ctx, recurring, scheduled_for):
        """Generate one scheduled run. Caller owns the transaction."""
        conn = self.db.connect()
        lines = [dict(r) for r in conn.execute( "SELECT * FROM so_recurring_lines WHERE recurring_id=? ORDER BY id", (recurring["id"],)).fetchall()]
        payload_lines = []
        for line in lines:
            item = {"product_id": line["product_id"], "qty": line["qty"], "discount_bps": line["discount_bps"]}
            if line["unit_price_cents"] is not None:
                item["unit_price_cents"] = line["unit_price_cents"]
            payload_lines.append(item)
        codes = json.loads(recurring["coupon_codes"] or "[]")
        priced = self._price_lines(conn, ctx["org_id"], recurring["customer_id"], payload_lines, scheduled_for, recurring["price_list_id"])
        totals = self._quote_totals(conn, ctx, recurring["customer_id"], priced, {"coupon_codes": codes}, scheduled_for)
        quote_id = order_id = None
        if recurring["mode"] == "quote":
            quote_id = conn.execute( """INSERT INTO so_quotes(org_id,customer_id,warehouse_id,price_list_id,
                   status,subtotal_cents,line_discount_cents,promotion_cents, discount_cents,tax_cents,total_cents,valid_until,note,created_by)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (ctx["org_id"], recurring["customer_id"], recurring["warehouse_id"],
                 recurring["price_list_id"], "draft", totals["subtotal_cents"], totals["line_discount_cents"], totals["promotion_cents"],
                 totals["discount_cents"], totals["tax_cents"], totals["total_cents"],
                 (scheduled_for + timedelta(days=14)).isoformat(), recurring["note"], ctx["user_id"])).lastrowid
            self._number(conn, "so_quotes", quote_id, "Q")
            for line in priced:
                conn.execute( """INSERT INTO so_quote_lines(org_id,quote_id,product_id,qty,
                       unit_price_cents,discount_bps,line_total_cents,price_source) VALUES(?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], quote_id, line["product_id"], line["qty"],
                     line["unit_price_cents"], line["discount_bps"], line["line_total_cents"], line["price_source"]))
            self._record_promotions(conn, ctx["org_id"], recurring["customer_id"], totals["promotions"], quote_id=quote_id)
        else:
            self.credit_check(conn, ctx["org_id"], recurring["customer_id"], totals["total_cents"], scheduled_for, raise_on_block=True)
            order_id, _status, _backorders = self._create_order_from_priced(
                conn, ctx, recurring["customer_id"], recurring["warehouse_id"], priced, totals, reserve=True,
                allow_backorder=bool(recurring["allow_backorder"]), source_type="recurring", source_id=recurring["id"])
            self._record_promotions(conn, ctx["org_id"], recurring["customer_id"], totals["promotions"], sales_order_id=order_id, redeem=True)
        return quote_id, order_id, totals["total_cents"]

    def generate_recurring(self, ctx, body):
        self._require(ctx, "staff", "write")
        as_of = _today(body.get("as_of"))
        catch_up = bool(body.get("catch_up"))
        max_per_schedule = clean_int(body.get("max_per_schedule", 12), "max_per_schedule", 1, 366)
        only_id = self._optional_int(body.get("recurring_id"), "recurring_id", 1)
        sql = """SELECT * FROM so_recurring_orders WHERE org_id=? AND status='active'
                 AND next_run_on<=?"""
        params = [ctx["org_id"], as_of.isoformat()]
        if only_id:
            sql += " AND id=?"
            params.append(only_id)
        schedules = self.db.query(sql + " ORDER BY next_run_on,id", tuple(params))
        results = []
        for schedule in schedules:
            generated = 0
            while generated < max_per_schedule:
                current = self._get_read("so_recurring_orders", ctx["org_id"], schedule["id"], "recurring order")
                if current["status"] != "active":
                    break
                scheduled_for = date.fromisoformat(current["next_run_on"])
                if scheduled_for > as_of:
                    break
                if current["end_on"] and scheduled_for.isoformat() > current["end_on"]:
                    with self.db.tx() as conn:
                        conn.execute( "UPDATE so_recurring_orders SET status='completed' WHERE id=?", (current["id"],))
                    break
                if current["max_runs"] and current["runs_done"] >= current["max_runs"]:
                    with self.db.tx() as conn:
                        conn.execute( "UPDATE so_recurring_orders SET status='completed' WHERE id=?", (current["id"],))
                    break
                try:
                    with self.db.tx() as conn:
                        fresh = self._get(conn, "so_recurring_orders", ctx["org_id"], current["id"], "recurring order")
                        if fresh["next_run_on"] != scheduled_for.isoformat():
                            raise ApiError(409, "schedule changed while generating")
                        existing = conn.execute( """SELECT * FROM so_recurring_runs WHERE recurring_id=? AND scheduled_for=?""",
                            (fresh["id"], scheduled_for.isoformat())).fetchone()
                        if existing and existing["status"] == "created":
                            raise ApiError(409, "run already generated")
                        quote_id, order_id, total = self._generate_one_recurring( ctx, fresh, scheduled_for)
                        if existing:
                            conn.execute( """UPDATE so_recurring_runs SET status='created', quote_id=?,sales_order_id=?,error='' WHERE id=?""",
                                (quote_id, order_id, existing["id"]))
                            run_id = existing["id"]
                        else:
                            run_id = conn.execute( """INSERT INTO so_recurring_runs(org_id,recurring_id,
                                   scheduled_for,status,quote_id,sales_order_id) VALUES(?,?,?,?,?,?)""",
                                (ctx["org_id"], fresh["id"], scheduled_for.isoformat(), "created", quote_id, order_id)).lastrowid
                        next_run = _advance(scheduled_for, fresh["frequency"], fresh["interval_count"], fresh["custom_days"], fresh["anchor_day"])
                        runs_done = fresh["runs_done"] + 1
                        status = "active"
                        if fresh["max_runs"] and runs_done >= fresh["max_runs"]:
                            status = "completed"
                        if fresh["end_on"] and next_run.isoformat() > fresh["end_on"]:
                            status = "completed"
                        conn.execute( """UPDATE so_recurring_orders SET next_run_on=?,runs_done=?,
                               status=? WHERE id=?""", (next_run.isoformat(), runs_done, status, fresh["id"]))
                        self._audit(conn, ctx, "salesops.recurring.generated", "recurring_order", fresh["id"],
                                    {"scheduled_for": scheduled_for.isoformat(),
                                     "quote_id": quote_id, "sales_order_id": order_id, "total_cents": total})
                    results.append({"recurring_id": current["id"], "run_id": run_id, "scheduled_for": scheduled_for.isoformat(),
                                    "status": "created", "quote_id": quote_id, "sales_order_id": order_id, "total_cents": total})
                    generated += 1
                except ApiError as exc:
                    with self.db.tx() as conn:
                        conn.execute( """INSERT INTO so_recurring_runs(org_id,recurring_id, scheduled_for,status,error) VALUES(?,?,?,?,?)
                               ON CONFLICT(recurring_id,scheduled_for) DO UPDATE SET status='failed',error=excluded.error""",
                            (ctx["org_id"], current["id"], scheduled_for.isoformat(), "failed", exc.message))
                        self._audit(conn, ctx, "salesops.recurring.failed", "recurring_order", current["id"],
                                    {"scheduled_for": scheduled_for.isoformat(), "error": exc.message})
                    results.append({"recurring_id": current["id"], "scheduled_for": scheduled_for.isoformat(),
                                    "status": "failed", "error": exc.message})
                    break
                if not catch_up:
                    break
        return {"as_of": as_of.isoformat(), "results": results, "created": sum(1 for item in results if item["status"] == "created"),
                "failed": sum(1 for item in results if item["status"] == "failed")}

    # ---------- delivery notes and proof of delivery ----------
    def create_delivery(self, ctx, body):
        self._require(ctx, "staff", "write")
        order_id = clean_int(body.get("sales_order_id"), "sales_order_id", 1)
        lines = body.get("lines")
        with self.db.tx() as conn:
            order = self._get(conn, "sales_orders", ctx["org_id"], order_id, "sales order")
            if order["status"] not in ("reserved", "shipped"):
                raise ApiError(409, "delivery needs a reserved or shipped order")
            customer = None
            if order["customer_id"]:
                customer = self._get(conn, "customers", ctx["org_id"], order["customer_id"], "customer")
            address = clean_text(body.get("address") or (customer["address"] if customer else ""), "address", required=False, max_len=500)
            delivery_id = conn.execute( """INSERT INTO so_delivery_notes(org_id,sales_order_id,customer_id,
                   warehouse_id,carrier,tracking,scheduled_on,address,created_by) VALUES(?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], order_id, order["customer_id"], order["warehouse_id"],
                 clean_text(body.get("carrier") or "", "carrier", required=False, max_len=120),
                 clean_text(body.get("tracking") or "", "tracking", required=False, max_len=120),
                 clean_date(body.get("scheduled_on"), "scheduled_on"), address, ctx["user_id"])).lastrowid
            self._number(conn, "so_delivery_notes", delivery_id, "DN")
            order_lines = [dict(r) for r in conn.execute( "SELECT * FROM sales_lines WHERE sales_order_id=? ORDER BY id", (order_id,)).fetchall()]
            requested = {}
            if lines is not None:
                for item in self._body_lines(body):
                    line_id = clean_int(item.get("sales_line_id"), "sales_line_id", 1)
                    requested[line_id] = clean_int(item.get("qty"), "qty", 1, 1000000)
            for line in order_lines:
                planned_before = conn.execute( """SELECT COALESCE(SUM(dl.qty_planned),0) AS n
                       FROM so_delivery_lines dl JOIN so_delivery_notes d ON d.id=dl.delivery_id
                       WHERE dl.org_id=? AND dl.sales_line_id=? AND d.status<>'cancelled'""", (ctx["org_id"], line["id"])).fetchone()["n"]
                remaining = line["qty"] - planned_before
                qty = requested.get(line["id"], remaining if lines is None else 0)
                if qty <= 0:
                    continue
                if qty > remaining:
                    raise ApiError(409, "delivery quantity exceeds the order quantity")
                conn.execute( """INSERT INTO so_delivery_lines(org_id,delivery_id,sales_line_id, product_id,qty_planned) VALUES(?,?,?,?,?)""",
                    (ctx["org_id"], delivery_id, line["id"], line["product_id"], qty))
            count = conn.execute( "SELECT COUNT(*) AS n FROM so_delivery_lines WHERE delivery_id=?", (delivery_id,)).fetchone()["n"]
            if not count:
                raise ApiError(409, "order is already fully covered by delivery notes")
            self._audit(conn, ctx, "salesops.delivery.created", "delivery_note", delivery_id, {"sales_order_id": order_id, "lines": count})
        return self.delivery_detail(ctx, delivery_id)

    def delivery_detail(self, ctx, delivery_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_delivery_notes", ctx["org_id"], delivery_id, "delivery note")
        row["lines"] = self.db.query( """SELECT dl.*,p.sku,p.name FROM so_delivery_lines dl
               JOIN products p ON p.id=dl.product_id WHERE dl.org_id=? AND dl.delivery_id=? ORDER BY dl.id""", (ctx["org_id"], delivery_id))
        row["exceptions"] = self.db.query( """SELECT * FROM so_delivery_exceptions WHERE org_id=? AND delivery_id=?
               ORDER BY id""", (ctx["org_id"], delivery_id))
        planned = sum(line["qty_planned"] for line in row["lines"])
        delivered = sum(line["qty_delivered"] for line in row["lines"])
        row["qty_planned"] = planned
        row["qty_delivered"] = delivered
        row["qty_outstanding"] = planned - delivered
        return row

    def list_deliveries(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT d.*,c.name AS customer_name FROM so_delivery_notes d
                 LEFT JOIN customers c ON c.id=d.customer_id WHERE d.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_delivery_notes d WHERE d.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND d.status=?"
            count += " AND d.status=?"
            params.append(status)
        order_id = self._query_value(query, "sales_order_id")
        if order_id:
            sql += " AND d.sales_order_id=?"
            count += " AND d.sales_order_id=?"
            params.append(int(order_id))
        return self._list(query, sql + " ORDER BY d.id DESC", params, count)

    def delivery_transition(self, ctx, delivery_id, action, body=None):
        body = body or {}
        self._require(ctx, "staff", "write")
        allowed = {"dispatch": (("draft",), "dispatched"), "fail": (("dispatched",), "failed"), "cancel": (("draft",), "cancelled")}
        if action not in allowed:
            raise ApiError(404, "delivery action not found")
        from_status, to_status = allowed[action]
        with self.db.tx() as conn:
            row = self._get(conn, "so_delivery_notes", ctx["org_id"], delivery_id, "delivery note")
            if row["status"] not in from_status:
                raise ApiError(409, "delivery cannot move from %s to %s" % (row["status"], to_status))
            updates = "status=?"
            params = [to_status]
            if action == "dispatch":
                updates += ",dispatched_at=CURRENT_TIMESTAMP"
                if body.get("carrier"):
                    updates += ",carrier=?"
                    params.append(clean_text(body["carrier"], "carrier", max_len=120))
                if body.get("tracking"):
                    updates += ",tracking=?"
                    params.append(clean_text(body["tracking"], "tracking", max_len=120))
            conn.execute("UPDATE so_delivery_notes SET %s WHERE id=?" % updates, tuple(params) + (delivery_id,))
            self._audit(conn, ctx, "salesops.delivery." + to_status, "delivery_note", delivery_id, {"from": row["status"]})
        return self.delivery_detail(ctx, delivery_id)

    def record_pod(self, ctx, delivery_id, body):
        self._require(ctx, "staff", "write")
        received_by = clean_text(body.get("received_by"), "received_by", max_len=200)
        signature = clean_text(body.get("signature_ref") or "", "signature_ref", required=False, max_len=300)
        note = clean_text(body.get("note") or "", "note", required=False, max_len=1000)
        delivered_on = clean_date(body.get("delivered_on"), "delivered_on")
        lines = body.get("lines")
        with self.db.tx() as conn:
            row = self._get(conn, "so_delivery_notes", ctx["org_id"], delivery_id, "delivery note")
            if row["status"] not in ("dispatched", "partly_delivered"):
                raise ApiError(409, "only a dispatched delivery can record proof")
            delivery_lines = [dict(r) for r in conn.execute(
                "SELECT * FROM so_delivery_lines WHERE delivery_id=? ORDER BY id", (delivery_id,)).fetchall()]
            requested = {}
            if lines is not None:
                for item in self._body_lines(body):
                    line_id = clean_int(item.get("delivery_line_id"), "delivery_line_id", 1)
                    requested[line_id] = ( clean_int(item.get("qty_delivered"), "qty_delivered", 0, 1000000),
                        clean_text(item.get("condition") or "", "condition", required=False, max_len=200))
            for line in delivery_lines:
                if lines is None:
                    qty, condition = line["qty_planned"] - line["qty_delivered"], "good"
                else:
                    qty, condition = requested.get(line["id"], (0, line["condition"]))
                if line["qty_delivered"] + qty > line["qty_planned"]:
                    raise ApiError(409, "delivered quantity exceeds the planned quantity")
                if qty or condition:
                    conn.execute( """UPDATE so_delivery_lines SET qty_delivered=qty_delivered+?,
                           condition=? WHERE id=?""", (qty, condition or line["condition"], line["id"]))
            totals = conn.execute( """SELECT COALESCE(SUM(qty_planned),0) AS planned,
                   COALESCE(SUM(qty_delivered),0) AS delivered FROM so_delivery_lines WHERE delivery_id=?""", (delivery_id,)).fetchone()
            if totals["delivered"] == 0:
                raise ApiError(422, "delivered quantity is required")
            status = "delivered" if totals["delivered"] >= totals["planned"] else "partly_delivered"
            delivered_at = (delivered_on + " 00:00:00") if delivered_on else None
            conn.execute( """UPDATE so_delivery_notes SET status=?,received_by=?,signature_ref=?,
                   pod_note=?,delivered_at=COALESCE(?,CURRENT_TIMESTAMP) WHERE id=?""",
                (status, received_by, signature, note, delivered_at, delivery_id))
            self._audit(conn, ctx, "salesops.delivery.proof_recorded", "delivery_note",
                        delivery_id, {"status": status, "received_by": received_by, "delivered": totals["delivered"]})
        return self.delivery_detail(ctx, delivery_id)

    def create_delivery_exception(self, ctx, delivery_id, body):
        self._require(ctx, "staff", "write")
        kind = self._choice(body.get("kind"), "kind", ("damaged", "shortage", "refused", "late", "address", "other"))
        description = clean_text(body.get("description"), "description", max_len=1000)
        qty = clean_int(body.get("qty", 0), "qty", 0, 1000000)
        line_id = self._optional_int(body.get("delivery_line_id"), "delivery_line_id", 1)
        return_id = self._optional_int(body.get("return_id"), "return_id", 1)
        with self.db.tx() as conn:
            self._get(conn, "so_delivery_notes", ctx["org_id"], delivery_id, "delivery note")
            if line_id:
                line = conn.execute( """SELECT * FROM so_delivery_lines WHERE org_id=? AND id=? AND delivery_id=?""",
                    (ctx["org_id"], line_id, delivery_id)).fetchone()
                if not line:
                    raise ApiError(404, "delivery line not found")
            if return_id:
                self._get(conn, "so_returns", ctx["org_id"], return_id, "return")
            exception_id = conn.execute( """INSERT INTO so_delivery_exceptions(org_id,delivery_id,delivery_line_id,
                   kind,qty,description,return_id,created_by) VALUES(?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], delivery_id, line_id, kind, qty, description, return_id, ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "salesops.delivery.exception_created", "delivery_note", delivery_id, {"exception_id": exception_id, "kind": kind})
        return self.delivery_detail(ctx, delivery_id)

    def resolve_delivery_exception(self, ctx, exception_id, body):
        self._require(ctx, "staff", "write")
        resolution = clean_text(body.get("resolution"), "resolution", max_len=1000)
        return_id = self._optional_int(body.get("return_id"), "return_id", 1)
        with self.db.tx() as conn:
            row = self._get(conn, "so_delivery_exceptions", ctx["org_id"], exception_id, "delivery exception")
            if row["status"] != "open":
                raise ApiError(409, "delivery exception is already resolved")
            if return_id:
                self._get(conn, "so_returns", ctx["org_id"], return_id, "return")
            conn.execute( """UPDATE so_delivery_exceptions SET status='resolved',resolution=?,
                   return_id=COALESCE(?,return_id),resolved_by=?, resolved_at=CURRENT_TIMESTAMP WHERE id=?""",
                (resolution, return_id, ctx["user_id"], exception_id))
            self._audit(conn, ctx, "salesops.delivery.exception_resolved", "delivery_note", row["delivery_id"], {"exception_id": exception_id})
            delivery_id = row["delivery_id"]
        return self.delivery_detail(ctx, delivery_id)

    def list_delivery_exceptions(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT e.*,d.number AS delivery_number FROM so_delivery_exceptions e
                 JOIN so_delivery_notes d ON d.id=e.delivery_id WHERE e.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_delivery_exceptions e WHERE e.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND e.status=?"
            count += " AND e.status=?"
            params.append(status)
        return self._list(query, sql + " ORDER BY e.id DESC", params, count)

    # ---------- commissions ----------
    def create_commission_plan(self, ctx, body):
        self._require(ctx, "manager", "write")
        name = clean_text(body.get("name"), "name", max_len=160)
        basis = self._choice(body.get("basis"), "basis", ("revenue", "margin"), default="revenue")
        tiers = body.get("tiers") or []
        if not isinstance(tiers, list) or len(tiers) > 50:
            raise ApiError(422, "tiers must be a list")
        if not tiers and body.get("rate_bps") is not None:
            tiers = [{"threshold_cents": 0, "rate_bps": body["rate_bps"]}]
        if not tiers:
            raise ApiError(422, "at least one commission tier is required")
        try:
            with self.db.tx() as conn:
                plan_id = conn.execute( """INSERT INTO so_commission_plans(org_id,name,basis,active,created_by)
                       VALUES(?,?,?,?,?)""", (ctx["org_id"], name, basis,
                     self._bool(body.get("active"), "active", default=True), ctx["user_id"])).lastrowid
                for tier in tiers:
                    if not isinstance(tier, dict):
                        raise ApiError(422, "tiers must be objects")
                    conn.execute( """INSERT INTO so_commission_tiers(org_id,plan_id,threshold_cents,
                           rate_bps) VALUES(?,?,?,?)""", (ctx["org_id"], plan_id, clean_int(tier.get("threshold_cents", 0), "threshold_cents", 0),
                         clean_int(tier.get("rate_bps"), "rate_bps", 0, 10000)))
                self._audit(conn, ctx, "salesops.commission_plan.created", "commission_plan", plan_id, {"name": name, "basis": basis})
        except sqlite3.IntegrityError:
            raise ApiError(409, "that commission plan or tier already exists")
        return self.commission_plan_detail(ctx, plan_id)

    def commission_plan_detail(self, ctx, plan_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_commission_plans", ctx["org_id"], plan_id, "commission plan")
        row["tiers"] = self.db.query( """SELECT * FROM so_commission_tiers WHERE org_id=? AND plan_id=?
               ORDER BY threshold_cents""", (ctx["org_id"], plan_id))
        return row

    def list_commission_plans(self, ctx, query):
        self._require(ctx, "viewer", "read")
        return self._list( query, "SELECT * FROM so_commission_plans WHERE org_id=? ORDER BY id", [ctx["org_id"]],
            "SELECT COUNT(*) AS n FROM so_commission_plans WHERE org_id=?")

    def _commission_amount(self, tiers, prior_basis, basis):
        """Marginal tier bands applied across prior period basis plus this basis."""
        if basis <= 0 or not tiers:
            return 0
        ordered = sorted(tiers, key=lambda tier: tier["threshold_cents"])
        start = max(prior_basis, 0)
        end = start + basis
        amount = 0
        for index, tier in enumerate(ordered):
            band_start = tier["threshold_cents"]
            band_end = ordered[index + 1]["threshold_cents"] if index + 1 < len(ordered) else None
            overlap_start = max(start, band_start)
            overlap_end = end if band_end is None else min(end, band_end)
            if overlap_end > overlap_start:
                amount += _bps(overlap_end - overlap_start, tier["rate_bps"])
        return amount

    def accrue_commission(self, ctx, body):
        self._require(ctx, "manager", "write")
        plan_id = clean_int(body.get("plan_id"), "plan_id", 1)
        order_id = clean_int(body.get("sales_order_id"), "sales_order_id", 1)
        user_id = clean_int(body.get("user_id", ctx["user_id"]), "user_id", 1)
        period = clean_text(body.get("period") or date.today().strftime("%Y%m"), "period", max_len=20)
        if not re.match(r"^\d{4}(0[1-9]|1[0-2])$", period):
            raise ApiError(422, "period must be a year and month")
        try:
            with self.db.tx() as conn:
                plan = self._get(conn, "so_commission_plans", ctx["org_id"], plan_id, "commission plan")
                if not plan["active"]:
                    raise ApiError(409, "commission plan is not active")
                order = self._get(conn, "sales_orders", ctx["org_id"], order_id, "sales order")
                if order["status"] == "cancelled":
                    raise ApiError(409, "cancelled order cannot earn commission")
                self._member(conn, ctx["org_id"], user_id)
                revenue = order["subtotal_cents"] - order["discount_cents"]
                if plan["basis"] == "margin":
                    if order["status"] != "shipped":
                        raise ApiError(409, "margin commission needs a shipped order")
                    basis = revenue - order["cogs_cents"]
                else:
                    basis = revenue
                if basis <= 0:
                    raise ApiError(409, "commission basis is not positive")
                prior = conn.execute( """SELECT COALESCE(SUM(basis_cents),0) AS n FROM so_commissions
                       WHERE org_id=? AND plan_id=? AND user_id=? AND period=? AND kind='accrual' AND status NOT IN ('rejected','cancelled')""",
                    (ctx["org_id"], plan_id, user_id, period)).fetchone()["n"]
                tiers = [dict(r) for r in conn.execute( "SELECT * FROM so_commission_tiers WHERE plan_id=? ORDER BY threshold_cents",
                    (plan_id,)).fetchall()]
                amount = self._commission_amount(tiers, prior, basis)
                commission_id = conn.execute( """INSERT INTO so_commissions(org_id,plan_id,user_id,sales_order_id,
                       kind,basis_cents,amount_cents,period,note) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], plan_id, user_id, order_id, "accrual", basis, amount, period,
                     clean_text(body.get("note") or "", "note", required=False, max_len=500))).lastrowid
                self._audit(conn, ctx, "salesops.commission.accrued", "commission",
                            commission_id, {"sales_order_id": order_id, "user_id": user_id, "basis_cents": basis, "amount_cents": amount})
        except sqlite3.IntegrityError:
            raise ApiError(409, "commission already accrued for this order and plan")
        return self.commission_detail(ctx, commission_id)

    def commission_detail(self, ctx, commission_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_commissions", ctx["org_id"], commission_id, "commission")
        member = self.db.one( "SELECT name,email FROM users WHERE id=?", (row["user_id"],))
        row["user"] = member
        row["plan"] = self._get_read("so_commission_plans", ctx["org_id"], row["plan_id"], "commission plan")
        return row

    def list_commissions(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT cm.*,u.name AS user_name,p.name AS plan_name
                 FROM so_commissions cm JOIN users u ON u.id=cm.user_id
                 JOIN so_commission_plans p ON p.id=cm.plan_id WHERE cm.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_commissions cm WHERE cm.org_id=?"
        for field in ("status", "period"):
            value = self._query_value(query, field)
            if value:
                sql += " AND cm.%s=?" % field
                count += " AND cm.%s=?" % field
                params.append(value)
        user_id = self._query_value(query, "user_id")
        if user_id:
            sql += " AND cm.user_id=?"
            count += " AND cm.user_id=?"
            params.append(int(user_id))
        return self._list(query, sql + " ORDER BY cm.id DESC", params, count)

    def commission_transition(self, ctx, commission_id, action):
        self._require(ctx, "manager", "write")
        allowed = {"approve": (("pending",), "approved"), "reject": (("pending",), "rejected"), "cancel": (("pending", "approved"), "cancelled")}
        if action not in allowed:
            raise ApiError(404, "commission action not found")
        from_status, to_status = allowed[action]
        with self.db.tx() as conn:
            row = self._get(conn, "so_commissions", ctx["org_id"], commission_id, "commission")
            if row["status"] not in from_status:
                raise ApiError(409, "commission cannot move from %s to %s" % (row["status"], to_status))
            if row["payout_id"] and action == "cancel":
                raise ApiError(409, "commission is already in a payout")
            conn.execute("UPDATE so_commissions SET status=? WHERE id=?", (to_status, commission_id))
            self._audit(conn, ctx, "salesops.commission." + to_status, "commission", commission_id, {"amount_cents": row["amount_cents"]})
        return self.commission_detail(ctx, commission_id)

    def commission_summary(self, ctx, query):
        self._require(ctx, "viewer", "read")
        period = self._query_value(query, "period")
        sql = """SELECT cm.user_id,u.name AS user_name,cm.status,COUNT(*) AS entries,
                 COALESCE(SUM(cm.basis_cents),0) AS basis_cents,
                 COALESCE(SUM(cm.amount_cents),0) AS amount_cents
                 FROM so_commissions cm JOIN users u ON u.id=cm.user_id
                 WHERE cm.org_id=?"""
        params = [ctx["org_id"]]
        if period:
            sql += " AND cm.period=?"
            params.append(period)
        rows = self.db.query(sql + " GROUP BY cm.user_id,cm.status ORDER BY u.name", tuple(params))
        people = {}
        for row in rows:
            person = people.setdefault(row["user_id"], { "user_id": row["user_id"], "user_name": row["user_name"],
                "pending_cents": 0, "approved_cents": 0, "paid_cents": 0, "basis_cents": 0, "entries": 0})
            if row["status"] in ("pending", "approved", "paid"):
                person[row["status"] + "_cents"] += row["amount_cents"]
                person["basis_cents"] += row["basis_cents"]
                person["entries"] += row["entries"]
        return {"period": period, "items": list(people.values())}

    def create_payout(self, ctx, body):
        self._require(ctx, "manager", "write")
        user_id = clean_int(body.get("user_id"), "user_id", 1)
        period_start = clean_date(body.get("period_start"), "period_start", required=True)
        period_end = clean_date(body.get("period_end"), "period_end", required=True)
        if period_end < period_start:
            raise ApiError(422, "period_end must not be before period_start")
        commission_ids = body.get("commission_ids")
        with self.db.tx() as conn:
            self._member(conn, ctx["org_id"], user_id)
            if commission_ids is not None:
                if not isinstance(commission_ids, list) or not commission_ids:
                    raise ApiError(422, "commission_ids are required")
                rows = []
                for commission_id in commission_ids:
                    row = self._get(conn, "so_commissions", ctx["org_id"], clean_int(commission_id, "commission_id", 1), "commission")
                    if row["user_id"] != user_id:
                        raise ApiError(422, "commission belongs to another user")
                    rows.append(row)
            else:
                start_period = period_start[:4] + period_start[5:7]
                end_period = period_end[:4] + period_end[5:7]
                rows = [dict(r) for r in conn.execute( """SELECT * FROM so_commissions WHERE org_id=? AND user_id=?
                       AND status='approved' AND payout_id IS NULL AND period BETWEEN ? AND ? ORDER BY id""",
                    (ctx["org_id"], user_id, start_period, end_period)).fetchall()]
            if not rows:
                raise ApiError(409, "no approved commissions are ready for payout")
            for row in rows:
                if row["status"] != "approved" or row["payout_id"]:
                    raise ApiError(409, "only approved unpaid commissions can be paid out")
            total = sum(row["amount_cents"] for row in rows)
            payout_id = conn.execute( """INSERT INTO so_commission_payouts(org_id,user_id,period_start,
                   period_end,total_cents,created_by) VALUES(?,?,?,?,?,?)""",
                (ctx["org_id"], user_id, period_start, period_end, total, ctx["user_id"])).lastrowid
            for row in rows:
                conn.execute("UPDATE so_commissions SET payout_id=? WHERE id=?", (payout_id, row["id"]))
            self._audit(conn, ctx, "salesops.commission_payout.created", "commission_payout", payout_id,
                        {"user_id": user_id, "total_cents": total, "commissions": len(rows)})
        return self.payout_detail(ctx, payout_id)

    def payout_detail(self, ctx, payout_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_commission_payouts", ctx["org_id"], payout_id, "payout")
        row["commissions"] = self.db.query( "SELECT * FROM so_commissions WHERE org_id=? AND payout_id=? ORDER BY id", (ctx["org_id"], payout_id))
        row["user"] = self.db.one("SELECT id,name,email FROM users WHERE id=?", (row["user_id"],))
        return row

    def list_payouts(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT p.*,u.name AS user_name FROM so_commission_payouts p
                 JOIN users u ON u.id=p.user_id WHERE p.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_commission_payouts p WHERE p.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND p.status=?"
            count += " AND p.status=?"
            params.append(status)
        return self._list(query, sql + " ORDER BY p.id DESC", params, count)

    def payout_transition(self, ctx, payout_id, action, body=None):
        body = body or {}
        self._require(ctx, "manager", "write")
        allowed = {"approve": (("draft",), "approved"), "pay": (("approved",), "paid"), "cancel": (("draft", "approved"), "cancelled")}
        if action not in allowed:
            raise ApiError(404, "payout action not found")
        from_status, to_status = allowed[action]
        with self.db.tx() as conn:
            row = self._get(conn, "so_commission_payouts", ctx["org_id"], payout_id, "payout")
            if row["status"] not in from_status:
                raise ApiError(409, "payout cannot move from %s to %s" % (row["status"], to_status))
            if action == "approve":
                conn.execute( """UPDATE so_commission_payouts SET status='approved',approved_by=? WHERE id=?""", (ctx["user_id"], payout_id))
            elif action == "pay":
                reference = clean_text(body.get("reference"), "reference", max_len=120)
                conn.execute( """UPDATE so_commission_payouts SET status='paid',reference=?,
                       paid_at=CURRENT_TIMESTAMP WHERE id=?""", (reference, payout_id))
                conn.execute( "UPDATE so_commissions SET status='paid' WHERE payout_id=?", (payout_id,))
            else:
                conn.execute( "UPDATE so_commissions SET payout_id=NULL WHERE payout_id=?", (payout_id,))
                conn.execute( "UPDATE so_commission_payouts SET status='cancelled' WHERE id=?", (payout_id,))
            self._audit(conn, ctx, "salesops.commission_payout." + to_status, "commission_payout", payout_id, {"total_cents": row["total_cents"]})
        return self.payout_detail(ctx, payout_id)

    # ---------- segments and follow up tasks ----------
    def _clean_rules(self, rules):
        if rules is None:
            return {}
        if not isinstance(rules, dict):
            raise ApiError(422, "rules must be an object")
        allowed = {"min_total_spent_cents", "min_orders", "last_order_within_days", "category", "tier", "has_open_balance", "min_open_balance_cents"}
        unknown = set(rules) - allowed
        if unknown:
            raise ApiError(422, "rules contain an unknown field")
        cleaned = {}
        for key in ("min_total_spent_cents", "min_orders", "last_order_within_days", "min_open_balance_cents"):
            if key in rules:
                cleaned[key] = clean_int(rules[key], key, 0)
        for key in ("category", "tier"):
            if key in rules:
                cleaned[key] = clean_text(rules[key], key, max_len=120)
        if "has_open_balance" in rules:
            cleaned["has_open_balance"] = bool(self._bool(rules["has_open_balance"], "has_open_balance"))
        return cleaned

    def create_segment(self, ctx, body):
        self._require(ctx, "manager", "write")
        name = clean_text(body.get("name"), "name", max_len=160)
        mode = self._choice(body.get("mode"), "mode", ("manual", "rules"), default="manual")
        rules = self._clean_rules(body.get("rules"))
        if mode == "rules" and not rules:
            raise ApiError(422, "rules are required for a rules segment")
        customer_ids = body.get("customer_ids") or []
        if not isinstance(customer_ids, list):
            raise ApiError(422, "customer_ids must be a list")
        try:
            with self.db.tx() as conn:
                segment_id = conn.execute( """INSERT INTO so_segments(org_id,name,description,mode,rules,created_by)
                       VALUES(?,?,?,?,?,?)""", (ctx["org_id"], name,
                     clean_text(body.get("description") or "", "description", required=False, max_len=500),
                     mode, json.dumps(rules), ctx["user_id"])).lastrowid
                for customer_id in customer_ids:
                    customer_id = clean_int(customer_id, "customer_id", 1)
                    self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
                    conn.execute( """INSERT OR IGNORE INTO so_segment_members(org_id,segment_id,
                           customer_id,source) VALUES(?,?,?,'manual')""", (ctx["org_id"], segment_id, customer_id))
                self._audit(conn, ctx, "salesops.segment.created", "segment", segment_id, {"name": name, "mode": mode})
        except sqlite3.IntegrityError:
            raise ApiError(409, "that segment already exists")
        if mode == "rules":
            return self.refresh_segment(ctx, segment_id, {})
        return self.segment_detail(ctx, segment_id)

    def segment_detail(self, ctx, segment_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_segments", ctx["org_id"], segment_id, "segment")
        row["rules"] = json.loads(row["rules"] or "{}")
        row["members"] = self.db.query( """SELECT m.*,c.name,c.email,c.phone, (SELECT COUNT(*) FROM sales_orders o WHERE o.customer_id=c.id
                AND o.org_id=m.org_id AND o.status<>'cancelled') AS order_count,
               (SELECT COALESCE(SUM(total_cents),0) FROM sales_orders o WHERE o.customer_id=c.id AND o.org_id=m.org_id
                AND o.status<>'cancelled') AS total_spent_cents, (SELECT COALESCE(SUM(total_cents-paid_cents),0) FROM sales_orders o
                WHERE o.customer_id=c.id AND o.org_id=m.org_id AND o.status<>'cancelled') AS open_balance_cents
               FROM so_segment_members m JOIN customers c ON c.id=m.customer_id
               WHERE m.org_id=? AND m.segment_id=? ORDER BY c.name""", (ctx["org_id"], segment_id))
        row["member_count"] = len(row["members"])
        return row

    def list_segments(self, ctx, query):
        self._require(ctx, "viewer", "read")
        result = self._list( query, """SELECT s.*,(SELECT COUNT(*) FROM so_segment_members m
               WHERE m.segment_id=s.id) AS member_count FROM so_segments s WHERE s.org_id=? ORDER BY s.name""",
            [ctx["org_id"]], "SELECT COUNT(*) AS n FROM so_segments WHERE org_id=?")
        for row in result["items"]:
            row["rules"] = json.loads(row["rules"] or "{}")
        return result

    def segment_member(self, ctx, segment_id, customer_id, add=True):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            self._get(conn, "so_segments", ctx["org_id"], segment_id, "segment")
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            if add:
                conn.execute( """INSERT OR IGNORE INTO so_segment_members(org_id,segment_id,
                       customer_id,source) VALUES(?,?,?,'manual')""", (ctx["org_id"], segment_id, customer_id))
                action = "salesops.segment.member_added"
            else:
                conn.execute( """DELETE FROM so_segment_members WHERE org_id=? AND segment_id=? AND customer_id=?""",
                    (ctx["org_id"], segment_id, customer_id))
                action = "salesops.segment.member_removed"
            self._audit(conn, ctx, action, "segment", segment_id, {"customer_id": customer_id})
        return self.segment_detail(ctx, segment_id)

    def refresh_segment(self, ctx, segment_id, body):
        self._require(ctx, "manager", "write")
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            segment = self._get(conn, "so_segments", ctx["org_id"], segment_id, "segment")
            if segment["mode"] != "rules":
                raise ApiError(409, "only a rules segment can be refreshed")
            rules = json.loads(segment["rules"] or "{}")
            customers = [dict(r) for r in conn.execute( "SELECT * FROM customers WHERE org_id=? AND active=1", (ctx["org_id"],)).fetchall()]
            matched = []
            for customer in customers:
                stats = conn.execute( """SELECT COUNT(*) AS orders,COALESCE(SUM(total_cents),0) AS spent,
                       COALESCE(SUM(total_cents-paid_cents),0) AS balance, MAX(created_at) AS last_order FROM sales_orders
                       WHERE org_id=? AND customer_id=? AND status<>'cancelled'""", (ctx["org_id"], customer["id"])).fetchone()
                if rules.get("min_total_spent_cents") is not None and stats["spent"] < rules["min_total_spent_cents"]:
                    continue
                if rules.get("min_orders") is not None and stats["orders"] < rules["min_orders"]:
                    continue
                if rules.get("min_open_balance_cents") is not None and stats["balance"] < rules["min_open_balance_cents"]:
                    continue
                if rules.get("has_open_balance") and stats["balance"] <= 0:
                    continue
                if rules.get("last_order_within_days") is not None:
                    if not stats["last_order"]:
                        continue
                    last = date.fromisoformat(str(stats["last_order"])[:10])
                    if (on_date - last).days > rules["last_order_within_days"]:
                        continue
                if rules.get("category"):
                    found = conn.execute( """SELECT l.id FROM sales_lines l
                           JOIN sales_orders o ON o.id=l.sales_order_id JOIN products p ON p.id=l.product_id
                           WHERE l.org_id=? AND o.customer_id=? AND p.category=? AND o.status<>'cancelled' LIMIT 1""",
                        (ctx["org_id"], customer["id"], rules["category"])).fetchone()
                    if not found:
                        continue
                if rules.get("tier"):
                    pricing = conn.execute( """SELECT tier FROM so_customer_pricing
                           WHERE org_id=? AND customer_id=?""", (ctx["org_id"], customer["id"])).fetchone()
                    credit = conn.execute( """SELECT tier FROM so_credit_profiles WHERE org_id=? AND customer_id=?""",
                        (ctx["org_id"], customer["id"])).fetchone()
                    tiers = {row["tier"] for row in (pricing, credit) if row}
                    if rules["tier"] not in tiers:
                        continue
                matched.append(customer["id"])
            conn.execute( "DELETE FROM so_segment_members WHERE org_id=? AND segment_id=? AND source='rules'", (ctx["org_id"], segment_id))
            for customer_id in matched:
                conn.execute( """INSERT OR IGNORE INTO so_segment_members(org_id,segment_id,
                       customer_id,source) VALUES(?,?,?,'rules')""", (ctx["org_id"], segment_id, customer_id))
            conn.execute( "UPDATE so_segments SET refreshed_at=CURRENT_TIMESTAMP WHERE id=?", (segment_id,))
            self._audit(conn, ctx, "salesops.segment.refreshed", "segment", segment_id, {"matched": len(matched)})
        return self.segment_detail(ctx, segment_id)

    def create_followup(self, ctx, body):
        self._require(ctx, "staff", "write")
        customer_id = clean_int(body.get("customer_id"), "customer_id", 1)
        assignee_id = self._optional_int(body.get("assignee_id"), "assignee_id", 1)
        title = clean_text(body.get("title"), "title", max_len=200)
        due_on = clean_date(body.get("due_on"), "due_on")
        priority = self._choice(body.get("priority"), "priority", ("low", "normal", "high", "urgent"), default="normal")
        with self.db.tx() as conn:
            self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            if assignee_id:
                self._member(conn, ctx["org_id"], assignee_id)
            followup_id = conn.execute( """INSERT INTO so_followups(org_id,customer_id,assignee_id,title,details,
                   due_on,priority,source_type,source_id,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], customer_id, assignee_id or ctx["user_id"], title,
                 clean_text(body.get("details") or "", "details", required=False, max_len=1000), due_on, priority,
                 clean_text(body.get("source_type") or "", "source_type", required=False, max_len=60),
                 self._optional_int(body.get("source_id"), "source_id", 1), ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "salesops.followup.created", "followup", followup_id, {"customer_id": customer_id, "title": title})
        return self.followup_detail(ctx, followup_id)

    def followup_detail(self, ctx, followup_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_followups", ctx["org_id"], followup_id, "follow up task")
        row["customer"] = self._get_read("customers", ctx["org_id"], row["customer_id"], "customer")
        row["overdue"] = bool(row["status"] == "open" and row["due_on"] and row["due_on"] < date.today().isoformat())
        return row

    def list_followups(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT f.*,c.name AS customer_name,u.name AS assignee_name
                 FROM so_followups f JOIN customers c ON c.id=f.customer_id
                 LEFT JOIN users u ON u.id=f.assignee_id WHERE f.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_followups f WHERE f.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND f.status=?"
            count += " AND f.status=?"
            params.append(status)
        if str(self._query_value(query, "overdue") or "").lower() in ("1", "true", "yes"):
            on_date = _today(self._query_value(query, "on_date"))
            sql += " AND f.status='open' AND f.due_on IS NOT NULL AND f.due_on<?"
            count += " AND f.status='open' AND f.due_on IS NOT NULL AND f.due_on<?"
            params.append(on_date.isoformat())
        assignee = self._query_value(query, "assignee_id")
        if assignee:
            sql += " AND f.assignee_id=?"
            count += " AND f.assignee_id=?"
            params.append(int(assignee))
        customer = self._query_value(query, "customer_id")
        if customer:
            sql += " AND f.customer_id=?"
            count += " AND f.customer_id=?"
            params.append(int(customer))
        return self._list(query, sql + " ORDER BY (f.due_on IS NULL),f.due_on,f.id", params, count)

    def followup_transition(self, ctx, followup_id, action, body=None):
        body = body or {}
        self._require(ctx, "staff", "write")
        allowed = {"complete": (("open",), "done"), "cancel": (("open",), "cancelled"), "reopen": (("done", "cancelled"), "open")}
        if action not in allowed:
            raise ApiError(404, "follow up action not found")
        from_status, to_status = allowed[action]
        with self.db.tx() as conn:
            row = self._get(conn, "so_followups", ctx["org_id"], followup_id, "follow up task")
            if row["status"] not in from_status:
                raise ApiError(409, "follow up task cannot move from %s to %s" % (row["status"], to_status))
            if action == "complete":
                conn.execute( """UPDATE so_followups SET status='done',completed_by=?,
                       completed_at=CURRENT_TIMESTAMP WHERE id=?""", (ctx["user_id"], followup_id))
            elif action == "reopen":
                due_on = clean_date(body.get("due_on"), "due_on") or row["due_on"]
                conn.execute( """UPDATE so_followups SET status='open',completed_by=NULL,
                       completed_at=NULL,due_on=? WHERE id=?""", (due_on, followup_id))
            else:
                conn.execute("UPDATE so_followups SET status='cancelled' WHERE id=?", (followup_id,))
            self._audit(conn, ctx, "salesops.followup." + to_status, "followup", followup_id, {"from": row["status"]})
        return self.followup_detail(ctx, followup_id)

    def generate_followups(self, ctx, body):
        self._require(ctx, "staff", "write")
        kind = self._choice(body.get("kind"), "kind", ("segment", "expiring_quotes", "overdue_invoices"))
        title = clean_text(body.get("title") or "", "title", required=False, max_len=200)
        due_on = clean_date(body.get("due_on"), "due_on")
        priority = self._choice(body.get("priority"), "priority", ("low", "normal", "high", "urgent"), default="normal")
        on_date = _today(body.get("on_date"))
        created = []
        with self.db.tx() as conn:
            targets = []
            if kind == "segment":
                segment_id = clean_int(body.get("segment_id"), "segment_id", 1)
                self._get(conn, "so_segments", ctx["org_id"], segment_id, "segment")
                rows = conn.execute( """SELECT customer_id FROM so_segment_members WHERE org_id=? AND segment_id=?""",
                    (ctx["org_id"], segment_id)).fetchall()
                targets = [(row["customer_id"], "segment", segment_id) for row in rows]
                title = title or "Segment follow up"
            elif kind == "expiring_quotes":
                within = clean_int(body.get("within_days", 7), "within_days", 0, 366)
                rows = conn.execute( """SELECT id,customer_id FROM so_quotes WHERE org_id=?
                       AND status IN ('draft','sent') AND valid_until IS NOT NULL AND valid_until BETWEEN ? AND ?""",
                    (ctx["org_id"], on_date.isoformat(), (on_date + timedelta(days=within)).isoformat())).fetchall()
                targets = [(row["customer_id"], "quote", row["id"]) for row in rows]
                title = title or "Quote is expiring soon"
            else:
                rows = conn.execute( """SELECT i.id,i.customer_id FROM so_invoices i JOIN sales_orders o ON o.id=i.sales_order_id
                       WHERE i.org_id=? AND i.status='issued' AND i.due_on<? AND o.total_cents>o.paid_cents AND i.customer_id IS NOT NULL""",
                    (ctx["org_id"], on_date.isoformat())).fetchall()
                targets = [(row["customer_id"], "invoice", row["id"]) for row in rows]
                title = title or "Invoice payment is overdue"
                priority = "high" if body.get("priority") is None else priority
            for customer_id, source_type, source_id in targets:
                existing = conn.execute( """SELECT id FROM so_followups WHERE org_id=? AND customer_id=?
                       AND title=? AND status='open' AND source_type=? AND source_id=?""",
                    (ctx["org_id"], customer_id, title, source_type, source_id)).fetchone()
                if existing:
                    continue
                followup_id = conn.execute( """INSERT INTO so_followups(org_id,customer_id,assignee_id,title,
                       due_on,priority,source_type,source_id,created_by) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], customer_id, ctx["user_id"], title, due_on, priority, source_type, source_id, ctx["user_id"])).lastrowid
                created.append(followup_id)
            self._audit(conn, ctx, "salesops.followups.generated", "followup", None, {"kind": kind, "created": len(created)})
        return {"kind": kind, "created": len(created), "followup_ids": created}

    # ---------- backorders ----------
    def create_backorder(self, ctx, body):
        self._require(ctx, "staff", "write")
        customer_id = self._optional_int(body.get("customer_id"), "customer_id", 1)
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        product_id = clean_int(body.get("product_id"), "product_id", 1)
        qty = clean_int(body.get("qty"), "qty", 1, 1000000)
        on_date = _today(body.get("on_date"))
        with self.db.tx() as conn:
            if customer_id:
                self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
            self._get(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            product = self._get(conn, "products", ctx["org_id"], product_id, "product")
            if body.get("unit_price_cents") is not None:
                price = clean_int(body["unit_price_cents"], "unit_price_cents", 0)
            else:
                price = self.resolve_price(conn, ctx["org_id"], customer_id, product, qty, on_date,
                                           self._optional_int(body.get("price_list_id"), "price_list_id", 1) )["unit_price_cents"]
            backorder_id = conn.execute( """INSERT INTO so_backorders(org_id,customer_id,warehouse_id,product_id,
                   qty_ordered,unit_price_cents,priority,promised_on,source_type,note, created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], customer_id, warehouse_id, product_id, qty, price, clean_int(body.get("priority", 100), "priority", 0, 100000),
                 clean_date(body.get("promised_on"), "promised_on"), "manual",
                 clean_text(body.get("note") or "", "note", required=False, max_len=500), ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "salesops.backorder.created", "backorder", backorder_id, {"product_id": product_id, "qty": qty})
        return self.backorder_detail(ctx, backorder_id)

    def backorder_detail(self, ctx, backorder_id):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_backorders", ctx["org_id"], backorder_id, "backorder")
        row["qty_outstanding"] = row["qty_ordered"] - row["qty_allocated"]
        product = self._get_read("products", ctx["org_id"], row["product_id"], "product")
        row["sku"] = product["sku"]
        row["product_name"] = product["name"]
        balances = self.app.batch_balances(self.db.connect(), ctx["org_id"], product_id=row["product_id"], warehouse_id=row["warehouse_id"])
        today = date.today().isoformat()
        row["available_now"] = sum( max(batch["available"], 0) for batch in balances if not batch["expiry_date"] or batch["expiry_date"] >= today)
        return row

    def list_backorders(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT b.*,p.sku,p.name AS product_name,c.name AS customer_name,
                 b.qty_ordered-b.qty_allocated AS qty_outstanding
                 FROM so_backorders b JOIN products p ON p.id=b.product_id
                 LEFT JOIN customers c ON c.id=b.customer_id WHERE b.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_backorders b WHERE b.org_id=?"
        status = self._query_value(query, "status")
        if status:
            sql += " AND b.status=?"
            count += " AND b.status=?"
            params.append(status)
        warehouse_id = self._query_value(query, "warehouse_id")
        if warehouse_id:
            sql += " AND b.warehouse_id=?"
            count += " AND b.warehouse_id=?"
            params.append(int(warehouse_id))
        return self._list(query, sql + " ORDER BY b.priority,b.id", params, count)

    def cancel_backorder(self, ctx, backorder_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            row = self._get(conn, "so_backorders", ctx["org_id"], backorder_id, "backorder")
            if row["status"] in ("fulfilled", "cancelled"):
                raise ApiError(409, "backorder cannot be cancelled now")
            if row["sales_line_id"]:
                conn.execute( """UPDATE reservations SET status='released' WHERE sales_line_id=? AND status='active'""", (row["sales_line_id"],))
            if row["allocated_order_id"]:
                order = conn.execute("SELECT * FROM sales_orders WHERE id=?", (row["allocated_order_id"],)).fetchone()
                if order and order["status"] in ("draft", "reserved") and not order["paid_cents"]:
                    conn.execute( """UPDATE reservations SET status='released'
                           WHERE sales_order_id=? AND status='active'""", (row["allocated_order_id"],))
                    if row["source_type"] != "quote":
                        conn.execute( "UPDATE sales_orders SET status='cancelled' WHERE id=?", (row["allocated_order_id"],))
            conn.execute("UPDATE so_backorders SET status='cancelled' WHERE id=?", (backorder_id,))
            self._audit(conn, ctx, "salesops.backorder.cancelled", "backorder", backorder_id, {})
        return self.backorder_detail(ctx, backorder_id)

    def allocate_backorders(self, ctx, body):
        """Reserve newly arrived stock for open backorders in priority order."""
        self._require(ctx, "staff", "write")
        allow_partial = bool(body.get("allow_partial", True))
        warehouse_id = self._optional_int(body.get("warehouse_id"), "warehouse_id", 1)
        product_id = self._optional_int(body.get("product_id"), "product_id", 1)
        only_id = self._optional_int(body.get("backorder_id"), "backorder_id", 1)
        results = []
        with self.db.tx() as conn:
            sql = """SELECT * FROM so_backorders WHERE org_id=?
                     AND status IN ('open','partly_allocated')"""
            params = [ctx["org_id"]]
            if warehouse_id:
                sql += " AND warehouse_id=?"
                params.append(warehouse_id)
            if product_id:
                sql += " AND product_id=?"
                params.append(product_id)
            if only_id:
                sql += " AND id=?"
                params.append(only_id)
            rows = [dict(r) for r in conn.execute( sql + " ORDER BY priority,id", tuple(params)).fetchall()]
            today = date.today().isoformat()
            for row in rows:
                outstanding = row["qty_ordered"] - row["qty_allocated"]
                if outstanding <= 0:
                    continue
                balances = self.app.batch_balances( conn, ctx["org_id"], product_id=row["product_id"], warehouse_id=row["warehouse_id"])
                usable = [batch for batch in balances if not batch["expiry_date"] or batch["expiry_date"] >= today]
                available = sum(max(batch["available"], 0) for batch in usable)
                take_total = min(outstanding, available)
                if not take_total or (not allow_partial and take_total < outstanding):
                    results.append({"backorder_id": row["id"], "allocated": 0, "status": row["status"], "available": available})
                    continue
                order_id = row["allocated_order_id"]
                line_id = row["sales_line_id"]
                if order_id and line_id:
                    order = conn.execute("SELECT * FROM sales_orders WHERE id=?", (order_id,)).fetchone()
                    if not order or order["status"] in ("shipped", "cancelled"):
                        results.append({"backorder_id": row["id"], "allocated": 0, "status": row["status"], "error": "linked order is closed"})
                        continue
                else:
                    org = self._org(conn, ctx["org_id"])
                    priced = [{"product_id": row["product_id"], "qty": row["qty_ordered"],
                               "unit_price_cents": row["unit_price_cents"], "discount_bps": 0,
                               "gross_cents": row["qty_ordered"] * row["unit_price_cents"], "line_discount_cents": 0,
                               "line_total_cents": row["qty_ordered"] * row["unit_price_cents"]}]
                    subtotal = priced[0]["gross_cents"]
                    tax = _bps(subtotal, org["tax_bps"])
                    totals = {"subtotal_cents": subtotal, "discount_cents": 0, "tax_cents": tax, "total_cents": subtotal + tax}
                    order_id, _status, _none = self._create_order_from_priced( conn, ctx, row["customer_id"], row["warehouse_id"], priced,
                        totals, reserve=False, source_type="backorder", source_id=row["id"])
                    line_id = conn.execute( "SELECT id FROM sales_lines WHERE sales_order_id=?", (order_id,)).fetchone()["id"]
                    conn.execute( """UPDATE so_backorders SET allocated_order_id=?,sales_line_id=? WHERE id=?""", (order_id, line_id, row["id"]))
                remaining = take_total
                for batch in usable:
                    if not remaining:
                        break
                    take = min(remaining, max(batch["available"], 0))
                    if take > 0:
                        conn.execute( """INSERT INTO reservations(org_id,sales_order_id, sales_line_id,batch_id,qty) VALUES(?,?,?,?,?)""",
                            (ctx["org_id"], order_id, line_id, batch["id"], take))
                        remaining -= take
                allocated = row["qty_allocated"] + take_total
                status = "allocated" if allocated >= row["qty_ordered"] else "partly_allocated"
                conn.execute( "UPDATE so_backorders SET qty_allocated=?,status=? WHERE id=?", (allocated, status, row["id"]))
                if status == "allocated":
                    short = conn.execute( """SELECT COUNT(*) AS n FROM so_backorders WHERE allocated_order_id=? AND status IN
                           ('open','partly_allocated')""", (order_id,)).fetchone()["n"]
                    order = conn.execute("SELECT status FROM sales_orders WHERE id=?", (order_id,)).fetchone()
                    if not short and order["status"] == "draft":
                        conn.execute( "UPDATE sales_orders SET status='reserved' WHERE id=?", (order_id,))
                self._audit(conn, ctx, "salesops.backorder.allocated", "backorder",
                            row["id"], {"allocated": take_total, "order_id": order_id, "status": status})
                results.append({"backorder_id": row["id"], "allocated": take_total,
                                "qty_allocated": allocated, "status": status, "sales_order_id": order_id})
        return {"results": results, "allocated_units": sum(item["allocated"] for item in results)}

    def fulfil_backorder(self, ctx, backorder_id):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            row = self._get(conn, "so_backorders", ctx["org_id"], backorder_id, "backorder")
            if row["status"] != "allocated":
                raise ApiError(409, "only an allocated backorder can be fulfilled")
            order = conn.execute("SELECT status FROM sales_orders WHERE id=?", (row["allocated_order_id"],)).fetchone()
            if not order or order["status"] != "shipped":
                raise ApiError(409, "ship the allocated order before fulfilment")
            conn.execute("UPDATE so_backorders SET status='fulfilled' WHERE id=?", (backorder_id,))
            self._audit(conn, ctx, "salesops.backorder.fulfilled", "backorder", backorder_id, {})
        return self.backorder_detail(ctx, backorder_id)

    # ---------- invoice documents and statements ----------
    def issue_invoice(self, ctx, body):
        self._require(ctx, "staff", "write")
        order_id = clean_int(body.get("sales_order_id"), "sales_order_id", 1)
        issued_on = _today(body.get("issued_on"))
        due_on = clean_date(body.get("due_on"), "due_on")
        with self.db.tx() as conn:
            order = self._get(conn, "sales_orders", ctx["org_id"], order_id, "sales order")
            if order["status"] == "cancelled":
                raise ApiError(409, "cancelled order cannot be invoiced")
            existing = conn.execute( "SELECT * FROM so_invoices WHERE org_id=? AND sales_order_id=?", (ctx["org_id"], order_id)).fetchone()
            if existing:
                if existing["status"] == "void":
                    raise ApiError(409, "invoice was voided for this order")
                invoice_id = existing["id"]
            else:
                if not due_on:
                    terms = 0
                    if order["customer_id"]:
                        profile = conn.execute( """SELECT terms_days FROM so_credit_profiles
                               WHERE org_id=? AND customer_id=?""", (ctx["org_id"], order["customer_id"])).fetchone()
                        terms = profile["terms_days"] if profile else 0
                    due_on = (issued_on + timedelta(days=terms)).isoformat()
                if due_on < issued_on.isoformat():
                    raise ApiError(422, "due_on must not be before issued_on")
                snapshot = self._invoice_snapshot(conn, ctx, order, issued_on, due_on, body)
                invoice_id = conn.execute( """INSERT INTO so_invoices(org_id,sales_order_id,customer_id,
                       issued_on,due_on,subtotal_cents,discount_cents,tax_cents, total_cents,snapshot,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], order_id, order["customer_id"], issued_on.isoformat(), due_on, order["subtotal_cents"],
                     order["discount_cents"], order["tax_cents"], order["total_cents"], json.dumps(snapshot), ctx["user_id"])).lastrowid
                number = self._number(conn, "so_invoices", invoice_id, "INV")
                snapshot["number"] = number
                conn.execute("UPDATE so_invoices SET snapshot=? WHERE id=?", (json.dumps(snapshot), invoice_id))
                self._audit(conn, ctx, "salesops.invoice.issued", "invoice", invoice_id,
                            {"sales_order_id": order_id, "number": number, "total_cents": order["total_cents"]})
        return self.invoice_document(ctx, invoice_id)

    def _invoice_snapshot(self, conn, ctx, order, issued_on, due_on, body):
        org = self._org(conn, ctx["org_id"])
        customer = None
        if order["customer_id"]:
            customer = self._get(conn, "customers", ctx["org_id"], order["customer_id"], "customer")
        warehouse = self._get(conn, "warehouses", ctx["org_id"], order["warehouse_id"], "warehouse")
        lines = [dict(r) for r in conn.execute( """SELECT l.product_id,p.sku,p.name,l.qty,l.unit_price_cents,
               l.discount_bps,l.line_total_cents FROM sales_lines l JOIN products p ON p.id=l.product_id WHERE l.sales_order_id=?
               ORDER BY l.id""", (order["id"],)).fetchall()]
        promotions = [dict(r) for r in conn.execute( """SELECT a.code,a.discount_cents,p.name FROM so_applied_promotions a
               JOIN so_promotions p ON p.id=a.promotion_id WHERE a.sales_order_id=?""", (order["id"],)).fetchall()]
        return { "document": "invoice", "number": "", "issued_on": issued_on.isoformat(), "due_on": due_on,
            "currency": org["currency"], "tax_bps": org["tax_bps"], "seller": {"name": org["name"]},
            "buyer": ({"id": customer["id"], "name": customer["name"], "email": customer["email"], "phone": customer["phone"],
                       "address": customer["address"], "tax_id": customer["tax_id"]} if customer else None),
            "warehouse": {"id": warehouse["id"], "name": warehouse["name"], "code": warehouse["code"], "address": warehouse["address"]},
            "sales_order_id": order["id"], "lines": lines, "promotions": promotions,
            "subtotal_cents": order["subtotal_cents"], "discount_cents": order["discount_cents"],
            "tax_cents": order["tax_cents"], "total_cents": order["total_cents"], "payment_instructions": clean_text(
                body.get("payment_instructions") or "", "payment_instructions", required=False, max_len=1000),
            "notes": clean_text(body.get("notes") or "", "notes", required=False, max_len=1000)}

    def invoice_document(self, ctx, invoice_id, query=None):
        self._require(ctx, "viewer", "read")
        row = self._get_read("so_invoices", ctx["org_id"], invoice_id, "invoice")
        order = self._get_read("sales_orders", ctx["org_id"], row["sales_order_id"], "sales order")
        payments = self.db.query( "SELECT * FROM payments WHERE org_id=? AND sales_order_id=? ORDER BY id", (ctx["org_id"], row["sales_order_id"]))
        on_date = _today(self._query_value(query, "on_date"))
        balance = order["total_cents"] - order["paid_cents"]
        if row["status"] == "void":
            status = "void"
        elif balance <= 0:
            status = "paid"
        elif row["due_on"] < on_date.isoformat():
            status = "overdue"
        elif order["paid_cents"]:
            status = "partly_paid"
        else:
            status = "issued"
        document = json.loads(row["snapshot"] or "{}")
        document.update({"id": row["id"], "number": row["number"], "status": status,
                         "paid_cents": order["paid_cents"], "balance_cents": balance, "payments": payments,
                         "days_overdue": max((on_date - date.fromisoformat( row["due_on"])).days, 0) if status == "overdue" else 0})
        return document

    def list_invoices(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT i.*,c.name AS customer_name,o.paid_cents,
                 o.total_cents-o.paid_cents AS balance_cents
                 FROM so_invoices i JOIN sales_orders o ON o.id=i.sales_order_id
                 LEFT JOIN customers c ON c.id=i.customer_id WHERE i.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_invoices i WHERE i.org_id=?"
        customer_id = self._query_value(query, "customer_id")
        if customer_id:
            sql += " AND i.customer_id=?"
            count += " AND i.customer_id=?"
            params.append(int(customer_id))
        if str(self._query_value(query, "overdue") or "").lower() in ("1", "true", "yes"):
            on_date = _today(self._query_value(query, "on_date"))
            sql += """ AND i.status='issued' AND i.due_on<?
                       AND o.total_cents>o.paid_cents"""
            count += " AND i.status='issued' AND i.due_on<?"
            params.append(on_date.isoformat())
        return self._list(query, sql + " ORDER BY i.id DESC", params, count)

    def void_invoice(self, ctx, invoice_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            row = self._get(conn, "so_invoices", ctx["org_id"], invoice_id, "invoice")
            if row["status"] == "void":
                raise ApiError(409, "invoice is already void")
            order = self._get(conn, "sales_orders", ctx["org_id"], row["sales_order_id"], "sales order")
            if order["paid_cents"]:
                raise ApiError(409, "paid invoice cannot be voided")
            conn.execute("UPDATE so_invoices SET status='void' WHERE id=?", (invoice_id,))
            self._audit(conn, ctx, "salesops.invoice.voided", "invoice", invoice_id, {})
        return self.invoice_document(ctx, invoice_id)

    def customer_statement(self, ctx, customer_id, query=None, body=None):
        self._require(ctx, "viewer", "read")
        source = body or {}
        period_start = clean_date( source.get("period_start") or self._query_value(query, "period_start"), "period_start")
        period_end = clean_date( source.get("period_end") or self._query_value(query, "period_end"), "period_end")
        today = date.today()
        period_end = period_end or today.isoformat()
        period_start = period_start or (today - timedelta(days=90)).isoformat()
        if period_end < period_start:
            raise ApiError(422, "period_end must not be before period_start")
        conn = self.db.connect()
        customer = self._get(conn, "customers", ctx["org_id"], customer_id, "customer")
        org = self._org(conn, ctx["org_id"])
        orders = [dict(r) for r in conn.execute( """SELECT o.*,i.number AS invoice_number,i.due_on FROM sales_orders o
               LEFT JOIN so_invoices i ON i.sales_order_id=o.id AND i.status='issued' WHERE o.org_id=? AND o.customer_id=? AND o.status<>'cancelled'
               ORDER BY o.created_at,o.id""", (ctx["org_id"], customer_id)).fetchall()]
        payments = [dict(r) for r in conn.execute( """SELECT p.* FROM payments p JOIN sales_orders o ON o.id=p.sales_order_id
               WHERE p.org_id=? AND o.customer_id=? ORDER BY p.created_at,p.id""", (ctx["org_id"], customer_id)).fetchall()]
        notes = [dict(r) for r in conn.execute( """SELECT * FROM so_credit_notes WHERE org_id=? AND customer_id=?
               AND status IN ('issued','partly_applied','applied') ORDER BY issued_on,id""", (ctx["org_id"], customer_id)).fetchall()]
        refunds = [dict(r) for r in conn.execute( """SELECT * FROM so_refunds WHERE org_id=? AND customer_id=?
               ORDER BY created_at,id""", (ctx["org_id"], customer_id)).fetchall()]

        def order_day(order):
            return str(order["created_at"])[:10]

        opening = 0
        for order in orders:
            if order_day(order) < period_start:
                opening += order["total_cents"]
        for payment in payments:
            if str(payment["created_at"])[:10] < period_start:
                opening -= payment["amount_cents"]
        for note in notes:
            if note["issued_on"] < period_start:
                applied_before = sum(
                    payment["amount_cents"] for payment in payments
                    if payment["method"] == "credit_note"
                    and payment["reference"].startswith(note["number"] + "A")
                    and str(payment["created_at"])[:10] < period_start)
                opening -= note["amount_cents"] - applied_before
        entries = []
        for order in orders:
            day = order_day(order)
            if period_start <= day <= period_end:
                entries.append({"date": day, "kind": "order", "reference": order["invoice_number"] or ("SO%d" % order["id"]),
                                "sales_order_id": order["id"], "debit_cents": order["total_cents"], "credit_cents": 0, "due_on": order["due_on"]})
        for payment in payments:
            day = str(payment["created_at"])[:10]
            if period_start <= day <= period_end:
                entries.append({"date": day, "kind": "payment", "reference": payment["reference"],
                                "sales_order_id": payment["sales_order_id"], "method": payment["method"],
                                "debit_cents": 0, "credit_cents": payment["amount_cents"]})
        for note in notes:
            remaining = note["amount_cents"] - note["applied_cents"]
            if remaining and period_start <= note["issued_on"] <= period_end:
                entries.append({"date": note["issued_on"], "kind": "credit_available", "reference": note["number"],
                                "sales_order_id": note["sales_order_id"], "debit_cents": 0, "credit_cents": remaining})
        entries.sort(key=lambda item: (item["date"], item["kind"], item["reference"]))
        running = opening
        for entry in entries:
            running += entry["debit_cents"] - entry["credit_cents"]
            entry["balance_cents"] = running
        period_refunds = sum(item["amount_cents"] for item in refunds if period_start <= str(item["created_at"])[:10] <= period_end)
        return {"customer": customer, "currency": org["currency"], "period_start": period_start, "period_end": period_end,
                "opening_cents": opening, "closing_cents": running, "entries": entries, "totals": {
                    "debit_cents": sum(item["debit_cents"] for item in entries),
                    "credit_cents": sum(item["credit_cents"] for item in entries), "refunds_cents": period_refunds},
                "aging": self._aging(conn, ctx["org_id"], customer_id, date.fromisoformat(period_end)),
                "credit": self.credit_check(conn, ctx["org_id"], customer_id, 0, date.fromisoformat(period_end))}

    def save_statement(self, ctx, customer_id, body):
        self._require(ctx, "staff", "write")
        statement = self.customer_statement(ctx, customer_id, body=body)
        with self.db.tx() as conn:
            statement_id = conn.execute( """INSERT INTO so_statements(org_id,customer_id,period_start,period_end,
                   opening_cents,closing_cents,snapshot,created_by) VALUES(?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], customer_id, statement["period_start"], statement["period_end"], statement["opening_cents"],
                 statement["closing_cents"], json.dumps(statement), ctx["user_id"])).lastrowid
            self._audit(conn, ctx, "salesops.statement.saved", "statement", statement_id, {"customer_id": customer_id,
                         "closing_cents": statement["closing_cents"]})
        statement["id"] = statement_id
        return statement

    def list_statements(self, ctx, query):
        self._require(ctx, "viewer", "read")
        sql = """SELECT s.id,s.org_id,s.customer_id,s.period_start,s.period_end,
                 s.opening_cents,s.closing_cents,s.created_at,c.name AS customer_name
                 FROM so_statements s JOIN customers c ON c.id=s.customer_id
                 WHERE s.org_id=?"""
        params = [ctx["org_id"]]
        count = "SELECT COUNT(*) AS n FROM so_statements s WHERE s.org_id=?"
        customer_id = self._query_value(query, "customer_id")
        if customer_id:
            sql += " AND s.customer_id=?"
            count += " AND s.customer_id=?"
            params.append(int(customer_id))
        return self._list(query, sql + " ORDER BY s.id DESC", params, count)

    def dashboard(self, ctx, query=None):
        self._require(ctx, "viewer", "read")
        on_date = _today(self._query_value(query, "on_date"))
        conn = self.db.connect()
        org_id = ctx["org_id"]

        def one(sql, params=(org_id,)):
            return dict(conn.execute(sql, params).fetchone())

        quotes = one("""SELECT COUNT(*) AS open_count, COALESCE(SUM(total_cents),0) AS open_value_cents,
                        COALESCE(SUM(CASE WHEN valid_until IS NOT NULL AND valid_until BETWEEN ? AND ? THEN 1 ELSE 0 END),0) AS expiring_count
                        FROM so_quotes WHERE org_id=? AND status IN ('draft','sent','accepted')""",
                     (on_date.isoformat(), (on_date + timedelta(days=7)).isoformat(), org_id))
        returns = one("""SELECT COUNT(*) AS pending_count FROM so_returns WHERE org_id=? AND status IN
                         ('requested','approved','received','inspected')""")
        recurring = one("""SELECT COUNT(*) AS due_count FROM so_recurring_orders
                           WHERE org_id=? AND status='active' AND next_run_on<=?""", (org_id, on_date.isoformat()))
        deliveries = one("""SELECT COALESCE(SUM(CASE WHEN status='dispatched' THEN 1 ELSE 0 END),0)
                             AS dispatched_count, COALESCE(SUM(CASE WHEN status='partly_delivered'
                             THEN 1 ELSE 0 END),0) AS partly_delivered_count FROM so_delivery_notes WHERE org_id=?""")
        exceptions = one("""SELECT COUNT(*) AS open_count FROM so_delivery_exceptions WHERE org_id=? AND status='open'""")
        commissions = one("""SELECT COALESCE(SUM(CASE WHEN status='pending' THEN amount_cents ELSE 0 END),0) AS pending_cents,
                             COALESCE(SUM(CASE WHEN status='approved' THEN amount_cents ELSE 0 END),0) AS approved_cents
                             FROM so_commissions WHERE org_id=?""")
        backorders = one("""SELECT COUNT(*) AS open_count, COALESCE(SUM(qty_ordered-qty_allocated),0) AS open_units
                            FROM so_backorders WHERE org_id=? AND status IN ('open','partly_allocated')""")
        invoices = one("""SELECT COUNT(*) AS overdue_count, COALESCE(SUM(o.total_cents-o.paid_cents),0) AS overdue_cents
                          FROM so_invoices i JOIN sales_orders o ON o.id=i.sales_order_id
                          WHERE i.org_id=? AND i.status='issued' AND i.due_on<? AND o.total_cents>o.paid_cents""", (org_id, on_date.isoformat()))
        followups = one("""SELECT COUNT(*) AS overdue_count FROM so_followups WHERE org_id=? AND status='open' AND due_on IS NOT NULL
                           AND due_on<?""", (org_id, on_date.isoformat()))
        holds = one("""SELECT COUNT(*) AS active_count, COALESCE(SUM(amount_cents),0) AS amount_cents
                       FROM so_credit_holds WHERE org_id=? AND status='active'""")
        quarantine = one("""SELECT COALESCE(SUM(qty),0) AS held_units FROM so_quarantine_items WHERE org_id=? AND status='held'""")
        return {"on_date": on_date.isoformat(), "quotes": quotes, "returns": returns, "recurring": recurring, "deliveries": deliveries,
                "delivery_exceptions": exceptions, "commissions": commissions,
                "backorders": backorders, "invoices": invoices, "followups": followups, "credit_holds": holds, "quarantine": quarantine}

    # ---------- routing ----------
    def handle(self, ctx, method, path, query, body):
        if not path or not path.startswith("/api/salesops"):
            return None
        body = body or {}
        if not isinstance(body, dict):
            raise ApiError(422, "body must be a json object")
        rest = path[len("/api/salesops"):]
        if rest and not rest.startswith("/"):
            return None
        parts = [part for part in rest.split("/") if part]
        method = (method or "").upper()

        def ident(index):
            try:
                value = int(parts[index])
            except (IndexError, ValueError):
                raise ApiError(404, "route not found")
            if value < 1:
                raise ApiError(404, "route not found")
            return value

        if not parts:
            if method == "GET":
                return 200, self.dashboard(ctx, query)
            raise ApiError(404, "route not found")
        head = parts[0]

        if head == "dashboard" and len(parts) == 1 and method == "GET":
            return 200, self.dashboard(ctx, query)

        if head == "price_lists":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_price_lists(ctx, query)
                if method == "POST":
                    return 201, self.create_price_list(ctx, body)
            if len(parts) == 2:
                if method == "GET":
                    return 200, self.price_list_detail(ctx, ident(1))
                if method in ("PATCH", "PUT"):
                    return 200, self.update_price_list(ctx, ident(1), body)
            if len(parts) == 3 and parts[2] == "items" and method == "POST":
                return 201, self.add_price_item(ctx, ident(1), body)
            if len(parts) == 4 and parts[2] == "items" and method == "DELETE":
                return 200, self.remove_price_item(ctx, ident(1), ident(3))

        if head == "pricing":
            if len(parts) == 2 and parts[1] == "resolve" and method == "POST":
                return 200, self.price_preview(ctx, body)
            if len(parts) == 3 and parts[1] == "customers":
                if method == "GET":
                    return 200, self.customer_pricing(ctx, ident(2))
                if method in ("POST", "PUT", "PATCH"):
                    return 200, self.assign_customer_pricing(ctx, ident(2), body)

        if head == "promotions":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_promotions(ctx, query)
                if method == "POST":
                    return 201, self.create_promotion(ctx, body)
            if len(parts) == 2 and parts[1] == "preview" and method == "POST":
                return 200, self.promotion_preview(ctx, body)
            if len(parts) == 2:
                if method == "GET":
                    return 200, self.promotion_detail(ctx, ident(1))
                if method in ("PATCH", "PUT"):
                    return 200, self.update_promotion(ctx, ident(1), body)
            if len(parts) == 3 and parts[2] == "coupons" and method == "POST":
                return 201, self.create_coupon(ctx, ident(1), body)

        if head == "quotes":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_quotes(ctx, query)
                if method == "POST":
                    return 201, self.create_quote(ctx, body)
            if len(parts) == 2 and parts[1] == "expire" and method == "POST":
                return 200, self.expire_quotes(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.quote_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                action = parts[2]
                if action == "convert":
                    return 201, self.convert_quote(ctx, ident(1), body)
                if action == "clone":
                    return 201, self.clone_quote(ctx, ident(1), body)
                return 200, self.quote_transition(ctx, ident(1), action, body)

        if head == "orders" and len(parts) == 3 and parts[2] == "promotions" and method == "POST":
            return 200, self.apply_promotions_to_order(ctx, ident(1), body)

        if head == "credit":
            if len(parts) == 2 and parts[1] == "expire_holds" and method == "POST":
                return 200, self.expire_credit_holds(ctx, body)
            if len(parts) == 3 and parts[1] == "customers":
                if method == "GET":
                    return 200, self.credit_status(ctx, ident(2), query)
                if method in ("POST", "PUT", "PATCH"):
                    return 200, self.set_credit_profile(ctx, ident(2), body)
            if len(parts) == 4 and parts[1] == "customers" and method == "POST":
                if parts[3] == "check":
                    return 200, self.credit_check_endpoint(ctx, ident(2), body)
                if parts[3] == "holds":
                    return 201, self.place_credit_hold(ctx, ident(2), body)
            if len(parts) == 4 and parts[1] == "holds" and parts[3] == "release" and method == "POST":
                return 200, self.release_credit_hold(ctx, ident(2))

        if head == "returns":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_returns(ctx, query)
                if method == "POST":
                    return 201, self.create_return(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.return_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                action = parts[2]
                if action == "receive":
                    return 200, self.receive_return(ctx, ident(1), body)
                if action == "inspect":
                    return 200, self.inspect_return(ctx, ident(1), body)
                if action == "complete":
                    return 200, self.complete_return(ctx, ident(1), body)
                return 200, self.return_transition(ctx, ident(1), action, body)

        if head == "quarantine":
            if len(parts) == 1 and method == "GET":
                return 200, self.list_quarantine(ctx, query)
            if len(parts) == 3 and method == "POST":
                return 200, self.quarantine_action(ctx, ident(1), parts[2], body)

        if head == "credit_notes":
            if len(parts) == 1 and method == "GET":
                return 200, self.list_credit_notes(ctx, query)
            if len(parts) == 3 and method == "POST":
                if parts[2] == "apply":
                    return 200, self.apply_credit_note(ctx, ident(1), body)
                if parts[2] == "void":
                    return 200, self.void_credit_note(ctx, ident(1))

        if head == "recurring":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_recurring(ctx, query)
                if method == "POST":
                    return 201, self.create_recurring(ctx, body)
            if len(parts) == 2 and parts[1] == "generate" and method == "POST":
                return 200, self.generate_recurring(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.recurring_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                return 200, self.recurring_transition(ctx, ident(1), parts[2])

        if head == "deliveries":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_deliveries(ctx, query)
                if method == "POST":
                    return 201, self.create_delivery(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.delivery_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                action = parts[2]
                if action == "pod":
                    return 200, self.record_pod(ctx, ident(1), body)
                if action == "exceptions":
                    return 201, self.create_delivery_exception(ctx, ident(1), body)
                return 200, self.delivery_transition(ctx, ident(1), action, body)

        if head == "delivery_exceptions":
            if len(parts) == 1 and method == "GET":
                return 200, self.list_delivery_exceptions(ctx, query)
            if len(parts) == 3 and parts[2] == "resolve" and method == "POST":
                return 200, self.resolve_delivery_exception(ctx, ident(1), body)

        if head == "commissions":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_commissions(ctx, query)
                if method == "POST":
                    return 201, self.accrue_commission(ctx, body)
            if len(parts) == 2 and parts[1] == "summary" and method == "GET":
                return 200, self.commission_summary(ctx, query)
            if len(parts) == 2 and parts[1] == "plans":
                if method == "GET":
                    return 200, self.list_commission_plans(ctx, query)
                if method == "POST":
                    return 201, self.create_commission_plan(ctx, body)
            if len(parts) == 3 and parts[1] == "plans" and method == "GET":
                return 200, self.commission_plan_detail(ctx, ident(2))
            if len(parts) == 2 and parts[1] == "payouts":
                if method == "GET":
                    return 200, self.list_payouts(ctx, query)
                if method == "POST":
                    return 201, self.create_payout(ctx, body)
            if len(parts) == 3 and parts[1] == "payouts" and method == "GET":
                return 200, self.payout_detail(ctx, ident(2))
            if len(parts) == 4 and parts[1] == "payouts" and method == "POST":
                return 200, self.payout_transition(ctx, ident(2), parts[3], body)
            if len(parts) == 2 and method == "GET":
                return 200, self.commission_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                return 200, self.commission_transition(ctx, ident(1), parts[2])

        if head == "segments":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_segments(ctx, query)
                if method == "POST":
                    return 201, self.create_segment(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.segment_detail(ctx, ident(1))
            if len(parts) == 3 and parts[2] == "refresh" and method == "POST":
                return 200, self.refresh_segment(ctx, ident(1), body)
            if len(parts) == 4 and parts[2] == "members":
                if method == "POST":
                    return 200, self.segment_member(ctx, ident(1), ident(3), add=True)
                if method == "DELETE":
                    return 200, self.segment_member(ctx, ident(1), ident(3), add=False)

        if head == "followups":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_followups(ctx, query)
                if method == "POST":
                    return 201, self.create_followup(ctx, body)
            if len(parts) == 2 and parts[1] == "generate" and method == "POST":
                return 201, self.generate_followups(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.followup_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                return 200, self.followup_transition(ctx, ident(1), parts[2], body)

        if head == "backorders":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_backorders(ctx, query)
                if method == "POST":
                    return 201, self.create_backorder(ctx, body)
            if len(parts) == 2 and parts[1] == "allocate" and method == "POST":
                return 200, self.allocate_backorders(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.backorder_detail(ctx, ident(1))
            if len(parts) == 3 and method == "POST":
                if parts[2] == "cancel":
                    return 200, self.cancel_backorder(ctx, ident(1))
                if parts[2] == "fulfil":
                    return 200, self.fulfil_backorder(ctx, ident(1))

        if head == "invoices":
            if len(parts) == 1:
                if method == "GET":
                    return 200, self.list_invoices(ctx, query)
                if method == "POST":
                    return 201, self.issue_invoice(ctx, body)
            if len(parts) == 2 and method == "GET":
                return 200, self.invoice_document(ctx, ident(1), query)
            if len(parts) == 3 and parts[2] == "void" and method == "POST":
                return 200, self.void_invoice(ctx, ident(1))

        if head == "statements":
            if len(parts) == 1 and method == "GET":
                return 200, self.list_statements(ctx, query)
            if len(parts) == 3 and parts[1] == "customers":
                if method == "GET":
                    return 200, self.customer_statement(ctx, ident(2), query=query)
                if method == "POST":
                    return 201, self.save_statement(ctx, ident(2), body)

        raise ApiError(404, "route not found")
