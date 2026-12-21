"""Platform operations for StockVault.

Organisation settings, feature flags, approvals, tasks, notifications,
document templates, imports, exports, backups, data quality, search,
saved views, usage metering, rate limits, retention and audit export.

Integration contract
    SCHEMA is idempotent DDL for every table owned by this module.
    PlatformOpsService(app) binds to the core App, applies SCHEMA and
    reuses the core clean_text, clean_int, ApiError, audit and require
    helpers so error identity and the audit hash chain stay unified.
    handle(method, path, query, body, ctx) returns a status and data
    pair for paths under /api/platformops and returns None for other
    paths so the core router can fall through. ctx is the dict built
    by App.authenticate. A WSGI environ may be passed instead of ctx.

Security rules applied throughout
    Every query is scoped by org_id from ctx, never from the body.
    Role and token scope checks run through app.require on every route.
    Mutations run in one immediate transaction with their audit entry,
    activity entry and notifications, so a failure rolls back all.
    Template variable values are HTML escaped before rendering.
    Backup manifests exclude credential columns and volatile tables.
"""

import csv
import hashlib
import html
import io
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

ROLE_RANK = {"viewer": 1, "staff": 2, "manager": 3, "admin": 4, "owner": 5}; ROLES = tuple(ROLE_RANK); MAX_ROWS = 2000; MAX_EXPORT_ROWS = 5000
MAX_JSON_BYTES = 65536

class ApiError(Exception):
    """Fallback error type replaced by the core class on service init."""

    def __init__(self, status, message, code="error"):
        self.status, self.message, self.code = status, message, code

def clean_text(value, field, required=True, max_len=500):
    if value is None: value = ""
    if not isinstance(value, str): raise ApiError(422, field + " must be text")
    value = value.strip()
    if required and not value: raise ApiError(422, field + " is required")
    if len(value) > max_len: raise ApiError(422, field + " is too long")
    return value

def clean_int(value, field, minimum=None, maximum=10_000_000_000):
    if isinstance(value, bool) or not isinstance(value, int): raise ApiError(422, field + " must be a whole number")
    if minimum is not None and value < minimum: raise ApiError(422, field + " is below the allowed minimum")
    if value > maximum: raise ApiError(422, field + " is too large")
    return value

def now():
    return datetime.now(timezone.utc)

def iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS plat_settings( org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, key TEXT NOT NULL, value_json TEXT NOT NULL,
    updated_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(org_id, key) );
CREATE TABLE IF NOT EXISTS plat_feature_flags( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    key TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 0,
    rollout_bps INTEGER NOT NULL DEFAULT 10000 CHECK(rollout_bps BETWEEN 0 AND 10000), roles_json TEXT NOT NULL DEFAULT '[]',
    created_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, key) );
CREATE TABLE IF NOT EXISTS plat_approval_workflows( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL, entity_type TEXT NOT NULL DEFAULT 'generic', description TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, name) );
CREATE TABLE IF NOT EXISTS plat_approval_steps( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    workflow_id INTEGER NOT NULL REFERENCES plat_approval_workflows(id) ON DELETE CASCADE, position INTEGER NOT NULL CHECK(position >= 1),
    name TEXT NOT NULL, approver_role TEXT NOT NULL DEFAULT 'manager', approver_user_id INTEGER REFERENCES users(id),
    required_approvals INTEGER NOT NULL DEFAULT 1 CHECK(required_approvals >= 1), sla_hours INTEGER NOT NULL DEFAULT 48 CHECK(sla_hours >= 1),
    escalation_role TEXT, escalation_user_id INTEGER REFERENCES users(id), UNIQUE(workflow_id, position) );
CREATE TABLE IF NOT EXISTS plat_approval_requests( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    workflow_id INTEGER NOT NULL REFERENCES plat_approval_workflows(id), entity_type TEXT NOT NULL DEFAULT 'generic', entity_id INTEGER,
    title TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', amount_cents INTEGER NOT NULL DEFAULT 0 CHECK(amount_cents >= 0),
    status TEXT NOT NULL DEFAULT 'pending', current_position INTEGER NOT NULL DEFAULT 1, round INTEGER NOT NULL DEFAULT 1,
    requested_by INTEGER NOT NULL REFERENCES users(id), decided_at TEXT, version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_approval_request_steps( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    request_id INTEGER NOT NULL REFERENCES plat_approval_requests(id) ON DELETE CASCADE, position INTEGER NOT NULL, name TEXT NOT NULL,
    approver_role TEXT NOT NULL DEFAULT 'manager', approver_user_id INTEGER REFERENCES users(id), delegated_to_id INTEGER REFERENCES users(id),
    required_approvals INTEGER NOT NULL DEFAULT 1, sla_hours INTEGER NOT NULL DEFAULT 48, escalation_role TEXT,
    escalation_user_id INTEGER REFERENCES users(id), status TEXT NOT NULL DEFAULT 'waiting', due_at TEXT, escalated_at TEXT,
    escalation_count INTEGER NOT NULL DEFAULT 0, UNIQUE(request_id, position) );
CREATE TABLE IF NOT EXISTS plat_approval_actions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    request_id INTEGER NOT NULL REFERENCES plat_approval_requests(id) ON DELETE CASCADE, step_position INTEGER NOT NULL,
    round INTEGER NOT NULL DEFAULT 1, actor_id INTEGER NOT NULL REFERENCES users(id), action TEXT NOT NULL, comment TEXT NOT NULL DEFAULT '',
    delegated_from_id INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_delegations( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    from_user_id INTEGER NOT NULL REFERENCES users(id), to_user_id INTEGER NOT NULL REFERENCES users(id),
    workflow_id INTEGER REFERENCES plat_approval_workflows(id) ON DELETE CASCADE, reason TEXT NOT NULL DEFAULT '', starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, CHECK(from_user_id <> to_user_id), CHECK(ends_at > starts_at) );
CREATE TABLE IF NOT EXISTS plat_tasks( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open', priority TEXT NOT NULL DEFAULT 'normal',
    assignee_id INTEGER REFERENCES users(id), created_by INTEGER NOT NULL REFERENCES users(id), entity_type TEXT NOT NULL DEFAULT '',
    entity_id INTEGER, due_at TEXT, completed_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_comments( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES plat_tasks(id) ON DELETE CASCADE, entity_type TEXT NOT NULL DEFAULT '', entity_id INTEGER,
    author_id INTEGER NOT NULL REFERENCES users(id), body TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_mentions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL, source_id INTEGER NOT NULL, mentioned_user_id INTEGER NOT NULL REFERENCES users(id),
    mentioned_by INTEGER NOT NULL REFERENCES users(id), seen_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_activity( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    actor_id INTEGER REFERENCES users(id), verb TEXT NOT NULL, entity_type TEXT NOT NULL DEFAULT '', entity_id INTEGER, summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_notifications( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
    entity_type TEXT NOT NULL DEFAULT '', entity_id INTEGER, delivery_mode TEXT NOT NULL DEFAULT 'immediate', dedupe_key TEXT, read_at TEXT,
    digested_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE UNIQUE INDEX IF NOT EXISTS idx_plat_notifications_dedupe ON plat_notifications(org_id, user_id, dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS plat_notification_prefs( org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, kind TEXT NOT NULL, in_app INTEGER NOT NULL DEFAULT 1,
    email_enabled INTEGER NOT NULL DEFAULT 0, digest_mode TEXT NOT NULL DEFAULT 'immediate', quiet_start INTEGER CHECK(quiet_start BETWEEN 0 AND 23),
    quiet_end INTEGER CHECK(quiet_end BETWEEN 0 AND 23), updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(org_id, user_id, kind) );
CREATE TABLE IF NOT EXISTS plat_digest_rules( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '*',
    frequency TEXT NOT NULL DEFAULT 'daily', hour_utc INTEGER NOT NULL DEFAULT 7 CHECK(hour_utc BETWEEN 0 AND 23),
    weekday INTEGER CHECK(weekday BETWEEN 0 AND 6), enabled INTEGER NOT NULL DEFAULT 1, last_run_at TEXT, next_run_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, user_id, name) );
CREATE TABLE IF NOT EXISTS plat_templates( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, key TEXT NOT NULL,
    name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'generic', subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, key) );
CREATE TABLE IF NOT EXISTS plat_documents( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    template_id INTEGER REFERENCES plat_templates(id), kind TEXT NOT NULL, entity_type TEXT NOT NULL DEFAULT '', entity_id INTEGER,
    title TEXT NOT NULL, rendered_subject TEXT NOT NULL DEFAULT '', rendered_body TEXT NOT NULL, variables_json TEXT NOT NULL DEFAULT '{}',
    checksum TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'issued', created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_import_jobs( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, filename TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'staged', mapping_json TEXT NOT NULL DEFAULT '{}',
    total_rows INTEGER NOT NULL DEFAULT 0, valid_rows INTEGER NOT NULL DEFAULT 0, warning_rows INTEGER NOT NULL DEFAULT 0,
    error_rows INTEGER NOT NULL DEFAULT 0, committed_rows INTEGER NOT NULL DEFAULT 0, created_by INTEGER REFERENCES users(id), committed_at TEXT,
    rolled_back_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_import_rows( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    job_id INTEGER NOT NULL REFERENCES plat_import_jobs(id) ON DELETE CASCADE, row_number INTEGER NOT NULL, raw_json TEXT NOT NULL,
    mapped_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'staged', errors_json TEXT NOT NULL DEFAULT '[]',
    warnings_json TEXT NOT NULL DEFAULT '[]', created_entity_id INTEGER, created_batch_id INTEGER, UNIQUE(job_id, row_number) );
CREATE TABLE IF NOT EXISTS plat_export_jobs( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, format TEXT NOT NULL DEFAULT 'csv', status TEXT NOT NULL DEFAULT 'ready', filters_json TEXT NOT NULL DEFAULT '{}',
    row_count INTEGER NOT NULL DEFAULT 0, content TEXT NOT NULL DEFAULT '', checksum TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id), expires_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_backups( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready', manifest_json TEXT NOT NULL, checksum TEXT NOT NULL, table_count INTEGER NOT NULL DEFAULT 0,
    row_count INTEGER NOT NULL DEFAULT 0, created_by INTEGER REFERENCES users(id), verified_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_quality_rules( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    key TEXT NOT NULL, name TEXT NOT NULL, entity_type TEXT NOT NULL, field TEXT NOT NULL, rule_type TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}', severity TEXT NOT NULL DEFAULT 'warning', active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, key) );
CREATE TABLE IF NOT EXISTS plat_quality_scans( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'complete', rule_count INTEGER NOT NULL DEFAULT 0, issue_count INTEGER NOT NULL DEFAULT 0,
    started_by INTEGER REFERENCES users(id), finished_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_quality_issues( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    scan_id INTEGER REFERENCES plat_quality_scans(id) ON DELETE SET NULL, rule_id INTEGER REFERENCES plat_quality_rules(id) ON DELETE SET NULL,
    entity_type TEXT NOT NULL, entity_id INTEGER NOT NULL, field TEXT NOT NULL DEFAULT '', message TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning', status TEXT NOT NULL DEFAULT 'open', resolved_by INTEGER REFERENCES users(id), resolved_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_saved_views( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL, entity_type TEXT NOT NULL,
    filters_json TEXT NOT NULL DEFAULT '{}', columns_json TEXT NOT NULL DEFAULT '[]', sort_json TEXT NOT NULL DEFAULT '{}',
    is_shared INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, user_id, entity_type, name) );
CREATE TABLE IF NOT EXISTS plat_api_usage( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id), method TEXT NOT NULL, route TEXT NOT NULL, status_code INTEGER NOT NULL DEFAULT 200,
    units INTEGER NOT NULL DEFAULT 1, rate_warned INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS plat_rate_policies( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    name TEXT NOT NULL, route_pattern TEXT NOT NULL, method TEXT NOT NULL DEFAULT '*', limit_count INTEGER NOT NULL CHECK(limit_count >= 1),
    window_seconds INTEGER NOT NULL CHECK(window_seconds >= 1), action TEXT NOT NULL DEFAULT 'block', active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,
    name) );
CREATE TABLE IF NOT EXISTS plat_retention_policies( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL, retain_days INTEGER NOT NULL CHECK(retain_days >= 1), action TEXT NOT NULL DEFAULT 'delete',
    active INTEGER NOT NULL DEFAULT 1, last_run_at TEXT, last_deleted INTEGER NOT NULL DEFAULT 0, created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, entity_type) );
CREATE INDEX IF NOT EXISTS idx_plat_tasks_org_status ON plat_tasks(org_id, status, due_at);
CREATE INDEX IF NOT EXISTS idx_plat_tasks_assignee ON plat_tasks(org_id, assignee_id, status);
CREATE INDEX IF NOT EXISTS idx_plat_notifications_inbox ON plat_notifications(org_id, user_id, read_at, id);
CREATE INDEX IF NOT EXISTS idx_plat_activity_org ON plat_activity(org_id, id);
CREATE INDEX IF NOT EXISTS idx_plat_approvals_org_status ON plat_approval_requests(org_id, status, id);
CREATE INDEX IF NOT EXISTS idx_plat_import_rows_job ON plat_import_rows(job_id, status);
CREATE INDEX IF NOT EXISTS idx_plat_quality_open ON plat_quality_issues(org_id, status, severity);
CREATE INDEX IF NOT EXISTS idx_plat_usage_org_time ON plat_api_usage(org_id, created_at, route);
CREATE INDEX IF NOT EXISTS idx_plat_comments_entity ON plat_comments(org_id, entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_plat_documents_entity ON plat_documents(org_id, entity_type, entity_id);
"""

SETTING_DEFS = { "timezone": ("text", "Africa/Lagos", 64), "locale": ("text", "en", 16),
    "date_format": ("enum", "day month year", ("day month year", "month day year", "year month day")),
    "fiscal_year_start_month": ("int", 1, (1, 12)),
    "invoice_prefix": ("text", "INV", 12),
    "delivery_prefix": ("text", "DEL", 12),
    "purchase_prefix": ("text", "PUR", 12),
    "currency_symbol": ("text", "", 8),
    "tax_label": ("text", "Tax", 40),
    "company_address": ("text", "", 500),
    "company_phone": ("text", "", 60),
    "company_email": ("email", "", 254),
    "website": ("text", "", 300),
    "terms_text": ("text", "", 2000),
    "low_stock_threshold": ("int", 5, (0, 1000000)),
    "approval_threshold_cents": ("int", 0, (0, 10000000000)),
    "require_approval_for_purchases": ("bool", False, None),
    "require_approval_for_adjustments": ("bool", False, None),
    "allow_negative_stock": ("bool", False, None),
    "default_warehouse_id": ("warehouse", None, None),
    "notification_digest_hour": ("int", 7, (0, 23)),
    "document_footer": ("text", "", 500),
}

TEMPLATE_KINDS = ("invoice", "delivery", "purchase", "generic", "email", "receipt")
ENTITY_TYPES = ("generic", "product", "customer", "supplier", "warehouse", "sales_order", "purchase_order", "stocktake", "task",
                "document", "approval", "import_job", "export_job")
ENTITY_TABLES = { "product": "products", "customer": "customers", "supplier": "suppliers", "warehouse": "warehouses", "sales_order": "sales_orders",
    "purchase_order": "purchase_orders", "stocktake": "stocktakes",
}
IMPORT_SPECS = { "customers": {"name": ("text", True), "email": ("email", False), "phone": ("text", False), "address": ("text", False),
                  "tax_id": ("text", False)},
    "suppliers": {"name": ("text", True), "email": ("email", False), "phone": ("text", False), "address": ("text", False), "tax_id": ("text", False)},
    "products": {"sku": ("text", True), "name": ("text", True), "barcode": ("text", False), "category": ("text", False),
                 "unit": ("text", False), "cost_cents": ("int", False),
                 "price_cents": ("int", False), "reorder_level": ("int", False)},
    "opening_balances": {"sku": ("text", True), "warehouse_code": ("text", True), "qty": ("positive_int", True), "lot": ("text", False),
                         "expiry_date": ("date", False), "cost_cents": ("int", False)},
}
IMPORT_SPECS["stock"] = IMPORT_SPECS["opening_balances"]
EXPORT_SPECS = { "customers": ("customers", ("id", "name", "email", "phone", "address", "tax_id", "active", "created_at")),
    "suppliers": ("suppliers", ("id", "name", "email", "phone", "address", "tax_id", "active", "created_at")),
    "products": ("products", ("id", "sku", "barcode", "name", "category", "unit", "cost_cents", "price_cents", "reorder_level", "active", "created_at")),
    "warehouses": ("warehouses", ("id", "name", "code", "address", "active", "created_at")),
    "sales_orders": ("sales_orders", ("id", "customer_id", "warehouse_id", "status", "subtotal_cents", "discount_cents", "tax_cents", "total_cents", "paid_cents", "cogs_cents", "created_at")),
    "purchase_orders": ("purchase_orders", ("id", "supplier_id", "warehouse_id", "status", "subtotal_cents", "tax_cents", "total_cents", "expected_date", "created_at")),
    "tasks": ("plat_tasks", ("id", "title", "status", "priority", "assignee_id", "entity_type", "entity_id", "due_at", "created_at")),
    "notifications": ("plat_notifications", ("id", "user_id", "kind", "title", "entity_type", "entity_id", "read_at", "created_at")),
    "audit": ("audit_log", ("id", "user_id", "action", "entity", "entity_id", "details", "entry_hash", "created_at")),
}
BACKUP_TABLES = ( "orgs", "users", "memberships", "warehouses", "products", "suppliers",
    "customers", "batches", "movements", "purchase_orders", "purchase_lines",
    "sales_orders", "sales_lines", "reservations", "payments", "transfers",
    "transfer_lines", "stocktakes", "stocktake_lines", "webhooks",
    "plat_settings", "plat_feature_flags", "plat_approval_workflows",
    "plat_approval_steps", "plat_approval_requests",
    "plat_approval_request_steps", "plat_approval_actions", "plat_delegations",
    "plat_tasks", "plat_comments", "plat_mentions", "plat_notification_prefs",
    "plat_digest_rules", "plat_templates", "plat_documents", "plat_import_jobs",
    "plat_import_rows", "plat_export_jobs", "plat_quality_rules",
    "plat_quality_scans", "plat_quality_issues", "plat_saved_views",
    "plat_rate_policies", "plat_retention_policies",
)
SENSITIVE_COLUMNS = {"password_hash", "token_hash", "secret_cipher", "payload"}
RETENTION_TARGETS = { "notifications": ("plat_notifications", "created_at", "read_at IS NOT NULL"),
    "activity": ("plat_activity", "created_at", "1 = 1"),
    "api_usage": ("plat_api_usage", "created_at", "1 = 1"),
    "export_jobs": ("plat_export_jobs", "created_at", "status = 'ready'"),
    "import_jobs": ("plat_import_jobs", "created_at", "status IN ('committed', 'rolled_back', 'failed')"),
    "quality_issues": ("plat_quality_issues", "created_at", "status IN ('resolved', 'ignored')"),
    "mentions": ("plat_mentions", "created_at", "seen_at IS NOT NULL"),
    "audit_log": ("audit_log", "created_at", "1 = 1"),
}

class PlatformOpsService:
    """Tenant scoped platform operations bound to the core App."""

    def __init__(self, app):
        self.app = app; self.db = app.db; self._bind_core_helpers(); self.migrate()

    def _bind_core_helpers(self):
        """Adopt core helper identity so the router catches our errors."""
        try:
            from . import app as core
        except Exception:
            return
        globals()["ApiError"] = core.ApiError
        globals()["clean_text"] = core.clean_text
        globals()["clean_int"] = core.clean_int
        if hasattr(core, "now"):
            globals()["now"] = core.now
        if hasattr(core, "iso"):
            globals()["iso"] = core.iso

    def migrate(self):
        conn = self.db.connect()
        if conn.in_transaction:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
        else:
            conn.executescript(SCHEMA)

    # ---------- small validation helpers ----------

    def error(self, status, message, code="error"):
        return ApiError(status, message, code)

    def require(self, ctx, role="viewer", scope="read"):
        if not isinstance(ctx, dict) or not ctx.get("org_id") or not ctx.get("user_id"): raise ApiError(401, "sign in required")
        self.app.require(ctx, role, scope)

    def body_dict(self, body):
        if body is None: return {}
        if not isinstance(body, dict): raise ApiError(422, "body must be a json object")
        return body

    def qval(self, query, name, default=""):
        if not isinstance(query, dict): return default
        value = query.get(name, default)
        if isinstance(value, (list, tuple)): return value[0] if value else default
        return value if value is not None else default

    def pagination(self, query):
        if hasattr(self.app, "pagination"):
            normalised = {}
            for key, value in (query or {}).items(): normalised[key] = value if isinstance(value, list) else [str(value)]
            return self.app.pagination(normalised)
        try:
            limit = min(max(int(self.qval(query, "limit", "50")), 1), 200); offset = max(int(self.qval(query, "offset", "0")), 0)
        except (TypeError, ValueError):
            raise ApiError(422, "limit and offset must be numbers")
        return limit, offset

    def enum(self, value, field, allowed, default=None):
        if value is None or value == "":
            if default is not None: return default
            raise ApiError(422, field + " is required")
        value = clean_text(value, field, max_len=80)
        if value not in allowed: raise ApiError(422, field + " is not allowed")
        return value

    def flag_value(self, value, field):
        if isinstance(value, bool): return 1 if value else 0
        if value in (0, 1): return int(value)
        raise ApiError(422, field + " must be true or false")

    def optional_int(self, body, field, minimum=None, maximum=10_000_000_000):
        if field not in body or body.get(field) is None: return None
        return clean_int(body.get(field), field, minimum, maximum)

    def parse_moment(self, value, field, required=False):
        if value is None or value == "":
            if required: raise ApiError(422, field + " is required")
            return None
        text = clean_text(value, field, max_len=64)
        try:
            if len(text) == 10: return date.fromisoformat(text).isoformat() + " 00:00:00"
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ApiError(422, field + " must be a valid date and time")
        if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=timezone.utc)
        return iso(parsed)

    def parse_day(self, value, field, required=False):
        if value is None or value == "":
            if required: raise ApiError(422, field + " is required")
            return None
        try:
            return date.fromisoformat(clean_text(value, field, max_len=32)).isoformat()
        except ValueError:
            raise ApiError(422, field + " must be a valid date")

    def json_value(self, value, field, kinds=(dict, list)):
        if not isinstance(value, kinds): raise ApiError(422, field + " has the wrong shape")
        encoded = json.dumps(value, sort_keys=True)
        if len(encoded.encode()) > MAX_JSON_BYTES: raise ApiError(422, field + " is too large")
        return value

    def dumps(self, value):
        return json.dumps(value if value is not None else {}, sort_keys=True)

    def loads(self, text, fallback=None):
        try:
            return json.loads(text) if text else (fallback if fallback is not None else {})
        except (TypeError, ValueError):
            return fallback if fallback is not None else {}

    def present(self, row, json_fields=()):
        if row is None: return None
        out = dict(row)
        for field in json_fields:
            if field in out:
                out[field[:-5] if field.endswith("_json") else field] = self.loads( out.pop(field), [] if field.endswith("s_json") else {})
        return out

    def present_many(self, rows, json_fields=()):
        return [self.present(row, json_fields) for row in rows]

    def get_row(self, table, org_id, row_id, label="record"):
        row = self.db.one( "SELECT * FROM %s WHERE org_id = ? AND id = ?" % table, (org_id, row_id))
        if not row: raise ApiError(404, label + " not found")
        return row

    def get_row_conn(self, conn, table, org_id, row_id, label="record"):
        row = conn.execute( "SELECT * FROM %s WHERE org_id = ? AND id = ?" % table, (org_id, row_id)).fetchone()
        if not row: raise ApiError(404, label + " not found")
        return dict(row)

    def member(self, conn, org_id, user_id, label="user"):
        row = conn.execute( """SELECT u.id, u.email, u.name, u.disabled, m.role FROM memberships m JOIN users u ON u.id = m.user_id
               WHERE m.org_id = ? AND m.user_id = ?""",
            (org_id, user_id)).fetchone()
        if not row or row["disabled"]: raise ApiError(422, label + " is not an active member of this organisation")
        return dict(row)

    def members(self, conn, org_id):
        return [dict(r) for r in conn.execute( """SELECT u.id, u.email, u.name, m.role FROM memberships m JOIN users u ON u.id = m.user_id
               WHERE m.org_id = ? AND u.disabled = 0 ORDER BY u.id""",
            (org_id,)).fetchall()]

    def check_version(self, row, body):
        if "version" in body and body.get("version") is not None:
            if clean_int(body.get("version"), "version", 1) != row["version"]: raise ApiError(409, "record changed since you loaded it")

    def list_rows(self, ctx, query, table, where, params, json_fields=(), order="id DESC"):
        limit, offset = self.pagination(query); clause = " AND ".join(where)
        total = self.db.one( "SELECT COUNT(*) AS c FROM %s WHERE %s" % (table, clause), params)["c"]
        rows = self.db.query( "SELECT * FROM %s WHERE %s ORDER BY %s LIMIT ? OFFSET ?" % (table, clause, order), list(params) + [limit, offset])
        return {"items": self.present_many(rows, json_fields), "total": total, "limit": limit, "offset": offset}

    def like_term(self, text):
        escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"); return "%" + escaped + "%"

    # ---------- audit, activity and notifications ----------

    def record(self, conn, ctx, verb, entity_type, entity_id, summary, details=None):
        """Write the hash chained audit entry and the activity entry together."""
        details = details or {}
        self.app.audit(conn, ctx["org_id"], ctx["user_id"], "platformops." + verb, entity_type or "platform", entity_id, details)
        conn.execute( """INSERT INTO plat_activity(org_id, actor_id, verb, entity_type, entity_id, summary, details_json) VALUES(?,?,?,?,?,?,?)""",
            (ctx["org_id"], ctx["user_id"], verb, entity_type or "", entity_id, summary[:500], self.dumps(details)))

    def notify(self, conn, org_id, user_id, kind, title, body="", entity_type="", entity_id=None, dedupe_key=None):
        if not user_id: return None
        pref = conn.execute( """SELECT * FROM plat_notification_prefs WHERE org_id = ? AND user_id = ?
               AND kind IN (?, '*') ORDER BY CASE kind WHEN '*' THEN 1 ELSE 0 END LIMIT 1""",
            (org_id, user_id, kind)).fetchone()
        if pref and not pref["in_app"]: return None
        mode = pref["digest_mode"] if pref else "immediate"
        if mode not in ("immediate", "daily", "weekly"): mode = "immediate"
        if pref and pref["quiet_start"] is not None and pref["quiet_end"] is not None and mode == "immediate":
            hour = now().hour; start = pref["quiet_start"]; end = pref["quiet_end"]
            quiet = start <= hour < end if start <= end else hour >= start or hour < end
            if quiet: mode = "daily"
        try:
            cursor = conn.execute( """INSERT INTO plat_notifications(org_id, user_id, kind, title, body,
                   entity_type, entity_id, delivery_mode, dedupe_key)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (org_id, user_id, kind, title[:300], body[:2000], entity_type, entity_id, mode, dedupe_key))
        except sqlite3.IntegrityError:
            return None
        return cursor.lastrowid

    def notify_role(self, conn, org_id, role, kind, title, body="", entity_type="", entity_id=None, exclude_user_id=None):
        sent = []
        for member in self.members(conn, org_id):
            if ROLE_RANK[member["role"]] < ROLE_RANK[role]: continue
            if exclude_user_id and member["id"] == exclude_user_id: continue
            note_id = self.notify(conn, org_id, member["id"], kind, title, body, entity_type, entity_id)
            if note_id: sent.append(note_id)
        return sent

    def resolve_mentions(self, conn, org_id, text, explicit_ids=None):
        members = self.members(conn, org_id); found = []
        for user_id in explicit_ids or []:
            clean_int(user_id, "mention user id", 1)
            self.member(conn, org_id, user_id, "mentioned user")
            if user_id not in found: found.append(user_id)
        tokens = re.findall(r"@([A-Za-z0-9._%+]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|[A-Za-z0-9_]+)", text or "")
        for token in tokens:
            lowered = token.lower()
            for member in members:
                local = member["email"].split("@")[0].lower(); slug = re.sub(r"[^a-z0-9]+", "", member["name"].lower())
                if lowered in (member["email"].lower(), local, slug):
                    if member["id"] not in found: found.append(member["id"])
                    break
        return found

    def store_mentions(self, conn, ctx, source_type, source_id, user_ids, title):
        for user_id in user_ids:
            if user_id == ctx["user_id"]: continue
            conn.execute( """INSERT INTO plat_mentions(org_id, source_type, source_id, mentioned_user_id, mentioned_by) VALUES(?,?,?,?,?)""",
                (ctx["org_id"], source_type, source_id, user_id, ctx["user_id"]))
            self.notify(conn, ctx["org_id"], user_id, "mention", title, "You were mentioned by " + ctx.get("name", "a teammate"),
                        source_type, source_id)

    # ---------- organisation settings ----------

    def validate_setting(self, conn, org_id, key, value):
        if key not in SETTING_DEFS: raise ApiError(422, "setting " + key + " is not recognised")
        kind, default, rule = SETTING_DEFS[key]
        if kind == "bool":
            if not isinstance(value, bool): raise ApiError(422, key + " must be true or false")
            return value
        if kind == "int": return clean_int(value, key, rule[0], rule[1])
        if kind == "enum": return self.enum(value, key, rule)
        if kind == "warehouse":
            if value is None: return None
            warehouse_id = clean_int(value, key, 1)
            row = conn.execute( "SELECT id FROM warehouses WHERE org_id = ? AND id = ? AND active = 1", (org_id, warehouse_id)).fetchone()
            if not row: raise ApiError(422, "default warehouse was not found")
            return warehouse_id
        text = clean_text(value if value is not None else "", key, required=False, max_len=rule)
        if kind == "email" and text and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", text): raise ApiError(422, key + " is not a valid email")
        if key == "timezone" and text and not re.match(r"^[A-Za-z_]+(/[A-Za-z_]+)*$", text):
            raise ApiError(422, "timezone must be a zone name such as Africa/Lagos")
        if key in ("invoice_prefix", "delivery_prefix", "purchase_prefix"):
            if not re.match(r"^[A-Za-z0-9]{1,12}$", text): raise ApiError(422, key + " must use letters and numbers only")
            return text.upper()
        return text

    def settings_map(self, org_id):
        values = {key: spec[1] for key, spec in SETTING_DEFS.items()}
        for row in self.db.query( "SELECT key, value_json, version, updated_at FROM plat_settings WHERE org_id = ?", (org_id,)):
            if row["key"] in values: values[row["key"]] = self.loads(row["value_json"], values[row["key"]])
        return values

    def get_settings(self, ctx):
        self.require(ctx, "viewer", "read"); org = self.db.one("SELECT id, name, slug, currency, tax_bps FROM orgs WHERE id = ?", (ctx["org_id"],))
        meta = {row["key"]: {"version": row["version"], "updated_at": row["updated_at"]} for row in self.db.query(
                    "SELECT key, version, updated_at FROM plat_settings WHERE org_id = ?",
                    (ctx["org_id"],))}
        return {"organisation": org, "settings": self.settings_map(ctx["org_id"]), "setting_meta": meta, "known_settings": sorted(SETTING_DEFS)}

    def update_settings(self, ctx, body):
        self.require(ctx, "admin", "write"); updates = body.get("settings") if isinstance(body.get("settings"), dict) else body
        if not isinstance(updates, dict) or not updates: raise ApiError(422, "settings are required")
        if len(updates) > len(SETTING_DEFS): raise ApiError(422, "too many settings in one request")
        with self.db.tx() as conn:
            cleaned = {}
            for key, value in updates.items():
                key = clean_text(key, "setting name", max_len=80); cleaned[key] = self.validate_setting(conn, ctx["org_id"], key, value)
            for key, value in cleaned.items():
                conn.execute( """INSERT INTO plat_settings(org_id, key, value_json, updated_by, updated_at) VALUES(?,?,?,?,?)
                       ON CONFLICT(org_id, key) DO UPDATE SET
                       value_json = excluded.value_json,
                       updated_by = excluded.updated_by,
                       version = plat_settings.version + 1,
                       updated_at = excluded.updated_at""",
                    (ctx["org_id"], key, self.dumps(value), ctx["user_id"], iso(now())))
            self.record(conn, ctx, "settings.updated", "organisation", ctx["org_id"], "Organisation settings updated", {"keys": sorted(cleaned)})
        return self.get_settings(ctx)

    def update_organisation(self, ctx, body):
        self.require(ctx, "admin", "write"); allowed = {"name", "currency", "tax_bps"}; unknown = set(body) - allowed
        if unknown: raise ApiError(422, "unknown organisation field " + sorted(unknown)[0])
        if not body: raise ApiError(422, "nothing to update")
        updates = {}
        if "name" in body: updates["name"] = clean_text(body.get("name"), "organisation name", max_len=200)
        if "currency" in body:
            currency = clean_text(body.get("currency"), "currency", max_len=3).upper()
            if not re.match(r"^[A-Z]{3}$", currency): raise ApiError(422, "currency must be a three letter code")
            updates["currency"] = currency
        if "tax_bps" in body: updates["tax_bps"] = clean_int(body.get("tax_bps"), "tax_bps", 0, 10000)
        with self.db.tx() as conn:
            before = dict(conn.execute("SELECT * FROM orgs WHERE id = ?", (ctx["org_id"],)).fetchone())
            assignments = ", ".join(key + " = ?" for key in updates)
            conn.execute("UPDATE orgs SET " + assignments + " WHERE id = ?", list(updates.values()) + [ctx["org_id"]])
            self.record(conn, ctx, "organisation.updated", "organisation", ctx["org_id"], "Organisation profile updated",
                        {"before": {k: before[k] for k in updates}, "after": updates})
        return self.get_settings(ctx)

    # ---------- feature flags ----------

    def flag_key(self, value):
        key = clean_text(value, "flag key", max_len=80).lower()
        if not re.match(r"^[a-z][a-z0-9_]*$", key): raise ApiError(422, "flag key must start with a letter and use underscores")
        return key

    def flag_roles(self, value):
        if value is None: return []
        if not isinstance(value, list) or len(value) > len(ROLES): raise ApiError(422, "roles must be a list of role names")
        roles = []
        for role in value:
            roles.append(self.enum(role, "role", ROLES))
        return sorted(set(roles), key=lambda item: ROLE_RANK[item])

    def flag_enabled_for(self, flag, ctx):
        if not flag["enabled"]: return False, "flag is off"
        roles = self.loads(flag["roles_json"], [])
        if roles and ctx.get("role") not in roles: return False, "role is not included"
        bucket = int(hashlib.sha256( ("%s:%s:%s" % (flag["org_id"], flag["key"], ctx["user_id"])).encode() ).hexdigest()[:8], 16) % 10000
        if bucket >= flag["rollout_bps"]: return False, "user is outside the rollout"
        return True, "flag is on for this user"

    def list_flags(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        search = self.qval(query, "q", "").strip()
        if search: where.append("(key LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')"); params += [self.like_term(search)] * 2
        result = self.list_rows(ctx, query, "plat_feature_flags", where, params, ("roles_json",), "key ASC")
        for item in result["items"]:
            raw = self.get_row("plat_feature_flags", ctx["org_id"], item["id"], "feature flag")
            item["enabled_for_you"], item["reason"] = self.flag_enabled_for(raw, ctx)
        return result

    def create_flag(self, ctx, body):
        self.require(ctx, "admin", "write")
        values = { "key": self.flag_key(body.get("key")), "name": clean_text(body.get("name"), "name", max_len=200),
            "description": clean_text(body.get("description") or "", "description", required=False, max_len=1000),
            "enabled": self.flag_value(body.get("enabled", False), "enabled"),
            "rollout_bps": clean_int(body.get("rollout_bps", 10000), "rollout_bps", 0, 10000),
            "roles": self.flag_roles(body.get("roles")),
        }
        try:
            with self.db.tx() as conn:
                flag_id = conn.execute( """INSERT INTO plat_feature_flags(org_id, key, name, description,
                       enabled, rollout_bps, roles_json, created_by)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], values["key"], values["name"], values["description"],
                     values["enabled"], values["rollout_bps"], self.dumps(values["roles"]),
                     ctx["user_id"])).lastrowid
                self.record(conn, ctx, "feature_flag.created", "feature_flag", flag_id, "Feature flag created", {"key": values["key"]})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a feature flag with that key already exists")
        return self.present(self.get_row("plat_feature_flags", ctx["org_id"], flag_id, "feature flag"), ("roles_json",))

    def update_flag(self, ctx, flag_id, body):
        self.require(ctx, "admin", "write"); row = self.get_row("plat_feature_flags", ctx["org_id"], flag_id, "feature flag")
        self.check_version(row, body); updates = {}
        if "name" in body: updates["name"] = clean_text(body.get("name"), "name", max_len=200)
        if "description" in body: updates["description"] = clean_text(body.get("description") or "", "description", required=False, max_len=1000)
        if "enabled" in body: updates["enabled"] = self.flag_value(body.get("enabled"), "enabled")
        if "rollout_bps" in body: updates["rollout_bps"] = clean_int(body.get("rollout_bps"), "rollout_bps", 0, 10000)
        if "roles" in body: updates["roles_json"] = self.dumps(self.flag_roles(body.get("roles")))
        if not updates: raise ApiError(422, "nothing to update")
        with self.db.tx() as conn:
            assignments = ", ".join(key + " = ?" for key in updates)
            cursor = conn.execute( "UPDATE plat_feature_flags SET %s, version = version + 1, updated_at = ? "
                "WHERE org_id = ? AND id = ? AND version = ?" % assignments,
                list(updates.values()) + [iso(now()), ctx["org_id"], flag_id, row["version"]])
            if not cursor.rowcount: raise ApiError(409, "record changed since you loaded it")
            self.record(conn, ctx, "feature_flag.updated", "feature_flag", flag_id, "Feature flag updated", {"fields": sorted(updates)})
        return self.present(self.get_row("plat_feature_flags", ctx["org_id"], flag_id, "feature flag"), ("roles_json",))

    def toggle_flag(self, ctx, flag_id, body):
        row = self.get_row("plat_feature_flags", ctx["org_id"], flag_id, "feature flag"); enabled = body.get("enabled", not bool(row["enabled"]))
        return self.update_flag(ctx, flag_id, {"enabled": enabled})

    def delete_flag(self, ctx, flag_id):
        self.require(ctx, "admin", "write"); row = self.get_row("plat_feature_flags", ctx["org_id"], flag_id, "feature flag")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM plat_feature_flags WHERE org_id = ? AND id = ?", (ctx["org_id"], flag_id))
            self.record(conn, ctx, "feature_flag.deleted", "feature_flag", flag_id, "Feature flag deleted", {"key": row["key"]})
        return {"deleted": True, "id": flag_id}

    def evaluate_flag(self, ctx, query):
        self.require(ctx, "viewer", "read"); key = self.flag_key(self.qval(query, "key", ""))
        row = self.db.one( "SELECT * FROM plat_feature_flags WHERE org_id = ? AND key = ?", (ctx["org_id"], key))
        if not row: return {"key": key, "enabled": False, "reason": "flag does not exist"}
        enabled, reason = self.flag_enabled_for(row, ctx)
        return {"key": key, "enabled": enabled, "reason": reason, "rollout_bps": row["rollout_bps"]}

    # ---------- approval workflows ----------

    def validate_steps(self, conn, org_id, steps):
        if not isinstance(steps, list) or not steps or len(steps) > 20: raise ApiError(422, "steps must be a list with at least one step")
        cleaned = []
        for index, step in enumerate(steps, start=1):
            if not isinstance(step, dict): raise ApiError(422, "each approval step must be an object")
            approver_user_id = step.get("approver_user_id"); escalation_user_id = step.get("escalation_user_id")
            if approver_user_id is not None:
                approver_user_id = clean_int(approver_user_id, "approver_user_id", 1); self.member(conn, org_id, approver_user_id, "approver")
            if escalation_user_id is not None:
                escalation_user_id = clean_int(escalation_user_id, "escalation_user_id", 1)
                self.member(conn, org_id, escalation_user_id, "escalation user")
            escalation_role = step.get("escalation_role")
            if escalation_role: escalation_role = self.enum(escalation_role, "escalation_role", ROLES)
            cleaned.append({ "position": index, "name": clean_text(step.get("name"), "step name", max_len=200),
                "approver_role": self.enum(step.get("approver_role") or "manager", "approver_role", ROLES),
                "approver_user_id": approver_user_id,
                "required_approvals": clean_int(step.get("required_approvals", 1), "required_approvals", 1, 20),
                "sla_hours": clean_int(step.get("sla_hours", 48), "sla_hours", 1, 8760),
                "escalation_role": escalation_role,
                "escalation_user_id": escalation_user_id,
            })
        return cleaned

    def workflow_detail(self, org_id, workflow_id):
        workflow = self.get_row("plat_approval_workflows", org_id, workflow_id, "approval workflow")
        workflow["steps"] = self.db.query( """SELECT * FROM plat_approval_steps WHERE org_id = ? AND workflow_id = ?
               ORDER BY position""", (org_id, workflow_id))
        workflow["pending_requests"] = self.db.one( """SELECT COUNT(*) AS c FROM plat_approval_requests
               WHERE org_id = ? AND workflow_id = ? AND status = 'pending'""",
            (org_id, workflow_id))["c"]
        return workflow

    def list_workflows(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        entity_type = self.qval(query, "entity_type", "")
        if entity_type: where.append("entity_type = ?"); params.append(self.enum(entity_type, "entity_type", ENTITY_TYPES))
        result = self.list_rows(ctx, query, "plat_approval_workflows", where, params)
        for item in result["items"]:
            item["steps"] = self.db.query( "SELECT * FROM plat_approval_steps WHERE workflow_id = ? ORDER BY position", (item["id"],))
        return result

    def create_workflow(self, ctx, body):
        self.require(ctx, "manager", "write"); name = clean_text(body.get("name"), "name", max_len=200)
        entity_type = self.enum(body.get("entity_type") or "generic", "entity_type", ENTITY_TYPES)
        description = clean_text(body.get("description") or "", "description", required=False, max_len=1000)
        try:
            with self.db.tx() as conn:
                steps = self.validate_steps(conn, ctx["org_id"], body.get("steps"))
                workflow_id = conn.execute( """INSERT INTO plat_approval_workflows(org_id, name, entity_type,
                       description, active, created_by) VALUES(?,?,?,?,?,?)""",
                    (ctx["org_id"], name, entity_type, description, self.flag_value(body.get("active", True), "active"), ctx["user_id"])).lastrowid
                for step in steps:
                    conn.execute( """INSERT INTO plat_approval_steps(org_id, workflow_id, position,
                           name, approver_role, approver_user_id, required_approvals,
                           sla_hours, escalation_role, escalation_user_id)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], workflow_id, step["position"], step["name"], step["approver_role"], step["approver_user_id"],
                         step["required_approvals"], step["sla_hours"],
                         step["escalation_role"], step["escalation_user_id"]))
                self.record(conn, ctx, "approval_workflow.created", "approval_workflow", workflow_id, "Approval workflow created",
                            {"name": name, "steps": len(steps)})
        except sqlite3.IntegrityError:
            raise ApiError(409, "an approval workflow with that name already exists")
        return self.workflow_detail(ctx["org_id"], workflow_id)

    def update_workflow(self, ctx, workflow_id, body):
        self.require(ctx, "manager", "write"); row = self.get_row("plat_approval_workflows", ctx["org_id"], workflow_id, "approval workflow")
        self.check_version(row, body)
        with self.db.tx() as conn:
            updates = {}
            if "name" in body: updates["name"] = clean_text(body.get("name"), "name", max_len=200)
            if "description" in body: updates["description"] = clean_text(body.get("description") or "", "description", required=False, max_len=1000)
            if "active" in body: updates["active"] = self.flag_value(body.get("active"), "active")
            if "entity_type" in body: updates["entity_type"] = self.enum(body.get("entity_type"), "entity_type", ENTITY_TYPES)
            if "steps" in body:
                pending = conn.execute( """SELECT COUNT(*) AS c FROM plat_approval_requests WHERE workflow_id = ? AND status = 'pending'""",
                    (workflow_id,)).fetchone()["c"]
                if pending: raise ApiError(409, "steps cannot change while requests are pending")
                steps = self.validate_steps(conn, ctx["org_id"], body.get("steps"))
                conn.execute("DELETE FROM plat_approval_steps WHERE workflow_id = ?", (workflow_id,))
                for step in steps:
                    conn.execute( """INSERT INTO plat_approval_steps(org_id, workflow_id, position,
                           name, approver_role, approver_user_id, required_approvals,
                           sla_hours, escalation_role, escalation_user_id)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], workflow_id, step["position"], step["name"], step["approver_role"], step["approver_user_id"],
                         step["required_approvals"], step["sla_hours"],
                         step["escalation_role"], step["escalation_user_id"]))
            if not updates and "steps" not in body: raise ApiError(422, "nothing to update")
            if updates:
                assignments = ", ".join(key + " = ?" for key in updates)
                conn.execute( "UPDATE plat_approval_workflows SET %s, version = version + 1, "
                    "updated_at = ? WHERE org_id = ? AND id = ?" % assignments,
                    list(updates.values()) + [iso(now()), ctx["org_id"], workflow_id])
            else:
                conn.execute( "UPDATE plat_approval_workflows SET version = version + 1, " "updated_at = ? WHERE org_id = ? AND id = ?",
                    (iso(now()), ctx["org_id"], workflow_id))
            self.record(conn, ctx, "approval_workflow.updated", "approval_workflow", workflow_id, "Approval workflow updated",
                        {"fields": sorted(list(updates) + (["steps"] if "steps" in body else []))})
        return self.workflow_detail(ctx["org_id"], workflow_id)

    def approval_detail(self, org_id, request_id):
        request = self.get_row("plat_approval_requests", org_id, request_id, "approval request")
        request["steps"] = self.db.query( """SELECT * FROM plat_approval_request_steps WHERE org_id = ?
               AND request_id = ? ORDER BY position""", (org_id, request_id))
        request["actions"] = self.db.query( """SELECT a.*, u.name AS actor_name FROM plat_approval_actions a JOIN users u ON u.id = a.actor_id
               WHERE a.org_id = ? AND a.request_id = ? ORDER BY a.id""",
            (org_id, request_id))
        current = [s for s in request["steps"] if s["position"] == request["current_position"]]
        request["current_step"] = current[0] if current else None
        request["overdue"] = bool( request["status"] == "pending" and request["current_step"] and request["current_step"]["due_at"]
            and request["current_step"]["due_at"] < iso(now()))
        return request

    def notify_approvers(self, conn, ctx, request, step):
        title = "Approval needed: " + request["title"]; body = "Step " + step["name"] + " is waiting for a decision."; targets = []
        if step.get("delegated_to_id"):
            targets = [step["delegated_to_id"]]
        elif step.get("approver_user_id"):
            targets = [step["approver_user_id"]]; stamp = iso(now())
            rows = conn.execute( """SELECT to_user_id FROM plat_delegations WHERE org_id = ?
                   AND from_user_id = ? AND active = 1 AND starts_at <= ? AND ends_at >= ?
                   AND (workflow_id IS NULL OR workflow_id = ?)""",
                (ctx["org_id"], step["approver_user_id"], stamp, stamp, request["workflow_id"])).fetchall()
            targets += [row["to_user_id"] for row in rows]
        if targets:
            for user_id in sorted(set(targets)):
                if user_id != request["requested_by"]:
                    self.notify(conn, ctx["org_id"], user_id, "approval", title, body, "approval", request["id"])
        else:
            self.notify_role(conn, ctx["org_id"], step["approver_role"], "approval", title, body, "approval", request["id"],
                             exclude_user_id=request["requested_by"])

    def create_approval(self, ctx, body):
        self.require(ctx, "staff", "write"); workflow_id = clean_int(body.get("workflow_id"), "workflow_id", 1)
        title = clean_text(body.get("title"), "title", max_len=300)
        entity_type = self.enum(body.get("entity_type") or "generic", "entity_type", ENTITY_TYPES)
        entity_id = self.optional_int(body, "entity_id", 1); amount = clean_int(body.get("amount_cents", 0), "amount_cents", 0)
        details = clean_text(body.get("details") or "", "details", required=False, max_len=4000)
        with self.db.tx() as conn:
            workflow = self.get_row_conn(conn, "plat_approval_workflows", ctx["org_id"], workflow_id, "approval workflow")
            if not workflow["active"]: raise ApiError(409, "approval workflow is not active")
            if workflow["entity_type"] != "generic" and entity_type != workflow["entity_type"]:
                raise ApiError(422, "entity type does not match the workflow")
            self.check_entity_exists(conn, ctx["org_id"], entity_type, entity_id)
            steps = [dict(r) for r in conn.execute( """SELECT * FROM plat_approval_steps WHERE workflow_id = ?
                   ORDER BY position""", (workflow_id,)).fetchall()]
            if not steps: raise ApiError(409, "approval workflow has no steps")
            request_id = conn.execute( """INSERT INTO plat_approval_requests(org_id, workflow_id, entity_type,
                   entity_id, title, details, amount_cents, requested_by)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], workflow_id, entity_type, entity_id, title, details, amount, ctx["user_id"])).lastrowid
            for step in steps:
                due = iso(now() + timedelta(hours=step["sla_hours"])) if step["position"] == 1 else None
                conn.execute( """INSERT INTO plat_approval_request_steps(org_id, request_id, position,
                       name, approver_role, approver_user_id, required_approvals, sla_hours,
                       escalation_role, escalation_user_id, status, due_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], request_id, step["position"], step["name"], step["approver_role"], step["approver_user_id"],
                     step["required_approvals"], step["sla_hours"],
                     step["escalation_role"], step["escalation_user_id"],
                     "active" if step["position"] == 1 else "waiting", due))
            request = {"id": request_id, "title": title, "workflow_id": workflow_id, "requested_by": ctx["user_id"]}
            self.notify_approvers(conn, ctx, request, steps[0])
            self.record(conn, ctx, "approval.requested", "approval", request_id, "Approval requested: " + title,
                        {"workflow_id": workflow_id, "amount_cents": amount})
        return self.approval_detail(ctx["org_id"], request_id)

    def check_entity_exists(self, conn, org_id, entity_type, entity_id):
        if entity_id is None or entity_type in ("generic", "task", "document", "approval", "import_job", "export_job"):
            table = {"task": "plat_tasks", "document": "plat_documents", "approval": "plat_approval_requests", "import_job": "plat_import_jobs",
                     "export_job": "plat_export_jobs"}.get(entity_type)
            if table and entity_id is not None:
                if not conn.execute( "SELECT id FROM %s WHERE org_id = ? AND id = ?" % table, (org_id, entity_id)).fetchone():
                    raise ApiError(404, "linked record not found")
            return
        table = ENTITY_TABLES.get(entity_type)
        if table and entity_id is not None:
            if not conn.execute( "SELECT id FROM %s WHERE org_id = ? AND id = ?" % table, (org_id, entity_id)).fetchone():
                raise ApiError(404, "linked record not found")

    def list_approvals(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        status = self.qval(query, "status", "")
        if status:
            where.append("status = ?")
            params.append(self.enum(status, "status", ("pending", "approved", "rejected", "changes_requested", "cancelled")))
        if self.qval(query, "mine", "") in ("1", "true"): where.append("requested_by = ?"); params.append(ctx["user_id"])
        if self.qval(query, "awaiting_me", "") in ("1", "true"):
            where.append( """status = 'pending' AND requested_by <> ? AND id IN (
                   SELECT s.request_id FROM plat_approval_request_steps s
                   JOIN plat_approval_requests r ON r.id = s.request_id
                   WHERE s.org_id = ? AND s.status = 'active' AND (
                       s.delegated_to_id = ? OR s.approver_user_id = ? OR
                       (s.approver_user_id IS NULL AND s.delegated_to_id IS NULL AND
                        CASE s.approver_role WHEN 'viewer' THEN 1 WHEN 'staff' THEN 2
                             WHEN 'manager' THEN 3 WHEN 'admin' THEN 4 ELSE 5 END <= ?) OR
                       EXISTS (SELECT 1 FROM plat_delegations d WHERE d.org_id = s.org_id
                               AND d.from_user_id = s.approver_user_id AND d.to_user_id = ?
                               AND d.active = 1 AND d.starts_at <= ? AND d.ends_at >= ?
                               AND (d.workflow_id IS NULL OR d.workflow_id = r.workflow_id))))""")
            stamp = iso(now())
            params += [ctx["user_id"], ctx["org_id"], ctx["user_id"], ctx["user_id"],
                       ROLE_RANK[ctx["role"]], ctx["user_id"], stamp, stamp]
        return self.list_rows(ctx, query, "plat_approval_requests", where, params)

    def approval_eligibility(self, conn, ctx, request, step):
        actor = ctx["user_id"]
        if step.get("delegated_to_id") == actor: return True, step.get("approver_user_id")
        if step.get("approver_user_id") == actor: return True, None
        if step.get("approver_user_id"):
            stamp = iso(now())
            delegation = conn.execute( """SELECT * FROM plat_delegations WHERE org_id = ? AND from_user_id = ? AND to_user_id = ? AND active = 1
                   AND starts_at <= ? AND ends_at >= ?
                   AND (workflow_id IS NULL OR workflow_id = ?)""",
                (ctx["org_id"], step["approver_user_id"], actor, stamp, stamp, request["workflow_id"])).fetchone()
            if delegation: return True, step["approver_user_id"]
            if ROLE_RANK[ctx["role"]] >= ROLE_RANK["admin"]: return True, None
            return False, None
        if ROLE_RANK[ctx["role"]] >= ROLE_RANK[step["approver_role"]]: return True, None
        return False, None

    def approval_action(self, ctx, request_id, body):
        self.require(ctx, "viewer", "write")
        action = self.enum(body.get("action"), "action", ("approve", "reject", "request_changes", "cancel", "resubmit", "delegate", "escalate"))
        comment = clean_text(body.get("comment") or "", "comment", required=False, max_len=2000)
        with self.db.tx() as conn:
            request = self.get_row_conn(conn, "plat_approval_requests", ctx["org_id"], request_id, "approval request")
            step_row = conn.execute( """SELECT * FROM plat_approval_request_steps WHERE request_id = ? AND position = ?""",
                (request_id, request["current_position"])).fetchone()
            step = dict(step_row) if step_row else None
            if action == "cancel":
                if request["status"] not in ("pending", "changes_requested"): raise ApiError(409, "approval request is already closed")
                if ctx["user_id"] != request["requested_by"] and ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"]:
                    raise ApiError(403, "only the requester or a manager can cancel")
                conn.execute( "UPDATE plat_approval_requests SET status = 'cancelled', decided_at = ?, "
                    "version = version + 1, updated_at = ? WHERE id = ?",
                    (iso(now()), iso(now()), request_id))
                if step: conn.execute( "UPDATE plat_approval_request_steps SET status = 'cancelled' " "WHERE id = ?", (step["id"],))
                self.insert_approval_action(conn, ctx, request, step, action, comment)
                self.record(conn, ctx, "approval.cancelled", "approval", request_id, "Approval cancelled: " + request["title"], {})
                return self.approval_detail(ctx["org_id"], request_id)
            if action == "resubmit":
                if request["status"] != "changes_requested": raise ApiError(409, "only a request sent back for changes can be resubmitted")
                if ctx["user_id"] != request["requested_by"]: raise ApiError(403, "only the requester can resubmit")
                new_round = request["round"] + 1
                conn.execute( "UPDATE plat_approval_requests SET status = 'pending', round = ?, "
                    "current_position = 1, decided_at = NULL, version = version + 1, "
                    "updated_at = ? WHERE id = ?", (new_round, iso(now()), request_id))
                conn.execute( "UPDATE plat_approval_request_steps SET status = 'waiting', due_at = NULL, "
                    "delegated_to_id = NULL, escalated_at = NULL WHERE request_id = ?",
                    (request_id,))
                first = dict(conn.execute( """SELECT * FROM plat_approval_request_steps WHERE request_id = ?
                       AND position = 1""", (request_id,)).fetchone())
                conn.execute( "UPDATE plat_approval_request_steps SET status = 'active', due_at = ? " "WHERE id = ?",
                    (iso(now() + timedelta(hours=first["sla_hours"])), first["id"]))
                request["round"] = new_round; self.insert_approval_action(conn, ctx, request, first, action, comment)
                self.notify_approvers(conn, ctx, request, first)
                self.record(conn, ctx, "approval.resubmitted", "approval", request_id, "Approval resubmitted: " + request["title"],
                            {"round": new_round})
                return self.approval_detail(ctx["org_id"], request_id)
            if request["status"] != "pending" or not step: raise ApiError(409, "approval request is not waiting for a decision")
            if action == "escalate":
                overdue = step["due_at"] and step["due_at"] < iso(now())
                if not overdue and ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"] and ctx["user_id"] != request["requested_by"]:
                    raise ApiError(403, "escalation needs an overdue step or a manager")
                self.escalate_step(conn, ctx, request, step, comment); return self.approval_detail(ctx["org_id"], request_id)
            eligible, delegated_from = self.approval_eligibility(conn, ctx, request, step)
            if not eligible: raise ApiError(403, "you are not an approver for the current step")
            if action == "delegate":
                target_id = clean_int(body.get("delegate_to_user_id"), "delegate_to_user_id", 1)
                if target_id == ctx["user_id"] or target_id == request["requested_by"]: raise ApiError(422, "delegate must be another member")
                self.member(conn, ctx["org_id"], target_id, "delegate")
                conn.execute( "UPDATE plat_approval_request_steps SET delegated_to_id = ? WHERE id = ?", (target_id, step["id"]))
                self.insert_approval_action(conn, ctx, request, step, action, comment, delegated_from)
                self.notify(conn, ctx["org_id"], target_id, "approval", "Approval delegated to you: " + request["title"], comment,
                            "approval", request_id)
                self.record(conn, ctx, "approval.delegated", "approval", request_id, "Approval step delegated", {"delegate_to_user_id": target_id})
                return self.approval_detail(ctx["org_id"], request_id)
            if action == "approve" and ctx["user_id"] == request["requested_by"]:
                raise ApiError(403, "the requester cannot approve their own request")
            if action in ("approve", "reject", "request_changes"):
                already = conn.execute( """SELECT id FROM plat_approval_actions WHERE request_id = ?
                       AND step_position = ? AND round = ? AND actor_id = ?
                       AND action = 'approve'""",
                    (request_id, step["position"], request["round"], ctx["user_id"])).fetchone()
                if action == "approve" and already: raise ApiError(409, "you have already approved this step")
                self.insert_approval_action(conn, ctx, request, step, action, comment, delegated_from)
            if action == "reject":
                conn.execute( "UPDATE plat_approval_request_steps SET status = 'rejected' WHERE id = ?", (step["id"],))
                conn.execute( "UPDATE plat_approval_requests SET status = 'rejected', decided_at = ?, "
                    "version = version + 1, updated_at = ? WHERE id = ?",
                    (iso(now()), iso(now()), request_id))
                self.notify(conn, ctx["org_id"], request["requested_by"], "approval", "Approval rejected: " + request["title"], comment,
                            "approval", request_id)
                self.record(conn, ctx, "approval.rejected", "approval", request_id, "Approval rejected: " + request["title"], {"comment": comment})
            elif action == "request_changes":
                conn.execute( "UPDATE plat_approval_request_steps SET status = 'changes_requested' " "WHERE id = ?", (step["id"],))
                conn.execute( "UPDATE plat_approval_requests SET status = 'changes_requested', " "version = version + 1, updated_at = ? WHERE id = ?",
                    (iso(now()), request_id))
                self.notify(conn, ctx["org_id"], request["requested_by"], "approval", "Changes requested: " + request["title"], comment,
                            "approval", request_id)
                self.record(conn, ctx, "approval.changes_requested", "approval", request_id, "Approval changes requested: " + request["title"],
                            {"comment": comment})
            elif action == "approve":
                approvals = conn.execute( """SELECT COUNT(DISTINCT actor_id) AS c FROM plat_approval_actions
                       WHERE request_id = ? AND step_position = ? AND round = ?
                       AND action = 'approve'""",
                    (request_id, step["position"], request["round"])).fetchone()["c"]
                if approvals < step["required_approvals"]:
                    self.record(conn, ctx, "approval.step_progress", "approval", request_id, "Approval step partly approved",
                                {"approvals": approvals, "required": step["required_approvals"]})
                else:
                    conn.execute( "UPDATE plat_approval_request_steps SET status = 'approved' " "WHERE id = ?", (step["id"],))
                    next_row = conn.execute( """SELECT * FROM plat_approval_request_steps WHERE request_id = ? AND position = ?""",
                        (request_id, step["position"] + 1)).fetchone()
                    if next_row:
                        next_step = dict(next_row)
                        conn.execute( "UPDATE plat_approval_request_steps SET status = 'active', " "due_at = ? WHERE id = ?",
                            (iso(now() + timedelta(hours=next_step["sla_hours"])), next_step["id"]))
                        conn.execute( "UPDATE plat_approval_requests SET current_position = ?, " "version = version + 1, updated_at = ? WHERE id = ?",
                            (next_step["position"], iso(now()), request_id))
                        self.notify_approvers(conn, ctx, request, next_step)
                        self.record(conn, ctx, "approval.step_approved", "approval", request_id, "Approval step approved",
                                    {"step": step["name"], "next_step": next_step["name"]})
                    else:
                        conn.execute( "UPDATE plat_approval_requests SET status = 'approved', "
                            "decided_at = ?, version = version + 1, updated_at = ? "
                            "WHERE id = ?", (iso(now()), iso(now()), request_id))
                        self.notify(conn, ctx["org_id"], request["requested_by"], "approval", "Approval approved: " + request["title"],
                                    comment, "approval", request_id)
                        self.record(conn, ctx, "approval.approved", "approval", request_id, "Approval approved: " + request["title"], {})
        return self.approval_detail(ctx["org_id"], request_id)

    def insert_approval_action(self, conn, ctx, request, step, action, comment, delegated_from=None):
        conn.execute( """INSERT INTO plat_approval_actions(org_id, request_id, step_position, round,
               actor_id, action, comment, delegated_from_id) VALUES(?,?,?,?,?,?,?,?)""",
            (ctx["org_id"], request["id"], step["position"] if step else 1, request["round"], ctx["user_id"], action, comment, delegated_from))

    def escalate_step(self, conn, ctx, request, step, comment=""):
        new_user = step.get("escalation_user_id"); new_role = step.get("escalation_role")
        if not new_user and not new_role: raise ApiError(409, "this step has no escalation target")
        conn.execute( """UPDATE plat_approval_request_steps SET approver_user_id = ?, approver_role = ?, delegated_to_id = NULL, escalated_at = ?,
               escalation_count = escalation_count + 1, due_at = ? WHERE id = ?""",
            (new_user, new_role or step["approver_role"], iso(now()), iso(now() + timedelta(hours=step["sla_hours"])), step["id"]))
        self.insert_approval_action(conn, ctx, request, step, "escalate", comment); updated = dict(step)
        updated["approver_user_id"] = new_user; updated["approver_role"] = new_role or step["approver_role"]
        updated["delegated_to_id"] = None; self.notify_approvers(conn, ctx, request, updated)
        self.record(conn, ctx, "approval.escalated", "approval", request["id"], "Approval escalated: " + request["title"],
                    {"step": step["name"], "escalation_role": new_role, "escalation_user_id": new_user})

    def escalate_overdue(self, ctx):
        self.require(ctx, "manager", "write"); escalated = []; skipped = []
        with self.db.tx() as conn:
            rows = conn.execute( """SELECT r.*, s.id AS step_id, s.position, s.name AS step_name,
                   s.approver_role, s.approver_user_id, s.delegated_to_id,
                   s.required_approvals, s.sla_hours, s.escalation_role,
                   s.escalation_user_id, s.due_at
                   FROM plat_approval_requests r
                   JOIN plat_approval_request_steps s
                     ON s.request_id = r.id AND s.position = r.current_position
                   WHERE r.org_id = ? AND r.status = 'pending' AND s.status = 'active'
                   AND s.due_at IS NOT NULL AND s.due_at < ?""",
                (ctx["org_id"], iso(now()))).fetchall()
            for row in rows:
                request = {key: row[key] for key in ("id", "org_id", "workflow_id", "title", "requested_by", "round")}
                step = {"id": row["step_id"], "position": row["position"], "name": row["step_name"], "approver_role": row["approver_role"],
                        "approver_user_id": row["approver_user_id"],
                        "delegated_to_id": row["delegated_to_id"],
                        "sla_hours": row["sla_hours"],
                        "escalation_role": row["escalation_role"],
                        "escalation_user_id": row["escalation_user_id"]}
                if not step["escalation_user_id"] and not step["escalation_role"]: skipped.append(request["id"]); continue
                self.escalate_step(conn, ctx, request, step, "Escalated after the step deadline")
                escalated.append(request["id"])
        return {"escalated": escalated, "skipped_without_target": skipped, "count": len(escalated)}

    # ---------- delegations ----------

    def list_delegations(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        if ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"]:
            where.append("(from_user_id = ? OR to_user_id = ?)"); params += [ctx["user_id"], ctx["user_id"]]
        return self.list_rows(ctx, query, "plat_delegations", where, params)

    def create_delegation(self, ctx, body):
        self.require(ctx, "staff", "write"); from_user_id = clean_int(body.get("from_user_id", ctx["user_id"]), "from_user_id", 1)
        to_user_id = clean_int(body.get("to_user_id"), "to_user_id", 1)
        if from_user_id != ctx["user_id"] and ROLE_RANK[ctx["role"]] < ROLE_RANK["admin"]:
            raise ApiError(403, "only an admin can delegate for another member")
        if from_user_id == to_user_id: raise ApiError(422, "delegate must be another member")
        starts_at = self.parse_moment(body.get("starts_at") or iso(now()), "starts_at", True)
        ends_at = self.parse_moment(body.get("ends_at"), "ends_at", True)
        if ends_at <= starts_at: raise ApiError(422, "ends_at must be after starts_at")
        workflow_id = self.optional_int(body, "workflow_id", 1); reason = clean_text(body.get("reason") or "", "reason", required=False, max_len=500)
        with self.db.tx() as conn:
            self.member(conn, ctx["org_id"], from_user_id, "delegating user"); self.member(conn, ctx["org_id"], to_user_id, "delegate")
            if workflow_id: self.get_row_conn(conn, "plat_approval_workflows", ctx["org_id"], workflow_id, "approval workflow")
            delegation_id = conn.execute( """INSERT INTO plat_delegations(org_id, from_user_id, to_user_id,
                   workflow_id, reason, starts_at, ends_at, created_by)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], from_user_id, to_user_id, workflow_id, reason, starts_at, ends_at, ctx["user_id"])).lastrowid
            self.notify(conn, ctx["org_id"], to_user_id, "delegation", "Approval delegation given to you", reason, "delegation", delegation_id)
            self.record(conn, ctx, "delegation.created", "delegation", delegation_id, "Approval delegation created",
                        {"from_user_id": from_user_id, "to_user_id": to_user_id})
        return self.get_row("plat_delegations", ctx["org_id"], delegation_id, "delegation")

    def update_delegation(self, ctx, delegation_id, body):
        self.require(ctx, "staff", "write"); row = self.get_row("plat_delegations", ctx["org_id"], delegation_id, "delegation")
        if ctx["user_id"] not in (row["from_user_id"], row["created_by"]) and ROLE_RANK[ctx["role"]] < ROLE_RANK["admin"]:
            raise ApiError(403, "you cannot change this delegation")
        updates = {}
        if "active" in body: updates["active"] = self.flag_value(body.get("active"), "active")
        if "ends_at" in body:
            updates["ends_at"] = self.parse_moment(body.get("ends_at"), "ends_at", True)
            if updates["ends_at"] <= row["starts_at"]: raise ApiError(422, "ends_at must be after starts_at")
        if "reason" in body: updates["reason"] = clean_text(body.get("reason") or "", "reason", required=False, max_len=500)
        if not updates: raise ApiError(422, "nothing to update")
        with self.db.tx() as conn:
            assignments = ", ".join(key + " = ?" for key in updates)
            conn.execute("UPDATE plat_delegations SET %s WHERE org_id = ? AND id = ?" % assignments,
                         list(updates.values()) + [ctx["org_id"], delegation_id])
            self.record(conn, ctx, "delegation.updated", "delegation", delegation_id, "Approval delegation updated", {"fields": sorted(updates)})
        return self.get_row("plat_delegations", ctx["org_id"], delegation_id, "delegation")

    def delete_delegation(self, ctx, delegation_id):
        result = self.update_delegation(ctx, delegation_id, {"active": False}); return {"deactivated": True, "delegation": result}

    # ---------- tasks, comments, mentions and activity ----------

    TASK_TRANSITIONS = { "open": ("in_progress", "blocked", "done", "cancelled"), "in_progress": ("open", "blocked", "done", "cancelled"),
        "blocked": ("open", "in_progress", "cancelled"),
        "done": ("open",),
        "cancelled": ("open",),
    }

    def task_detail(self, org_id, task_id):
        task = self.get_row("plat_tasks", org_id, task_id, "task")
        task["comments"] = self.db.query( """SELECT c.*, u.name AS author_name FROM plat_comments c JOIN users u ON u.id = c.author_id
               WHERE c.org_id = ? AND c.task_id = ? ORDER BY c.id""",
            (org_id, task_id))
        task["overdue"] = bool(task["due_at"] and task["status"] not in ("done", "cancelled") and task["due_at"] < iso(now())); return task

    def can_touch_task(self, ctx, task):
        return (ROLE_RANK[ctx["role"]] >= ROLE_RANK["manager"] or ctx["user_id"] in (task["created_by"], task["assignee_id"]))

    def list_tasks(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        status = self.qval(query, "status", "")
        if status: where.append("status = ?"); params.append(self.enum(status, "status", tuple(self.TASK_TRANSITIONS)))
        priority = self.qval(query, "priority", "")
        if priority: where.append("priority = ?"); params.append(self.enum(priority, "priority", ("low", "normal", "high", "urgent")))
        assignee = self.qval(query, "assignee_id", "")
        if assignee:
            try:
                assignee_id = int(assignee)
            except ValueError:
                raise ApiError(422, "assignee_id must be a number")
            where.append("assignee_id = ?"); params.append(assignee_id)
        if self.qval(query, "mine", "") in ("1", "true"): where.append("assignee_id = ?"); params.append(ctx["user_id"])
        if self.qval(query, "overdue", "") in ("1", "true"):
            where.append("due_at IS NOT NULL AND due_at < ? AND status NOT IN ('done', 'cancelled')"); params.append(iso(now()))
        entity_type = self.qval(query, "entity_type", "")
        if entity_type: where.append("entity_type = ?"); params.append(self.enum(entity_type, "entity_type", ENTITY_TYPES + ("",)))
        search = self.qval(query, "q", "").strip()
        if search: where.append("(title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')"); params += [self.like_term(search)] * 2
        result = self.list_rows(ctx, query, "plat_tasks", where, params, order="CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 "
                                      "WHEN 'normal' THEN 2 ELSE 3 END, "
                                      "(due_at IS NULL), due_at, id DESC")
        for item in result["items"]:
            item["overdue"] = bool(item["due_at"] and item["status"] not in ("done", "cancelled") and item["due_at"] < iso(now()))
        return result

    def create_task(self, ctx, body):
        self.require(ctx, "staff", "write"); title = clean_text(body.get("title"), "title", max_len=300)
        description = clean_text(body.get("description") or "", "description", required=False, max_len=4000)
        priority = self.enum(body.get("priority") or "normal", "priority", ("low", "normal", "high", "urgent"))
        assignee_id = self.optional_int(body, "assignee_id", 1); entity_type = body.get("entity_type") or ""
        if entity_type: entity_type = self.enum(entity_type, "entity_type", ENTITY_TYPES)
        entity_id = self.optional_int(body, "entity_id", 1); due_at = self.parse_moment(body.get("due_at"), "due_at")
        mention_ids = body.get("mention_user_ids") or []
        if not isinstance(mention_ids, list): raise ApiError(422, "mention_user_ids must be a list")
        with self.db.tx() as conn:
            if assignee_id: self.member(conn, ctx["org_id"], assignee_id, "assignee")
            self.check_entity_exists(conn, ctx["org_id"], entity_type or "generic", entity_id)
            task_id = conn.execute( """INSERT INTO plat_tasks(org_id, title, description, priority,
                   assignee_id, created_by, entity_type, entity_id, due_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], title, description, priority, assignee_id, ctx["user_id"], entity_type, entity_id, due_at)).lastrowid
            if assignee_id and assignee_id != ctx["user_id"]:
                self.notify(conn, ctx["org_id"], assignee_id, "task", "Task assigned to you: " + title, description, "task", task_id)
            mentions = self.resolve_mentions(conn, ctx["org_id"], title + " " + description, mention_ids)
            self.store_mentions(conn, ctx, "task", task_id, mentions, "You were mentioned in a task: " + title)
            self.record(conn, ctx, "task.created", "task", task_id, "Task created: " + title, {"priority": priority})
        return self.task_detail(ctx["org_id"], task_id)

    def update_task(self, ctx, task_id, body):
        self.require(ctx, "staff", "write"); task = self.get_row("plat_tasks", ctx["org_id"], task_id, "task")
        if not self.can_touch_task(ctx, task): raise ApiError(403, "only the creator, assignee or a manager can change this task")
        self.check_version(task, body); updates = {}
        if "title" in body: updates["title"] = clean_text(body.get("title"), "title", max_len=300)
        if "description" in body: updates["description"] = clean_text(body.get("description") or "", "description", required=False, max_len=4000)
        if "priority" in body: updates["priority"] = self.enum(body.get("priority"), "priority", ("low", "normal", "high", "urgent"))
        if "due_at" in body: updates["due_at"] = self.parse_moment(body.get("due_at"), "due_at")
        if "assignee_id" in body: updates["assignee_id"] = self.optional_int(body, "assignee_id", 1)
        if "status" in body:
            status = self.enum(body.get("status"), "status", tuple(self.TASK_TRANSITIONS))
            if status != task["status"] and status not in self.TASK_TRANSITIONS[task["status"]]:
                raise ApiError(409, "task cannot move from " + task["status"] + " to " + status)
            if task["status"] in ("done", "cancelled") and status == "open" \
                    and ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"] and ctx["user_id"] != task["assignee_id"]:
                raise ApiError(403, "only the assignee or a manager can reopen this task")
            updates["status"] = status; updates["completed_at"] = iso(now()) if status == "done" else None
        if not updates: raise ApiError(422, "nothing to update")
        with self.db.tx() as conn:
            if updates.get("assignee_id"): self.member(conn, ctx["org_id"], updates["assignee_id"], "assignee")
            assignments = ", ".join(key + " = ?" for key in updates)
            cursor = conn.execute( "UPDATE plat_tasks SET %s, version = version + 1, updated_at = ? "
                "WHERE org_id = ? AND id = ? AND version = ?" % assignments,
                list(updates.values()) + [iso(now()), ctx["org_id"], task_id, task["version"]])
            if not cursor.rowcount: raise ApiError(409, "record changed since you loaded it")
            new_assignee = updates.get("assignee_id")
            if new_assignee and new_assignee != task["assignee_id"] and new_assignee != ctx["user_id"]:
                self.notify(conn, ctx["org_id"], new_assignee, "task", "Task assigned to you: " + task["title"], "", "task", task_id)
            if updates.get("status") == "done" and task["created_by"] != ctx["user_id"]:
                self.notify(conn, ctx["org_id"], task["created_by"], "task", "Task completed: " + task["title"], "", "task", task_id)
            self.record(conn, ctx, "task.updated", "task", task_id, "Task updated: " + task["title"], {"fields": sorted(updates)})
        return self.task_detail(ctx["org_id"], task_id)

    def delete_task(self, ctx, task_id):
        self.require(ctx, "manager", "write"); task = self.get_row("plat_tasks", ctx["org_id"], task_id, "task")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM plat_tasks WHERE org_id = ? AND id = ?", (ctx["org_id"], task_id))
            self.record(conn, ctx, "task.deleted", "task", task_id, "Task deleted: " + task["title"], {})
        return {"deleted": True, "id": task_id}

    def add_comment(self, ctx, body, task_id=None):
        self.require(ctx, "staff", "write"); text = clean_text(body.get("body"), "body", max_len=4000)
        entity_type = body.get("entity_type") or ("task" if task_id else "")
        if entity_type: entity_type = self.enum(entity_type, "entity_type", ENTITY_TYPES)
        entity_id = task_id if task_id else self.optional_int(body, "entity_id", 1)
        if not task_id and (not entity_type or not entity_id): raise ApiError(422, "entity_type and entity_id are required for a comment")
        mention_ids = body.get("mention_user_ids") or []
        if not isinstance(mention_ids, list): raise ApiError(422, "mention_user_ids must be a list")
        with self.db.tx() as conn:
            task = None
            if task_id:
                task = self.get_row_conn(conn, "plat_tasks", ctx["org_id"], task_id, "task")
            else:
                self.check_entity_exists(conn, ctx["org_id"], entity_type, entity_id)
            comment_id = conn.execute( """INSERT INTO plat_comments(org_id, task_id, entity_type, entity_id, author_id, body) VALUES(?,?,?,?,?,?)""",
                (ctx["org_id"], task_id, entity_type, entity_id, ctx["user_id"], text)).lastrowid
            mentions = self.resolve_mentions(conn, ctx["org_id"], text, mention_ids); title = "You were mentioned in a comment"
            if task: title = "You were mentioned on task: " + task["title"]
            self.store_mentions(conn, ctx, "comment", comment_id, mentions, title)
            if task:
                watchers = {task["created_by"], task["assignee_id"]} - {ctx["user_id"], None}
                for watcher in watchers:
                    if watcher not in mentions:
                        self.notify(conn, ctx["org_id"], watcher, "comment", "New comment on task: " + task["title"], text[:500], "task", task_id)
            self.record(conn, ctx, "comment.created", entity_type or "comment", entity_id or comment_id, "Comment added", {"comment_id": comment_id})
        return self.db.one( """SELECT c.*, u.name AS author_name FROM plat_comments c
               JOIN users u ON u.id = c.author_id WHERE c.id = ?""", (comment_id,))

    def list_comments(self, ctx, query, task_id=None):
        self.require(ctx, "viewer", "read")
        where, params = ["c.org_id = ?"], [ctx["org_id"]]
        if task_id:
            self.get_row("plat_tasks", ctx["org_id"], task_id, "task"); where.append("c.task_id = ?"); params.append(task_id)
        else:
            entity_type = self.qval(query, "entity_type", ""); entity_id = self.qval(query, "entity_id", "")
            if entity_type: where.append("c.entity_type = ?"); params.append(self.enum(entity_type, "entity_type", ENTITY_TYPES))
            if entity_id:
                try:
                    params.append(int(entity_id))
                except ValueError:
                    raise ApiError(422, "entity_id must be a number")
                where.append("c.entity_id = ?")
        limit, offset = self.pagination(query); clause = " AND ".join(where)
        total = self.db.one("SELECT COUNT(*) AS c FROM plat_comments c WHERE " + clause, params)["c"]
        rows = self.db.query( """SELECT c.*, u.name AS author_name FROM plat_comments c JOIN users u ON u.id = c.author_id WHERE %s
               ORDER BY c.id LIMIT ? OFFSET ?""" % clause,
            params + [limit, offset])
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def list_mentions(self, ctx, query):
        self.require(ctx, "viewer", "read"); where = ["org_id = ?", "mentioned_user_id = ?"]; params = [ctx["org_id"], ctx["user_id"]]
        if self.qval(query, "unseen", "") in ("1", "true"): where.append("seen_at IS NULL")
        return self.list_rows(ctx, query, "plat_mentions", where, params)

    def mark_mention_seen(self, ctx, mention_id):
        self.require(ctx, "viewer", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( """UPDATE plat_mentions SET seen_at = COALESCE(seen_at, ?)
                   WHERE org_id = ? AND id = ? AND mentioned_user_id = ?""",
                (iso(now()), ctx["org_id"], mention_id, ctx["user_id"]))
            if not cursor.rowcount: raise ApiError(404, "mention not found")
        return {"seen": True, "id": mention_id}

    def activity_feed(self, ctx, query):
        self.require(ctx, "viewer", "read"); limit, offset = self.pagination(query); source = self.qval(query, "source", "platform")
        if source not in ("platform", "all", "audit"): raise ApiError(422, "source is not allowed")
        items = []
        if source in ("platform", "all"):
            where, params = ["org_id = ?"], [ctx["org_id"]]
            entity_type = self.qval(query, "entity_type", "")
            if entity_type: where.append("entity_type = ?"); params.append(entity_type)
            rows = self.db.query( """SELECT a.*, u.name AS actor_name FROM plat_activity a LEFT JOIN users u ON u.id = a.actor_id WHERE %s
                   ORDER BY a.id DESC LIMIT ?""" % " AND ".join( ["a." + part if not part.startswith("a.") else part
                        for part in where]),
                params + [limit + offset + 200])
            for row in rows: item = self.present(row, ("details_json",)); item["source"] = "platform"; items.append(item)
        if source in ("all", "audit"):
            self.require(ctx, "admin" if source == "audit" else "viewer", "read")
            rows = self.db.query( """SELECT a.id, a.org_id, a.user_id AS actor_id, a.action AS verb,
                   a.entity AS entity_type, a.entity_id, a.details AS details_json,
                   a.created_at, u.name AS actor_name FROM audit_log a
                   LEFT JOIN users u ON u.id = a.user_id
                   WHERE a.org_id = ? AND a.action NOT LIKE 'platformops.%'
                   ORDER BY a.id DESC LIMIT ?""",
                (ctx["org_id"], limit + offset + 200))
            for row in rows:
                item = self.present(row, ("details_json",)); item["summary"] = item["verb"].replace(".", " ").replace("_", " ")
                item["source"] = "audit"; items.append(item)
        items.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True); total = len(items)
        return {"items": items[offset:offset + limit], "total": total, "limit": limit, "offset": offset}

    # ---------- notifications, preferences and digests ----------

    NOTIFICATION_KINDS = ("*", "approval", "task", "comment", "mention", "delegation", "import", "export", "backup", "quality", "digest", "system")

    def list_notifications(self, ctx, query):
        self.require(ctx, "viewer", "read"); where = ["org_id = ?", "user_id = ?"]; params = [ctx["org_id"], ctx["user_id"]]
        if self.qval(query, "unread", "") in ("1", "true"): where.append("read_at IS NULL")
        kind = self.qval(query, "kind", "")
        if kind: where.append("kind = ?"); params.append(self.enum(kind, "kind", self.NOTIFICATION_KINDS))
        result = self.list_rows(ctx, query, "plat_notifications", where, params)
        result["unread_count"] = self.db.one( """SELECT COUNT(*) AS c FROM plat_notifications WHERE org_id = ? AND user_id = ? AND read_at IS NULL""",
            (ctx["org_id"], ctx["user_id"]))["c"]
        return result

    def mark_notification_read(self, ctx, notification_id):
        self.require(ctx, "viewer", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( """UPDATE plat_notifications SET read_at = COALESCE(read_at, ?) WHERE org_id = ? AND id = ? AND user_id = ?""",
                (iso(now()), ctx["org_id"], notification_id, ctx["user_id"]))
            if not cursor.rowcount: raise ApiError(404, "notification not found")
        return {"read": True, "id": notification_id}

    def mark_all_notifications_read(self, ctx):
        self.require(ctx, "viewer", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( """UPDATE plat_notifications SET read_at = ? WHERE org_id = ? AND user_id = ? AND read_at IS NULL""",
                (iso(now()), ctx["org_id"], ctx["user_id"]))
            count = cursor.rowcount
        return {"read": True, "count": count}

    def get_preferences(self, ctx):
        self.require(ctx, "viewer", "read")
        rows = self.db.query( """SELECT * FROM plat_notification_prefs WHERE org_id = ? AND user_id = ? ORDER BY kind""",
            (ctx["org_id"], ctx["user_id"]))
        return {"items": rows, "kinds": list(self.NOTIFICATION_KINDS)}

    def update_preferences(self, ctx, body):
        self.require(ctx, "viewer", "write"); entries = body.get("preferences")
        if entries is None: entries = [body]
        if not isinstance(entries, list) or not entries or len(entries) > 30: raise ApiError(422, "preferences must be a list of preference objects")
        cleaned = []
        for entry in entries:
            if not isinstance(entry, dict): raise ApiError(422, "each preference must be an object")
            kind = self.enum(entry.get("kind") or "*", "kind", self.NOTIFICATION_KINDS)
            digest_mode = self.enum(entry.get("digest_mode") or "immediate", "digest_mode", ("immediate", "daily", "weekly", "off"))
            quiet_start = entry.get("quiet_start"); quiet_end = entry.get("quiet_end")
            if quiet_start is not None: quiet_start = clean_int(quiet_start, "quiet_start", 0, 23)
            if quiet_end is not None: quiet_end = clean_int(quiet_end, "quiet_end", 0, 23)
            cleaned.append({ "kind": kind, "in_app": self.flag_value(entry.get("in_app", digest_mode != "off"), "in_app"),
                "email_enabled": self.flag_value(entry.get("email_enabled", False), "email_enabled"),
                "digest_mode": "immediate" if digest_mode == "off" else digest_mode,
                "quiet_start": quiet_start,
                "quiet_end": quiet_end,
            })
        with self.db.tx() as conn:
            for entry in cleaned:
                conn.execute( """INSERT INTO plat_notification_prefs(org_id, user_id, kind, in_app,
                       email_enabled, digest_mode, quiet_start, quiet_end, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(org_id, user_id, kind) DO UPDATE SET
                       in_app = excluded.in_app,
                       email_enabled = excluded.email_enabled,
                       digest_mode = excluded.digest_mode,
                       quiet_start = excluded.quiet_start,
                       quiet_end = excluded.quiet_end,
                       updated_at = excluded.updated_at""",
                    (ctx["org_id"], ctx["user_id"], entry["kind"], entry["in_app"],
                     entry["email_enabled"], entry["digest_mode"], entry["quiet_start"],
                     entry["quiet_end"], iso(now())))
            self.record(conn, ctx, "notification_preferences.updated", "user", ctx["user_id"], "Notification preferences updated",
                        {"kinds": [entry["kind"] for entry in cleaned]})
        return self.get_preferences(ctx)

    def digest_next_run(self, frequency, hour_utc, weekday, after=None):
        moment = after or now(); candidate = moment.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
        if frequency == "daily":
            if candidate <= moment: candidate += timedelta(days=1)
            return iso(candidate)
        target = weekday if weekday is not None else 0; days_ahead = (target - candidate.weekday()) % 7; candidate += timedelta(days=days_ahead)
        if candidate <= moment: candidate += timedelta(days=7)
        return iso(candidate)

    def list_digest_rules(self, ctx, query):
        self.require(ctx, "viewer", "read")
        return self.list_rows(ctx, query, "plat_digest_rules", ["org_id = ?", "user_id = ?"], [ctx["org_id"], ctx["user_id"]])

    def create_digest_rule(self, ctx, body):
        self.require(ctx, "viewer", "write"); name = clean_text(body.get("name"), "name", max_len=200)
        kind = self.enum(body.get("kind") or "*", "kind", self.NOTIFICATION_KINDS)
        frequency = self.enum(body.get("frequency") or "daily", "frequency", ("daily", "weekly"))
        hour_utc = clean_int(body.get("hour_utc", 7), "hour_utc", 0, 23); weekday = body.get("weekday")
        if frequency == "weekly":
            weekday = clean_int(weekday if weekday is not None else 0, "weekday", 0, 6)
        else:
            weekday = None
        enabled = self.flag_value(body.get("enabled", True), "enabled")
        try:
            with self.db.tx() as conn:
                rule_id = conn.execute( """INSERT INTO plat_digest_rules(org_id, user_id, name, kind, frequency,
                       hour_utc, weekday, enabled, next_run_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], ctx["user_id"], name, kind, frequency, hour_utc, weekday, enabled,
                     self.digest_next_run(frequency, hour_utc, weekday))).lastrowid
                self.record(conn, ctx, "digest_rule.created", "digest_rule", rule_id, "Digest rule created", {"name": name, "frequency": frequency})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a digest rule with that name already exists")
        return self.get_row("plat_digest_rules", ctx["org_id"], rule_id, "digest rule")

    def update_digest_rule(self, ctx, rule_id, body):
        self.require(ctx, "viewer", "write")
        row = self.db.one( "SELECT * FROM plat_digest_rules WHERE org_id = ? AND id = ? AND user_id = ?", (ctx["org_id"], rule_id, ctx["user_id"]))
        if not row: raise ApiError(404, "digest rule not found")
        updates = {}
        if "name" in body: updates["name"] = clean_text(body.get("name"), "name", max_len=200)
        if "kind" in body: updates["kind"] = self.enum(body.get("kind"), "kind", self.NOTIFICATION_KINDS)
        if "frequency" in body: updates["frequency"] = self.enum(body.get("frequency"), "frequency", ("daily", "weekly"))
        if "hour_utc" in body: updates["hour_utc"] = clean_int(body.get("hour_utc"), "hour_utc", 0, 23)
        if "weekday" in body: updates["weekday"] = clean_int(body.get("weekday"), "weekday", 0, 6)
        if "enabled" in body: updates["enabled"] = self.flag_value(body.get("enabled"), "enabled")
        if not updates: raise ApiError(422, "nothing to update")
        merged = dict(row); merged.update(updates)
        updates["next_run_at"] = self.digest_next_run( merged["frequency"], merged["hour_utc"], merged.get("weekday"))
        try:
            with self.db.tx() as conn:
                assignments = ", ".join(key + " = ?" for key in updates)
                conn.execute("UPDATE plat_digest_rules SET %s WHERE org_id = ? AND id = ?" % assignments,
                             list(updates.values()) + [ctx["org_id"], rule_id])
                self.record(conn, ctx, "digest_rule.updated", "digest_rule", rule_id, "Digest rule updated", {"fields": sorted(updates)})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a digest rule with that name already exists")
        return self.get_row("plat_digest_rules", ctx["org_id"], rule_id, "digest rule")

    def delete_digest_rule(self, ctx, rule_id):
        self.require(ctx, "viewer", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( "DELETE FROM plat_digest_rules WHERE org_id = ? AND id = ? AND user_id = ?",
                (ctx["org_id"], rule_id, ctx["user_id"]))
            if not cursor.rowcount: raise ApiError(404, "digest rule not found")
            self.record(conn, ctx, "digest_rule.deleted", "digest_rule", rule_id, "Digest rule deleted", {})
        return {"deleted": True, "id": rule_id}

    def run_digest_rule(self, ctx, rule_id):
        self.require(ctx, "viewer", "write")
        with self.db.tx() as conn:
            rule = conn.execute( "SELECT * FROM plat_digest_rules WHERE org_id = ? AND id = ? AND user_id = ?",
                (ctx["org_id"], rule_id, ctx["user_id"])).fetchone()
            if not rule: raise ApiError(404, "digest rule not found")
            rule = dict(rule); where = ["org_id = ?", "user_id = ?", "digested_at IS NULL", "kind <> 'digest'"]
            params = [ctx["org_id"], ctx["user_id"]]
            if rule["kind"] != "*": where.append("kind = ?"); params.append(rule["kind"])
            if rule["last_run_at"]: where.append("created_at > ?"); params.append(rule["last_run_at"])
            rows = [dict(r) for r in conn.execute( "SELECT * FROM plat_notifications WHERE %s ORDER BY id LIMIT 500"
                % " AND ".join(where), params).fetchall()]
            lines = []; by_kind = {}
            for row in rows: by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1; lines.append(row["title"])
            summary = "Digest " + rule["name"] + " has " + str(len(rows)) + " updates"; digest_id = None
            if rows:
                digest_id = conn.execute( """INSERT INTO plat_notifications(org_id, user_id, kind, title, body, entity_type, entity_id, delivery_mode)
                       VALUES(?,?, 'digest', ?, ?, 'digest_rule', ?, 'immediate')""",
                    (ctx["org_id"], ctx["user_id"], summary, "\n".join(lines[:100]), rule_id)).lastrowid
                marks = ",".join("?" for _ in rows)
                conn.execute( "UPDATE plat_notifications SET digested_at = ? WHERE id IN (%s)" % marks, [iso(now())] + [row["id"] for row in rows])
            conn.execute( "UPDATE plat_digest_rules SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                (iso(now()), self.digest_next_run(rule["frequency"], rule["hour_utc"], rule["weekday"]), rule_id))
            self.record(conn, ctx, "digest.run", "digest_rule", rule_id, "Digest prepared", {"count": len(rows), "by_kind": by_kind})
        return {"rule_id": rule_id, "count": len(rows), "by_kind": by_kind, "digest_notification_id": digest_id, "titles": lines[:100]}

    def run_due_digests(self, ctx):
        self.require(ctx, "manager", "write")
        due = self.db.query( """SELECT id, user_id FROM plat_digest_rules WHERE org_id = ? AND enabled = 1
               AND next_run_at IS NOT NULL AND next_run_at <= ? ORDER BY id LIMIT 100""",
            (ctx["org_id"], iso(now())))
        results = []
        for rule in due:
            owner_ctx = dict(ctx); owner_ctx["user_id"] = rule["user_id"]; owner_ctx["role"] = "viewer"; owner_ctx["scopes"] = ["read", "write"]
            results.append(self.run_digest_rule(owner_ctx, rule["id"]))
        return {"ran": len(results), "results": results}

    # ---------- document templates and rendering ----------

    VARIABLE_PATTERN = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*((?:\s*\|\s*[a-z_]+(?::[^}|]*)?)*)\s*\}\}")
    FILTER_PATTERN = re.compile(r"\|\s*([a-z_]+)(?::([^}|]*))?")
    TEMPLATE_FILTERS = ("money", "date", "upper", "lower", "title", "default", "number")

    def template_filters(self, match):
        return [(name, argument.strip() if argument is not None else None)
                for name, argument in self.FILTER_PATTERN.findall(match.group(2) or "")]

    def template_variables(self, *texts):
        found = []
        for text in texts:
            for match in self.VARIABLE_PATTERN.finditer(text or ""):
                if match.group(1) not in found: found.append(match.group(1))
        return found

    def template_required_variables(self, *texts):
        required = []
        for text in texts:
            for match in self.VARIABLE_PATTERN.finditer(text or ""):
                filters = self.template_filters(match)
                if any(name == "default" for name, _ in filters): continue
                if match.group(1) not in required: required.append(match.group(1))
        return required

    def validate_template_text(self, subject, body):
        for label, text in (("subject", subject), ("body", body)):
            stripped = self.VARIABLE_PATTERN.sub("", text or "")
            if "{{" in stripped or "}}" in stripped: raise ApiError(422, label + " has an incomplete variable marker")
            for match in self.VARIABLE_PATTERN.finditer(text or ""):
                for filter_name, argument in self.template_filters(match):
                    if filter_name not in self.TEMPLATE_FILTERS: raise ApiError(422, "template filter " + filter_name + " is not allowed")
                    if filter_name == "default" and argument is None: raise ApiError(422, "default filter needs a value after the colon")
        return self.template_variables(subject, body)

    def format_money(self, cents):
        if isinstance(cents, bool) or not isinstance(cents, int): raise ApiError(422, "money values must be whole cents")
        sign = ""; value = cents
        if value < 0: sign = "minus "; value = abs(value)
        return sign + format(value // 100, ",") + "." + format(value % 100, "02d")

    def apply_template_filter(self, name, value, filter_name, argument):
        if filter_name == "money": return self.format_money(value)
        if filter_name == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)): raise ApiError(422, "variable " + name + " must be a number")
            return format(value, ",")
        if filter_name == "date": return self.parse_day(str(value)[:10], name, True)
        if filter_name == "upper": return str(value).upper()
        if filter_name == "lower": return str(value).lower()
        if filter_name == "title": return str(value).title()
        if filter_name == "default": return str(value) if str(value) != "" else argument
        return str(value)

    def render_text(self, text, variables):
        missing = []
        def replace(match):
            name = match.group(1); filters = self.template_filters(match)
            if name not in variables or variables.get(name) is None:
                defaults = [argument for filter_name, argument in filters if filter_name == "default"]
                if not defaults:
                    missing.append(name); return ""
                value = defaults[0]
                remaining = filters[[f for f, _ in filters].index("default") + 1:]
                for filter_name, argument in remaining:
                    value = self.apply_template_filter(name, value, filter_name, argument)
                return html.escape(str(value), quote=True)
            value = variables[name]
            if isinstance(value, (dict, list)): raise ApiError(422, "variable " + name + " must be a simple value")
            rendered = value
            for filter_name, argument in filters:
                rendered = self.apply_template_filter(name, rendered, filter_name, argument)
            if not filters: rendered = str(value)
            return html.escape(str(rendered), quote=True)
        rendered = self.VARIABLE_PATTERN.sub(replace, text or "")
        if missing: raise ApiError(422, "missing template variables: " + ", ".join(sorted(set(missing))))
        return rendered

    def scalar_variables(self, value, field="variables"):
        if value is None: return {}
        if not isinstance(value, dict) or len(value) > 200: raise ApiError(422, field + " must be an object of simple values")
        cleaned = {}
        for key, item in value.items():
            key = clean_text(key, "variable name", max_len=80)
            if not re.match(r"^[A-Za-z][A-Za-z0-9_]*$", key): raise ApiError(422, "variable name " + key + " is not allowed")
            if isinstance(item, str):
                cleaned[key] = clean_text(item, key, required=False, max_len=4000)
            elif isinstance(item, bool) or item is None:
                cleaned[key] = item
            elif isinstance(item, int):
                cleaned[key] = clean_int(item, key)
            elif isinstance(item, float):
                if item != item or item in (float("inf"), float("-inf")): raise ApiError(422, key + " must be a finite number")
                cleaned[key] = item
            else:
                raise ApiError(422, "variable " + key + " must be a simple value")
        return cleaned

    def template_present(self, row):
        item = dict(row); item["variables"] = self.template_variables(item["subject"], item["body"]); return item

    def list_templates(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        kind = self.qval(query, "kind", "")
        if kind: where.append("kind = ?"); params.append(self.enum(kind, "kind", TEMPLATE_KINDS))
        result = self.list_rows(ctx, query, "plat_templates", where, params, order="kind, name")
        result["items"] = [self.template_present(item) for item in result["items"]]; return result

    def create_template(self, ctx, body):
        self.require(ctx, "manager", "write"); key = clean_text(body.get("key"), "key", max_len=80).lower()
        if not re.match(r"^[a-z][a-z0-9_]*$", key): raise ApiError(422, "key must start with a letter and use underscores")
        values = { "key": key, "name": clean_text(body.get("name"), "name", max_len=200),
            "kind": self.enum(body.get("kind") or "generic", "kind", TEMPLATE_KINDS),
            "subject": clean_text(body.get("subject") or "", "subject", required=False, max_len=500),
            "body": clean_text(body.get("body"), "body", max_len=20000),
            "active": self.flag_value(body.get("active", True), "active"),
        }
        variables = self.validate_template_text(values["subject"], values["body"])
        try:
            with self.db.tx() as conn:
                template_id = conn.execute( """INSERT INTO plat_templates(org_id, key, name, kind, subject, body,
                       active, created_by) VALUES(?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], values["key"], values["name"], values["kind"], values["subject"], values["body"], values["active"],
                     ctx["user_id"])).lastrowid
                self.record(conn, ctx, "template.created", "template", template_id, "Document template created", {"key": key, "variables": variables})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a template with that key already exists")
        return self.template_present( self.get_row("plat_templates", ctx["org_id"], template_id, "template"))

    def update_template(self, ctx, template_id, body):
        self.require(ctx, "manager", "write"); row = self.get_row("plat_templates", ctx["org_id"], template_id, "template")
        self.check_version(row, body); updates = {}
        if "name" in body: updates["name"] = clean_text(body.get("name"), "name", max_len=200)
        if "kind" in body: updates["kind"] = self.enum(body.get("kind"), "kind", TEMPLATE_KINDS)
        if "subject" in body: updates["subject"] = clean_text(body.get("subject") or "", "subject", required=False, max_len=500)
        if "body" in body: updates["body"] = clean_text(body.get("body"), "body", max_len=20000)
        if "active" in body: updates["active"] = self.flag_value(body.get("active"), "active")
        if not updates: raise ApiError(422, "nothing to update")
        merged = dict(row); merged.update(updates); variables = self.validate_template_text(merged["subject"], merged["body"])
        with self.db.tx() as conn:
            assignments = ", ".join(key + " = ?" for key in updates)
            cursor = conn.execute( "UPDATE plat_templates SET %s, version = version + 1, updated_at = ? "
                "WHERE org_id = ? AND id = ? AND version = ?" % assignments,
                list(updates.values()) + [iso(now()), ctx["org_id"], template_id, row["version"]])
            if not cursor.rowcount: raise ApiError(409, "record changed since you loaded it")
            self.record(conn, ctx, "template.updated", "template", template_id, "Document template updated",
                        {"fields": sorted(updates), "variables": variables})
        return self.template_present( self.get_row("plat_templates", ctx["org_id"], template_id, "template"))

    def delete_template(self, ctx, template_id):
        self.require(ctx, "manager", "write"); row = self.get_row("plat_templates", ctx["org_id"], template_id, "template")
        with self.db.tx() as conn:
            used = conn.execute( "SELECT COUNT(*) AS c FROM plat_documents WHERE template_id = ?", (template_id,)).fetchone()["c"]
            if used:
                conn.execute( "UPDATE plat_templates SET active = 0, version = version + 1, " "updated_at = ? WHERE org_id = ? AND id = ?",
                    (iso(now()), ctx["org_id"], template_id))
                outcome = {"deactivated": True, "id": template_id, "reason": "template is used by issued documents"}
            else:
                conn.execute("DELETE FROM plat_templates WHERE org_id = ? AND id = ?", (ctx["org_id"], template_id))
                outcome = {"deleted": True, "id": template_id}
            self.record(conn, ctx, "template.deleted", "template", template_id, "Document template removed", {"key": row["key"]})
        return outcome

    def validate_template(self, ctx, body):
        self.require(ctx, "staff", "write"); subject = clean_text(body.get("subject") or "", "subject", required=False, max_len=500)
        text = clean_text(body.get("body"), "body", max_len=20000); variables = self.validate_template_text(subject, text)
        supplied = self.scalar_variables(body.get("variables")); missing = [name for name in self.template_required_variables(subject, text) if name not in supplied]; preview = None
        if not missing: preview = {"subject": self.render_text(subject, supplied), "body": self.render_text(text, supplied)}
        return {"valid": True, "variables": variables, "missing": missing, "preview": preview}

    def document_context(self, ctx, kind, entity_type, entity_id, supplied):
        org = self.db.one("SELECT * FROM orgs WHERE id = ?", (ctx["org_id"],)); settings = self.settings_map(ctx["org_id"])
        prefix_key = {"invoice": "invoice_prefix", "delivery": "delivery_prefix", "purchase": "purchase_prefix"}.get(kind, "invoice_prefix")
        values = { "organisation_name": org["name"], "organisation_currency": org["currency"], "currency": org["currency"],
            "currency_symbol": settings.get("currency_symbol") or org["currency"],
            "company_address": settings.get("company_address") or "",
            "company_phone": settings.get("company_phone") or "",
            "company_email": settings.get("company_email") or "",
            "tax_label": settings.get("tax_label") or "Tax",
            "document_footer": settings.get("document_footer") or "",
            "terms_text": settings.get("terms_text") or "",
            "issued_date": date.today().isoformat(),
            "issued_by": ctx.get("name", ""),
            "document_number": str(settings.get(prefix_key) or "DOC")
                               + format(entity_id or 0, "06d"),
        }
        if entity_type == "sales_order" and entity_id:
            order = self.get_row("sales_orders", ctx["org_id"], entity_id, "sales order"); customer = None
            if order["customer_id"]:
                customer = self.db.one( "SELECT * FROM customers WHERE org_id = ? AND id = ?", (ctx["org_id"], order["customer_id"]))
            warehouse = self.db.one( "SELECT * FROM warehouses WHERE org_id = ? AND id = ?", (ctx["org_id"], order["warehouse_id"]))
            lines = self.db.query( """SELECT l.*, p.sku, p.name FROM sales_lines l JOIN products p ON p.id = l.product_id
                   WHERE l.org_id = ? AND l.sales_order_id = ? ORDER BY l.id""",
                (ctx["org_id"], entity_id))
            values.update({ "order_id": order["id"], "order_status": order["status"],
                "customer_name": customer["name"] if customer else "Walk in customer",
                "customer_email": customer["email"] if customer else "",
                "customer_address": customer["address"] if customer else "",
                "warehouse_name": warehouse["name"] if warehouse else "",
                "subtotal_cents": order["subtotal_cents"],
                "discount_cents": order["discount_cents"],
                "tax_cents": order["tax_cents"],
                "total_cents": order["total_cents"],
                "paid_cents": order["paid_cents"],
                "balance_cents": order["total_cents"] - order["paid_cents"],
                "lines_text": "\n".join( "%s %s x %s = %s" % (line["sku"], line["name"], line["qty"], self.format_money(line["line_total_cents"]))
                    for line in lines),
                "line_count": len(lines),
            })
        elif entity_type == "purchase_order" and entity_id:
            order = self.get_row("purchase_orders", ctx["org_id"], entity_id, "purchase order")
            supplier = self.db.one( "SELECT * FROM suppliers WHERE org_id = ? AND id = ?", (ctx["org_id"], order["supplier_id"]))
            warehouse = self.db.one( "SELECT * FROM warehouses WHERE org_id = ? AND id = ?", (ctx["org_id"], order["warehouse_id"]))
            lines = self.db.query( """SELECT l.*, p.sku, p.name FROM purchase_lines l JOIN products p ON p.id = l.product_id
                   WHERE l.org_id = ? AND l.purchase_order_id = ? ORDER BY l.id""",
                (ctx["org_id"], entity_id))
            values.update({ "order_id": order["id"], "order_status": order["status"], "supplier_name": supplier["name"] if supplier else "",
                "supplier_email": supplier["email"] if supplier else "",
                "supplier_address": supplier["address"] if supplier else "",
                "warehouse_name": warehouse["name"] if warehouse else "",
                "expected_date": order["expected_date"] or "",
                "subtotal_cents": order["subtotal_cents"],
                "tax_cents": order["tax_cents"],
                "total_cents": order["total_cents"],
                "lines_text": "\n".join( "%s %s x %s at %s" % (line["sku"], line["name"], line["qty_ordered"],
                                           self.format_money(line["unit_cost_cents"]))
                    for line in lines),
                "line_count": len(lines),
            })
        elif entity_type in ENTITY_TABLES and entity_id:
            row = self.get_row(ENTITY_TABLES[entity_type], ctx["org_id"], entity_id, entity_type.replace("_", " "))
            for key, value in row.items():
                if key not in ("org_id",) and isinstance(value, (str, int, float)) or value is None:
                    values[entity_type + "_" + key] = value
            if row.get("name"): values["name"] = row["name"]
        values.update(supplied); return values

    def render_template(self, ctx, template_id, body):
        self.require(ctx, "staff", "write"); template = self.get_row("plat_templates", ctx["org_id"], template_id, "template")
        if not template["active"]: raise ApiError(409, "template is not active")
        entity_type = body.get("entity_type") or ""
        if entity_type: entity_type = self.enum(entity_type, "entity_type", ENTITY_TYPES)
        entity_id = self.optional_int(body, "entity_id", 1); supplied = self.scalar_variables(body.get("variables"))
        values = self.document_context(ctx, template["kind"], entity_type, entity_id, supplied)
        return {"template_id": template_id, "kind": template["kind"], "subject": self.render_text(template["subject"], values),
                "body": self.render_text(template["body"], values),
                "variables": values}

    def create_document(self, ctx, body):
        self.require(ctx, "staff", "write"); template_id = self.optional_int(body, "template_id", 1); template_key = body.get("template_key")
        if template_key and not template_id:
            row = self.db.one( "SELECT id FROM plat_templates WHERE org_id = ? AND key = ?",
                (ctx["org_id"], clean_text(template_key, "template_key", max_len=80).lower()))
            if not row: raise ApiError(404, "template not found")
            template_id = row["id"]
        if not template_id: raise ApiError(422, "template_id or template_key is required")
        template = self.get_row("plat_templates", ctx["org_id"], template_id, "template")
        if not template["active"]: raise ApiError(409, "template is not active")
        kind = self.enum(body.get("kind") or template["kind"], "kind", TEMPLATE_KINDS); entity_type = body.get("entity_type") or ""
        if kind in ("invoice", "delivery") and not entity_type: entity_type = "sales_order"
        if kind == "purchase" and not entity_type: entity_type = "purchase_order"
        if entity_type: entity_type = self.enum(entity_type, "entity_type", ENTITY_TYPES)
        entity_id = self.optional_int(body, "entity_id", 1)
        if kind in ("invoice", "delivery", "purchase") and not entity_id: raise ApiError(422, "entity_id is required for this document kind")
        supplied = self.scalar_variables(body.get("variables")); values = self.document_context(ctx, kind, entity_type, entity_id, supplied)
        subject = self.render_text(template["subject"], values); rendered = self.render_text(template["body"], values)
        title = clean_text(body.get("title") or subject or template["name"], "title", max_len=300)
        checksum = hashlib.sha256((subject + "\n" + rendered).encode()).hexdigest()
        with self.db.tx() as conn:
            self.check_entity_exists(conn, ctx["org_id"], entity_type or "generic", entity_id)
            document_id = conn.execute( """INSERT INTO plat_documents(org_id, template_id, kind, entity_type,
                   entity_id, title, rendered_subject, rendered_body, variables_json,
                   checksum, created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], template_id, kind, entity_type, entity_id, title, subject, rendered, self.dumps(values), checksum,
                 ctx["user_id"])).lastrowid
            self.record(conn, ctx, "document.created", "document", document_id, "Document created: " + title,
                        {"kind": kind, "entity_type": entity_type, "entity_id": entity_id, "checksum": checksum})
        return self.present( self.get_row("plat_documents", ctx["org_id"], document_id, "document"), ("variables_json",))

    def list_documents(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        kind = self.qval(query, "kind", "")
        if kind: where.append("kind = ?"); params.append(self.enum(kind, "kind", TEMPLATE_KINDS))
        entity_type = self.qval(query, "entity_type", "")
        if entity_type: where.append("entity_type = ?"); params.append(self.enum(entity_type, "entity_type", ENTITY_TYPES))
        entity_id = self.qval(query, "entity_id", "")
        if entity_id:
            try:
                params.append(int(entity_id))
            except ValueError:
                raise ApiError(422, "entity_id must be a number")
            where.append("entity_id = ?")
        return self.list_rows(ctx, query, "plat_documents", where, params, ("variables_json",))

    def void_document(self, ctx, document_id, body):
        self.require(ctx, "manager", "write"); document = self.get_row("plat_documents", ctx["org_id"], document_id, "document")
        if document["status"] == "void": raise ApiError(409, "document is already void")
        reason = clean_text(body.get("reason") or "", "reason", required=False, max_len=500)
        with self.db.tx() as conn:
            conn.execute( "UPDATE plat_documents SET status = 'void' WHERE org_id = ? AND id = ?", (ctx["org_id"], document_id))
            self.record(conn, ctx, "document.voided", "document", document_id, "Document voided: " + document["title"], {"reason": reason})
        return self.present( self.get_row("plat_documents", ctx["org_id"], document_id, "document"), ("variables_json",))

    # ---------- import jobs with staging, mapping and rollback ----------

    def import_kind(self, value):
        kind = self.enum(value, "kind", tuple(IMPORT_SPECS)); return "opening_balances" if kind == "stock" else kind

    def import_mapping(self, kind, mapping, headers):
        spec = IMPORT_SPECS[kind]
        if mapping is None: mapping = {}
        if not isinstance(mapping, dict): raise ApiError(422, "mapping must be an object")
        cleaned = {}
        for target in spec:
            if target not in mapping and not spec[target][1] and headers and target not in headers: continue
            source = mapping.get(target, target)
            if source is None or source == "":
                if spec[target][1]: raise ApiError(422, "mapping for " + target + " is required")
                continue
            source = clean_text(source, "mapping source", max_len=120)
            if headers and source not in headers: raise ApiError(422, "mapped column " + source + " was not found in the file")
            cleaned[target] = source
        unknown = set(mapping) - set(spec)
        if unknown: raise ApiError(422, "unknown import field " + sorted(unknown)[0])
        return cleaned

    def import_source_rows(self, body):
        rows = body.get("rows"); csv_text = body.get("csv")
        if rows is not None and csv_text: raise ApiError(422, "send either rows or csv, not both")
        if csv_text is not None:
            text = clean_text(csv_text, "csv", max_len=900000); reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames: raise ApiError(422, "csv needs a header row")
            headers = [clean_text(name, "column name", max_len=120) for name in reader.fieldnames]
            if len(headers) != len(set(headers)): raise ApiError(422, "csv column names must be unique")
            parsed = []
            for raw in reader:
                if raw is None or all(value in (None, "") for value in raw.values()): continue
                parsed.append({headers[index]: (raw.get(reader.fieldnames[index]) or "") for index in range(len(headers))})
            return headers, parsed
        if not isinstance(rows, list) or not rows: raise ApiError(422, "rows or csv is required")
        headers = []; parsed = []
        for row in rows:
            if not isinstance(row, dict): raise ApiError(422, "each import row must be an object")
            clean_row = {}
            for key, value in row.items():
                key = clean_text(key, "column name", max_len=120)
                if key not in headers:
                    headers.append(key)
                if isinstance(value, (dict, list)): raise ApiError(422, "import values must be simple values")
                clean_row[key] = value
            parsed.append(clean_row)
        return headers, parsed

    def validate_import_row(self, conn, org_id, kind, mapped, seen_keys):
        spec = IMPORT_SPECS[kind]; errors = []; warnings = []; values = {}
        for field, (field_kind, required) in spec.items():
            raw = mapped.get(field)
            if raw is None or (isinstance(raw, str) and raw.strip() == ""):
                if required:
                    errors.append(field + " is required")
                values[field] = "" if field_kind in ("text", "email", "date") else None; continue
            if field_kind in ("int", "positive_int"):
                try:
                    if isinstance(raw, bool): raise ValueError
                    number = int(str(raw).strip()) if isinstance(raw, str) else raw
                    if not isinstance(number, int): raise ValueError
                except (TypeError, ValueError):
                    errors.append(field + " must be a whole number")
                    values[field] = None; continue
                if field_kind == "positive_int" and number <= 0:
                    errors.append(field + " must be above zero")
                if field_kind == "int" and number < 0:
                    errors.append(field + " cannot be below zero")
                values[field] = number
            elif field_kind == "date":
                try:
                    values[field] = date.fromisoformat(str(raw).strip()).isoformat()
                except ValueError:
                    errors.append(field + " must be a valid date")
                    values[field] = ""
            elif field_kind == "email":
                email = str(raw).strip().lower()
                if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                    errors.append(field + " is not a valid email")
                values[field] = email
            else:
                text = str(raw).strip()
                if len(text) > 500:
                    errors.append(field + " is too long")
                values[field] = text
        if kind in ("customers", "suppliers"):
            table = kind; identity = (values.get("email") or values.get("name") or "").lower()
            if identity:
                if identity in seen_keys:
                    errors.append("duplicate row in this file for " + identity)
                seen_keys.add(identity)
            if not errors:
                existing = None
                if values.get("email"):
                    existing = conn.execute( "SELECT id FROM %s WHERE org_id = ? AND lower(email) = ?" % table, (org_id, values["email"])).fetchone()
                if not existing and values.get("name"):
                    existing = conn.execute( "SELECT id FROM %s WHERE org_id = ? AND lower(name) = ?" % table,
                        (org_id, values["name"].lower())).fetchone()
                if existing:
                    warnings.append("record already exists and will be skipped"); values["existing_id"] = existing["id"]
        elif kind == "products":
            sku = (values.get("sku") or "").lower()
            if sku:
                if sku in seen_keys:
                    errors.append("duplicate sku in this file")
                seen_keys.add(sku)
            if not errors and conn.execute( "SELECT id FROM products WHERE org_id = ? AND lower(sku) = ?", (org_id, sku)).fetchone():
                warnings.append("product already exists and will be skipped")
        elif kind == "opening_balances":
            identity = "|".join(((values.get("sku") or "").lower(), (values.get("warehouse_code") or "").lower(),
                                (values.get("lot") or "OPENING").lower()))
            if identity in seen_keys: warnings.append("same sku warehouse and lot appears more than once")
            seen_keys.add(identity)
            if values.get("sku"):
                product = conn.execute( "SELECT * FROM products WHERE org_id = ? AND lower(sku) = ?", (org_id, values["sku"].lower())).fetchone()
                if not product:
                    errors.append("sku was not found")
                else:
                    values["product_id"] = product["id"]
                    if values.get("cost_cents") is None: values["cost_cents"] = product["cost_cents"]
                    if product["track_expiry"] and not values.get("expiry_date"):
                        errors.append("expiry_date is required for this product")
            if values.get("warehouse_code"):
                warehouse = conn.execute( "SELECT * FROM warehouses WHERE org_id = ? AND lower(code) = ?",
                    (org_id, values["warehouse_code"].lower())).fetchone()
                if not warehouse:
                    errors.append("warehouse_code was not found")
                elif not warehouse["active"]:
                    errors.append("warehouse is not active")
                else:
                    values["warehouse_id"] = warehouse["id"]
            if not values.get("lot"): values["lot"] = "OPENING"
        status = "error" if errors else ("warning" if warnings else "valid"); return values, status, errors, warnings

    def revalidate_import(self, conn, org_id, job):
        mapping = self.loads(job["mapping_json"], {})
        rows = [dict(r) for r in conn.execute( "SELECT * FROM plat_import_rows WHERE job_id = ? ORDER BY row_number", (job["id"],)).fetchall()]
        seen = set(); counts = {"valid": 0, "warning": 0, "error": 0}
        for row in rows:
            raw = self.loads(row["raw_json"], {}); mapped = {target: raw.get(source) for target, source in mapping.items()}
            values, status, errors, warnings = self.validate_import_row( conn, org_id, job["kind"], mapped, seen); counts[status] += 1
            conn.execute( """UPDATE plat_import_rows SET mapped_json = ?, status = ?, errors_json = ?, warnings_json = ? WHERE id = ?""",
                (self.dumps(values), status, self.dumps(errors), self.dumps(warnings), row["id"]))
        conn.execute( """UPDATE plat_import_jobs SET status = 'validated', total_rows = ?,
               valid_rows = ?, warning_rows = ?, error_rows = ?, updated_at = ?
               WHERE id = ?""",
            (len(rows), counts["valid"], counts["warning"], counts["error"], iso(now()), job["id"]))
        return counts

    def import_detail(self, org_id, job_id, include_rows=True):
        job = self.present(self.get_row("plat_import_jobs", org_id, job_id, "import job"), ("mapping_json",))
        if include_rows:
            rows = self.db.query( """SELECT * FROM plat_import_rows WHERE org_id = ? AND job_id = ?
                   ORDER BY row_number LIMIT ?""", (org_id, job_id, MAX_ROWS))
            job["rows"] = self.present_many( rows, ("raw_json", "mapped_json", "errors_json", "warnings_json"))
        return job

    def create_import(self, ctx, body):
        self.require(ctx, "manager", "write"); kind = self.import_kind(body.get("kind"))
        filename = clean_text(body.get("filename") or "", "filename", required=False, max_len=300)
        headers, rows = self.import_source_rows(body)
        if len(rows) > MAX_ROWS: raise ApiError(422, "import is limited to " + str(MAX_ROWS) + " rows")
        mapping = self.import_mapping(kind, body.get("mapping"), headers)
        with self.db.tx() as conn:
            job_id = conn.execute( """INSERT INTO plat_import_jobs(org_id, kind, filename, status,
                   mapping_json, total_rows, created_by) VALUES(?,?,?,?,?,?,?)""",
                (ctx["org_id"], kind, filename, "staged", self.dumps(mapping), len(rows), ctx["user_id"])).lastrowid
            for index, raw in enumerate(rows, start=1):
                conn.execute( """INSERT INTO plat_import_rows(org_id, job_id, row_number, raw_json) VALUES(?,?,?,?)""",
                    (ctx["org_id"], job_id, index, self.dumps(raw)))
            job = dict(conn.execute("SELECT * FROM plat_import_jobs WHERE id = ?", (job_id,)).fetchone())
            counts = self.revalidate_import(conn, ctx["org_id"], job)
            self.record(conn, ctx, "import.staged", "import_job", job_id, "Import staged for review",
                        {"kind": kind, "rows": len(rows), "counts": counts})
        return self.import_detail(ctx["org_id"], job_id)

    def list_imports(self, ctx, query):
        self.require(ctx, "manager", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        kind = self.qval(query, "kind", "")
        if kind: where.append("kind = ?"); params.append(self.import_kind(kind))
        status = self.qval(query, "status", "")
        if status:
            where.append("status = ?")
            params.append(self.enum(status, "status", ("staged", "validated", "committed", "partial", "rolled_back", "failed")))
        return self.list_rows(ctx, query, "plat_import_jobs", where, params, ("mapping_json",))

    def update_import_mapping(self, ctx, job_id, body):
        self.require(ctx, "manager", "write"); job = self.get_row("plat_import_jobs", ctx["org_id"], job_id, "import job")
        if job["status"] not in ("staged", "validated"): raise ApiError(409, "mapping cannot change after commit")
        headers = []
        for row in self.db.query( "SELECT raw_json FROM plat_import_rows WHERE job_id = ? LIMIT 50", (job_id,)):
            for key in self.loads(row["raw_json"], {}):
                if key not in headers:
                    headers.append(key)
        mapping = self.import_mapping(job["kind"], body.get("mapping"), headers)
        with self.db.tx() as conn:
            conn.execute( "UPDATE plat_import_jobs SET mapping_json = ?, version = version + 1, "
                "updated_at = ? WHERE id = ?", (self.dumps(mapping), iso(now()), job_id))
            fresh = dict(conn.execute("SELECT * FROM plat_import_jobs WHERE id = ?", (job_id,)).fetchone())
            counts = self.revalidate_import(conn, ctx["org_id"], fresh)
            self.record(conn, ctx, "import.mapping_updated", "import_job", job_id, "Import mapping updated", {"counts": counts})
        return self.import_detail(ctx["org_id"], job_id)

    def validate_import(self, ctx, job_id):
        self.require(ctx, "manager", "write"); job = self.get_row("plat_import_jobs", ctx["org_id"], job_id, "import job")
        if job["status"] not in ("staged", "validated"): raise ApiError(409, "import cannot be validated after commit")
        with self.db.tx() as conn:
            counts = self.revalidate_import(conn, ctx["org_id"], job)
            self.record(conn, ctx, "import.validated", "import_job", job_id, "Import validated", {"counts": counts})
        return self.import_detail(ctx["org_id"], job_id)

    def commit_import(self, ctx, job_id, body):
        self.require(ctx, "manager", "write"); all_or_nothing = self.flag_value(body.get("all_or_nothing", False), "all_or_nothing")
        with self.db.tx() as conn:
            job = self.get_row_conn(conn, "plat_import_jobs", ctx["org_id"], job_id, "import job")
            if job["status"] not in ("staged", "validated"): raise ApiError(409, "import has already been committed or closed")
            counts = self.revalidate_import(conn, ctx["org_id"], job)
            if all_or_nothing and counts["error"]: raise ApiError(422, "import has rows with errors")
            rows = [dict(r) for r in conn.execute( "SELECT * FROM plat_import_rows WHERE job_id = ? ORDER BY row_number", (job_id,)).fetchall()]
            committed = 0; skipped = 0
            for row in rows:
                values = self.loads(row["mapped_json"], {})
                if row["status"] == "error": skipped += 1; continue
                if job["kind"] in ("customers", "suppliers"):
                    if values.get("existing_id"):
                        conn.execute( "UPDATE plat_import_rows SET status = 'skipped', " "created_entity_id = ? WHERE id = ?",
                            (values["existing_id"], row["id"]))
                        skipped += 1; continue
                    entity_id = conn.execute( "INSERT INTO %s(org_id, name, email, phone, address, tax_id, active) "
                        "VALUES(?,?,?,?,?,?,1)" % job["kind"],
                        (ctx["org_id"], values["name"], values.get("email") or "", values.get("phone") or "", values.get("address") or "",
                         values.get("tax_id") or "")).lastrowid
                    conn.execute( "UPDATE plat_import_rows SET status = 'committed', " "created_entity_id = ? WHERE id = ?", (entity_id, row["id"]))
                    committed += 1
                elif job["kind"] == "products":
                    if row["status"] == "warning":
                        conn.execute( "UPDATE plat_import_rows SET status = 'skipped' WHERE id = ?", (row["id"],)); skipped += 1; continue
                    entity_id = conn.execute( """INSERT INTO products(org_id, sku, barcode, name, category, unit,
                           cost_cents, price_cents, reorder_level, active)
                           VALUES(?,?,?,?,?,?,?,?,?,1)""",
                        (ctx["org_id"], values["sku"], values.get("barcode") or "", values["name"], values.get("category") or "",
                         values.get("unit") or "unit", values.get("cost_cents") or 0,
                         values.get("price_cents") or 0,
                         values.get("reorder_level") or 0)).lastrowid
                    conn.execute( "UPDATE plat_import_rows SET status = 'committed', " "created_entity_id = ? WHERE id = ?", (entity_id, row["id"]))
                    committed += 1
                elif job["kind"] == "opening_balances":
                    batch = conn.execute( """SELECT * FROM batches WHERE org_id = ? AND product_id = ? AND warehouse_id = ? AND lot = ?""",
                        (ctx["org_id"], values["product_id"], values["warehouse_id"], values["lot"])).fetchone()
                    if batch:
                        batch_id = batch["id"]
                    else:
                        batch_id = conn.execute( """INSERT INTO batches(org_id, product_id, warehouse_id, lot,
                               expiry_date, cost_cents) VALUES(?,?,?,?,?,?)""",
                            (ctx["org_id"], values["product_id"], values["warehouse_id"], values["lot"], values.get("expiry_date") or None,
                             values.get("cost_cents") or 0)).lastrowid
                    conn.execute( """INSERT INTO movements(org_id, product_id, warehouse_id, batch_id, delta, reason, ref_type, ref_id, user_id, note)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], values["product_id"], values["warehouse_id"], batch_id, values["qty"], "opening_balance", "import_job",
                         job_id, ctx["user_id"], "Opening balance import"))
                    conn.execute( "UPDATE plat_import_rows SET status = 'committed', " "created_entity_id = ?, created_batch_id = ? WHERE id = ?",
                        (values["product_id"], batch_id, row["id"]))
                    committed += 1
            status = "committed" if skipped == 0 else "partial"
            if committed == 0 and counts["error"]: status = "partial"
            conn.execute( """UPDATE plat_import_jobs SET status = ?, committed_rows = ?,
                   committed_at = ?, version = version + 1, updated_at = ? WHERE id = ?""",
                (status, committed, iso(now()), iso(now()), job_id))
            self.notify(conn, ctx["org_id"], ctx["user_id"], "import", "Import finished with " + str(committed) + " rows committed",
                        "", "import_job", job_id)
            self.record(conn, ctx, "import.committed", "import_job", job_id, "Import committed",
                        {"kind": job["kind"], "committed": committed, "skipped": skipped})
        result = self.import_detail(ctx["org_id"], job_id); result["committed_now"] = committed; result["skipped_now"] = skipped; return result

    def rollback_import(self, ctx, job_id):
        self.require(ctx, "manager", "write")
        with self.db.tx() as conn:
            job = self.get_row_conn(conn, "plat_import_jobs", ctx["org_id"], job_id, "import job")
            if job["status"] not in ("committed", "partial"): raise ApiError(409, "only a committed import can be rolled back")
            rows = [dict(r) for r in conn.execute( """SELECT * FROM plat_import_rows WHERE job_id = ?
                   AND status = 'committed' ORDER BY row_number DESC""",
                (job_id,)).fetchall()]
            if job["kind"] == "opening_balances":
                needed = {}
                for row in rows:
                    values = self.loads(row["mapped_json"], {})
                    needed[row["created_batch_id"]] = needed.get(row["created_batch_id"], 0) + values["qty"]
                for batch_id, qty in needed.items():
                    balance = conn.execute( """SELECT COALESCE(SUM(delta), 0) AS on_hand, COALESCE((SELECT SUM(qty) FROM reservations
                                     WHERE batch_id = ? AND status = 'active'), 0) AS reserved
                           FROM movements WHERE batch_id = ?""",
                        (batch_id, batch_id)).fetchone()
                    if balance["on_hand"] - balance["reserved"] < qty:
                        raise ApiError( 409, "rollback is blocked because imported stock " "has already been used or reserved")
            rolled = 0
            for row in rows:
                values = self.loads(row["mapped_json"], {})
                if job["kind"] in ("customers", "suppliers", "products"):
                    table = job["kind"]
                    conn.execute( "UPDATE %s SET active = 0, version = version + 1 " "WHERE org_id = ? AND id = ?" % table,
                        (ctx["org_id"], row["created_entity_id"]))
                elif job["kind"] == "opening_balances":
                    conn.execute( """INSERT INTO movements(org_id, product_id, warehouse_id, batch_id, delta, reason, ref_type, ref_id, user_id, note)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], values["product_id"], values["warehouse_id"], row["created_batch_id"], -values["qty"], "import_rollback",
                         "import_job", job_id, ctx["user_id"],
                         "Opening balance import rollback"))
                conn.execute( "UPDATE plat_import_rows SET status = 'rolled_back' WHERE id = ?", (row["id"],)); rolled += 1
            conn.execute( """UPDATE plat_import_jobs SET status = 'rolled_back', rolled_back_at = ?,
                   version = version + 1, updated_at = ? WHERE id = ?""",
                (iso(now()), iso(now()), job_id))
            self.record(conn, ctx, "import.rolled_back", "import_job", job_id, "Import rolled back", {"kind": job["kind"], "rows": rolled})
        result = self.import_detail(ctx["org_id"], job_id); result["rolled_back_rows"] = rolled; return result

    def delete_import(self, ctx, job_id):
        self.require(ctx, "manager", "write"); job = self.get_row("plat_import_jobs", ctx["org_id"], job_id, "import job")
        if job["status"] not in ("staged", "validated", "rolled_back"): raise ApiError(409, "committed imports must be rolled back before deletion")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM plat_import_jobs WHERE org_id = ? AND id = ?", (ctx["org_id"], job_id))
            self.record(conn, ctx, "import.deleted", "import_job", job_id, "Import job deleted", {"kind": job["kind"]})
        return {"deleted": True, "id": job_id}

    # ---------- export jobs ----------

    def csv_safe(self, value):
        if value is None: return ""
        text = str(value)
        if text[:1] in ("=", "+", "-", "@", "\t", "\r"): return "'" + text
        return text

    def rows_to_csv(self, columns, rows):
        output = io.StringIO(); writer = csv.writer(output); writer.writerow(columns)
        for row in rows: writer.writerow([self.csv_safe(row.get(column)) for column in columns])
        return output.getvalue()

    def export_rows(self, ctx, kind, filters):
        if kind == "stock":
            rows = self.db.query( """SELECT p.sku, p.name, w.code AS warehouse_code, b.lot, b.expiry_date, COALESCE(SUM(m.delta), 0) AS on_hand,
                   COALESCE((SELECT SUM(qty) FROM reservations WHERE batch_id = b.id AND status = 'active'), 0) AS reserved,
                   b.cost_cents
                   FROM batches b
                   JOIN products p ON p.id = b.product_id
                   JOIN warehouses w ON w.id = b.warehouse_id
                   LEFT JOIN movements m ON m.batch_id = b.id
                   WHERE b.org_id = ? GROUP BY b.id ORDER BY p.sku, w.code, b.lot
                   LIMIT ?""", (ctx["org_id"], MAX_EXPORT_ROWS))
            for row in rows: row["available"] = row["on_hand"] - row["reserved"]; row["value_cents"] = row["on_hand"] * row["cost_cents"]
            columns = ("sku", "name", "warehouse_code", "lot", "expiry_date", "on_hand", "reserved", "available", "cost_cents", "value_cents")
            return columns, rows
        table, columns = EXPORT_SPECS[kind]
        where = ["org_id = ?"]; params = [ctx["org_id"]]
        allowed_filters = {"status", "active", "kind", "user_id", "customer_id", "supplier_id", "warehouse_id"}
        for key, value in (filters or {}).items():
            if key not in allowed_filters or key not in columns: raise ApiError(422, "export filter " + key + " is not allowed")
            if isinstance(value, (dict, list)): raise ApiError(422, "export filter values must be simple")
            where.append(key + " = ?"); params.append(value)
        rows = self.db.query( "SELECT %s FROM %s WHERE %s ORDER BY id LIMIT ?" % (", ".join(columns), table, " AND ".join(where)),
            params + [MAX_EXPORT_ROWS])
        return columns, rows

    def create_export(self, ctx, body):
        self.require(ctx, "manager", "write"); kind = self.enum(body.get("kind"), "kind", tuple(EXPORT_SPECS) + ("stock",))
        export_format = self.enum(body.get("format") or "csv", "format", ("csv", "json"))
        filters = self.json_value(body.get("filters") or {}, "filters", (dict,)); columns, rows = self.export_rows(ctx, kind, filters)
        if export_format == "csv":
            content = self.rows_to_csv(columns, rows)
        else:
            content = json.dumps({"kind": kind, "columns": list(columns), "rows": rows}, sort_keys=True, indent=2)
        checksum = hashlib.sha256(content.encode()).hexdigest(); expires_at = iso(now() + timedelta(days=7))
        with self.db.tx() as conn:
            export_id = conn.execute( """INSERT INTO plat_export_jobs(org_id, kind, format, status, filters_json,
                   row_count, content, checksum, created_by, expires_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], kind, export_format, "ready", self.dumps(filters),
                 len(rows), content, checksum, ctx["user_id"], expires_at)).lastrowid
            self.notify(conn, ctx["org_id"], ctx["user_id"], "export", "Export ready: " + kind, str(len(rows)) + " rows", "export_job", export_id)
            self.record(conn, ctx, "export.created", "export_job", export_id,
                        "Export created", {"kind": kind, "rows": len(rows), "format": export_format})
        result = self.present( self.get_row("plat_export_jobs", ctx["org_id"], export_id, "export job"), ("filters_json",))
        result.pop("content", None); return result

    def list_exports(self, ctx, query):
        self.require(ctx, "manager", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        kind = self.qval(query, "kind", "")
        if kind: where.append("kind = ?"); params.append(self.enum(kind, "kind", tuple(EXPORT_SPECS) + ("stock",)))
        limit, offset = self.pagination(query); clause = " AND ".join(where)
        total = self.db.one("SELECT COUNT(*) AS c FROM plat_export_jobs WHERE " + clause, params)["c"]
        rows = self.db.query( """SELECT id, org_id, kind, format, status, filters_json, row_count,
               checksum, created_by, expires_at, created_at FROM plat_export_jobs
               WHERE %s ORDER BY id DESC LIMIT ? OFFSET ?""" % clause,
            params + [limit, offset])
        return {"items": self.present_many(rows, ("filters_json",)), "total": total, "limit": limit, "offset": offset}

    def download_export(self, ctx, export_id):
        self.require(ctx, "manager", "read"); row = self.get_row("plat_export_jobs", ctx["org_id"], export_id, "export job")
        if row["status"] != "ready": raise ApiError(409, "export is no longer available")
        if row["expires_at"] and row["expires_at"] < iso(now()): raise ApiError(410, "export has expired")
        checksum = hashlib.sha256(row["content"].encode()).hexdigest()
        if checksum != row["checksum"]: raise ApiError(409, "export checksum does not match")
        return {"id": export_id, "kind": row["kind"], "format": row["format"], "filename": "stockvault_" + row["kind"] + "_" + str(export_id)
                            + "." + row["format"],
                "content_type": "text/csv" if row["format"] == "csv"
                                else "application/json",
                "content": row["content"], "checksum": checksum,
                "row_count": row["row_count"]}

    def purge_expired_exports(self, ctx):
        self.require(ctx, "admin", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( """UPDATE plat_export_jobs SET status = 'expired', content = ''
                   WHERE org_id = ? AND status = 'ready' AND expires_at < ?""",
                (ctx["org_id"], iso(now())))
            count = cursor.rowcount; self.record(conn, ctx, "export.purged", "export_job", None, "Expired exports purged", {"count": count})
        return {"purged": count}

    # ---------- backup manifest, verification and restore dry run ----------

    def existing_tables(self, conn):
        return {row[0] for row in conn.execute( "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}

    def table_manifest_entry(self, conn, org_id, table):
        columns = [row[1] for row in conn.execute( "PRAGMA table_info(%s)" % table).fetchall() if row[1] not in SENSITIVE_COLUMNS]
        if not columns: return {"rows": 0, "columns": [], "checksum": hashlib.sha256(b"").hexdigest()}
        has_org = "org_id" in [row[1] for row in conn.execute( "PRAGMA table_info(%s)" % table).fetchall()]
        order = "id" if "id" in columns else columns[0]
        if table == "orgs":
            sql = "SELECT %s FROM orgs WHERE id = ? ORDER BY id" % ", ".join(columns); params = (org_id,)
        elif has_org:
            sql = "SELECT %s FROM %s WHERE org_id = ? ORDER BY %s" % ( ", ".join(columns), table, order); params = (org_id,)
        elif table in ("users", "memberships"):
            if table == "users":
                sql = """SELECT %s FROM users WHERE id IN
                         (SELECT user_id FROM memberships WHERE org_id = ?)
                         ORDER BY id""" % ", ".join(columns)
            else:
                sql = "SELECT %s FROM memberships WHERE org_id = ? ORDER BY id" % ", ".join(columns)
            params = (org_id,)
        else:
            return None
        digest = hashlib.sha256(); count = 0
        for row in conn.execute(sql, params):
            record = {columns[index]: row[index] for index in range(len(columns))}
            digest.update(json.dumps(record, sort_keys=True, default=str).encode()); digest.update(b"\n"); count += 1
        return {"rows": count, "columns": columns, "checksum": digest.hexdigest()}

    def build_manifest(self, conn, org_id):
        existing = self.existing_tables(conn); tables = {}; total_rows = 0
        for table in BACKUP_TABLES:
            if table not in existing: continue
            entry = self.table_manifest_entry(conn, org_id, table)
            if entry is None: continue
            tables[table] = entry; total_rows += entry["rows"]
        manifest = { "version": 1, "organisation_id": org_id, "created_at": iso(now()), "scope": "business data for one organisation",
            "excludes": ["sessions", "api tokens", "password hashes", "webhook secrets", "audit log", "activity feed", "notifications", "api usage"],
            "tables": tables,
            "table_count": len(tables),
            "row_count": total_rows,
        }
        manifest["checksum"] = self.manifest_checksum(manifest); return manifest

    def manifest_checksum(self, manifest):
        copy = {key: value for key, value in manifest.items() if key != "checksum"}
        return hashlib.sha256( json.dumps(copy, sort_keys=True, default=str).encode()).hexdigest()

    def create_backup(self, ctx, body):
        self.require(ctx, "admin", "write"); name = clean_text(body.get("name") or "Backup " + iso(now()), "name", max_len=200)
        with self.db.tx() as conn:
            manifest = self.build_manifest(conn, ctx["org_id"])
            backup_id = conn.execute( """INSERT INTO plat_backups(org_id, name, status, manifest_json, checksum,
                   table_count, row_count, created_by) VALUES(?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], name, "ready", self.dumps(manifest), manifest["checksum"], manifest["table_count"], manifest["row_count"],
                 ctx["user_id"])).lastrowid
            self.notify(conn, ctx["org_id"], ctx["user_id"], "backup", "Backup manifest created: " + name,
                        str(manifest["row_count"]) + " rows across "
                        + str(manifest["table_count"]) + " tables",
                        "backup", backup_id)
            self.record(conn, ctx, "backup.created", "backup", backup_id, "Backup manifest created",
                        {"name": name, "checksum": manifest["checksum"], "rows": manifest["row_count"]})
        return self.backup_detail(ctx["org_id"], backup_id)

    def backup_detail(self, org_id, backup_id):
        return self.present( self.get_row("plat_backups", org_id, backup_id, "backup"), ("manifest_json",))

    def list_backups(self, ctx, query):
        self.require(ctx, "admin", "read"); limit, offset = self.pagination(query)
        total = self.db.one( "SELECT COUNT(*) AS c FROM plat_backups WHERE org_id = ?", (ctx["org_id"],))["c"]
        rows = self.db.query( """SELECT id, org_id, name, status, checksum, table_count, row_count,
               created_by, verified_at, created_at FROM plat_backups
               WHERE org_id = ? ORDER BY id DESC LIMIT ? OFFSET ?""",
            (ctx["org_id"], limit, offset))
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def compare_manifest(self, conn, org_id, manifest):
        current = self.build_manifest(conn, org_id); drift = []; matched = []
        for table, entry in sorted((manifest.get("tables") or {}).items()):
            now_entry = current["tables"].get(table)
            if not now_entry:
                drift.append({"table": table, "issue": "table is missing now", "manifest_rows": entry.get("rows"), "current_rows": 0})
            elif now_entry["checksum"] != entry.get("checksum") or now_entry["rows"] != entry.get("rows"):
                drift.append({"table": table, "issue": "content changed", "manifest_rows": entry.get("rows"), "current_rows": now_entry["rows"]})
            else:
                matched.append(table)
        extra = sorted(set(current["tables"]) - set(manifest.get("tables") or {}))
        return {"matched_tables": matched, "drift": drift, "extra_tables": extra, "current_row_count": current["row_count"]}

    def verify_backup(self, ctx, backup_id):
        self.require(ctx, "admin", "write"); backup = self.get_row("plat_backups", ctx["org_id"], backup_id, "backup")
        manifest = self.loads(backup["manifest_json"], {})
        integrity = self.manifest_checksum(manifest) == backup["checksum"] and manifest.get("checksum") == backup["checksum"]
        with self.db.tx() as conn:
            comparison = self.compare_manifest(conn, ctx["org_id"], manifest); valid = bool(integrity and not comparison["drift"])
            conn.execute( "UPDATE plat_backups SET verified_at = ?, status = ? WHERE id = ?",
                (iso(now()), "verified" if valid else "drifted", backup_id))
            self.record(conn, ctx, "backup.verified", "backup", backup_id, "Backup verification finished",
                        {"valid": valid, "drift_tables": len(comparison["drift"])})
        return {"backup_id": backup_id, "valid": valid, "manifest_integrity": integrity, **comparison}

    def verify_manifest(self, ctx, body):
        self.require(ctx, "admin", "write"); manifest = body.get("manifest")
        if not isinstance(manifest, dict) or not isinstance(manifest.get("tables"), dict):
            raise ApiError(422, "manifest with a tables object is required")
        if manifest.get("organisation_id") not in (None, ctx["org_id"]): raise ApiError(422, "manifest belongs to another organisation")
        expected = clean_text(body.get("checksum") or manifest.get("checksum") or "", "checksum", max_len=128)
        integrity = bool(expected) and self.manifest_checksum(manifest) == expected; conn = self.db.connect()
        comparison = self.compare_manifest(conn, ctx["org_id"], manifest)
        return {"valid": bool(integrity and not comparison["drift"]), "manifest_integrity": integrity, **comparison}

    def restore_dry_run(self, ctx, backup_id, body):
        self.require(ctx, "admin", "write"); backup = self.get_row("plat_backups", ctx["org_id"], backup_id, "backup")
        manifest = self.loads(backup["manifest_json"], {}); integrity = self.manifest_checksum(manifest) == backup["checksum"]
        with self.db.tx() as conn:
            comparison = self.compare_manifest(conn, ctx["org_id"], manifest); plan = []
            for table, entry in sorted((manifest.get("tables") or {}).items()):
                drift = [item for item in comparison["drift"] if item["table"] == table]
                plan.append({ "table": table, "manifest_rows": entry.get("rows", 0), "current_rows": drift[0]["current_rows"] if drift
                                    else entry.get("rows", 0),
                    "action": "replace rows for this organisation" if drift
                              else "no change needed",
                })
            warnings = [ "Dry run only. No business data was changed.", "Sessions, tokens, password hashes and webhook secrets are not restored.",
                "Audit history is never overwritten by a restore.",
            ]
            if not integrity: warnings.append("Manifest checksum failed. Restore would be refused.")
            if comparison["drift"]: warnings.append("Current data differs from the manifest in " + str(len(comparison["drift"])) + " tables.")
            self.record(conn, ctx, "backup.restore_dry_run", "backup", backup_id, "Backup restore dry run finished",
                        {"valid": integrity, "drift_tables": len(comparison["drift"])})
        return {"backup_id": backup_id, "dry_run": True, "would_restore": bool(integrity), "manifest_integrity": integrity,
                "plan": plan, "warnings": warnings, **comparison}

    # ---------- data quality rules, scans and issues ----------

    QUALITY_ENTITIES = { "products": ("sku", "barcode", "name", "category", "unit", "cost_cents", "price_cents", "reorder_level", "active"),
        "customers": ("name", "email", "phone", "address", "tax_id", "active"),
        "suppliers": ("name", "email", "phone", "address", "tax_id", "active"),
        "warehouses": ("name", "code", "address", "active"),
        "batches": ("lot", "expiry_date", "cost_cents"),
    }
    QUALITY_RULE_TYPES = ("required", "email", "duplicate", "minimum", "maximum", "not_expired", "pattern")

    def default_quality_rules(self):
        return [ ("product_barcode_missing", "Products should have a barcode", "products", "barcode", "required", {}, "warning"),
            ("product_category_missing", "Products should have a category", "products", "category", "required", {}, "info"),
            ("customer_email_missing", "Customers should have an email", "customers", "email", "required", {}, "warning"),
            ("customer_email_valid", "Customer emails should be valid", "customers", "email", "email", {}, "error"),
            ("supplier_email_missing", "Suppliers should have an email", "suppliers", "email", "required", {}, "warning"),
            ("supplier_email_valid", "Supplier emails should be valid", "suppliers", "email", "email", {}, "error"),
            ("customer_email_duplicate", "Customer emails should be unique", "customers", "email", "duplicate", {}, "warning"),
            ("batch_not_expired", "Batches should not be expired", "batches", "expiry_date", "not_expired", {}, "error"),
        ]

    def list_quality_rules(self, ctx, query):
        self.require(ctx, "viewer", "read")
        return self.list_rows(ctx, query, "plat_quality_rules", ["org_id = ?"], [ctx["org_id"]], ("params_json",), "entity_type, key")

    def validate_quality_rule(self, body, current=None):
        merged = dict(current or {})
        for key in ("key", "name", "entity_type", "field", "rule_type", "params", "severity", "active"):
            if key in body: merged[key] = body[key]
        key = clean_text(merged.get("key"), "key", max_len=80).lower()
        if not re.match(r"^[a-z][a-z0-9_]*$", key): raise ApiError(422, "key must start with a letter and use underscores")
        entity_type = self.enum(merged.get("entity_type"), "entity_type", tuple(self.QUALITY_ENTITIES))
        field = self.enum(merged.get("field"), "field", self.QUALITY_ENTITIES[entity_type])
        rule_type = self.enum(merged.get("rule_type"), "rule_type", self.QUALITY_RULE_TYPES); params = merged.get("params")
        if params is None and current: params = self.loads(current.get("params_json"), {})
        params = self.json_value(params or {}, "params", (dict,))
        if rule_type in ("minimum", "maximum"):
            clean_int(params.get("value"), "params value")
        if rule_type == "pattern":
            pattern = clean_text(params.get("pattern"), "params pattern", max_len=300)
            try:
                re.compile(pattern)
            except re.error:
                raise ApiError(422, "params pattern is not a valid expression")
        return { "key": key, "name": clean_text(merged.get("name"), "name", max_len=200), "entity_type": entity_type, "field": field,
            "rule_type": rule_type,
            "params": params,
            "severity": self.enum(merged.get("severity") or "warning", "severity", ("info", "warning", "error")),
            "active": self.flag_value(merged.get("active", True), "active"),
        }

    def create_quality_rule(self, ctx, body):
        self.require(ctx, "manager", "write"); values = self.validate_quality_rule(body)
        try:
            with self.db.tx() as conn:
                rule_id = conn.execute( """INSERT INTO plat_quality_rules(org_id, key, name, entity_type, field,
                       rule_type, params_json, severity, active, created_by)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], values["key"], values["name"], values["entity_type"],
                     values["field"], values["rule_type"], self.dumps(values["params"]),
                     values["severity"], values["active"], ctx["user_id"])).lastrowid
                self.record(conn, ctx, "quality_rule.created", "quality_rule", rule_id, "Data quality rule created", {"key": values["key"]})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a data quality rule with that key already exists")
        return self.present(self.get_row("plat_quality_rules", ctx["org_id"], rule_id, "data quality rule"), ("params_json",))

    def update_quality_rule(self, ctx, rule_id, body):
        self.require(ctx, "manager", "write"); row = self.get_row("plat_quality_rules", ctx["org_id"], rule_id, "data quality rule")
        values = self.validate_quality_rule(body, row)
        try:
            with self.db.tx() as conn:
                conn.execute( """UPDATE plat_quality_rules SET key = ?, name = ?, entity_type = ?,
                       field = ?, rule_type = ?, params_json = ?, severity = ?, active = ?
                       WHERE org_id = ? AND id = ?""",
                    (values["key"], values["name"], values["entity_type"], values["field"],
                     values["rule_type"], self.dumps(values["params"]), values["severity"],
                     values["active"], ctx["org_id"], rule_id))
                self.record(conn, ctx, "quality_rule.updated", "quality_rule", rule_id, "Data quality rule updated", {"key": values["key"]})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a data quality rule with that key already exists")
        return self.present(self.get_row("plat_quality_rules", ctx["org_id"], rule_id, "data quality rule"), ("params_json",))

    def delete_quality_rule(self, ctx, rule_id):
        self.require(ctx, "manager", "write"); row = self.get_row("plat_quality_rules", ctx["org_id"], rule_id, "data quality rule")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM plat_quality_rules WHERE org_id = ? AND id = ?", (ctx["org_id"], rule_id))
            self.record(conn, ctx, "quality_rule.deleted", "quality_rule", rule_id, "Data quality rule deleted", {"key": row["key"]})
        return {"deleted": True, "id": rule_id}

    def quality_failures(self, conn, org_id, rule):
        table = rule["entity_type"]; field = rule["field"]; params = self.loads(rule["params_json"], {})
        rows = [dict(r) for r in conn.execute( "SELECT id, %s AS value FROM %s WHERE org_id = ? ORDER BY id LIMIT 10000"
            % (field, table), (org_id,)).fetchall()]
        failures = []
        if rule["rule_type"] == "duplicate":
            groups = {}
            for row in rows:
                value = str(row["value"] or "").strip().lower()
                if value: groups.setdefault(value, []).append(row["id"])
            for value, ids in groups.items():
                if len(ids) > 1:
                    for entity_id in ids:
                        failures.append((entity_id, field + " value " + value + " is used more than once"))
            return failures
        for row in rows:
            value = row["value"]; text = "" if value is None else str(value).strip(); message = None
            if rule["rule_type"] == "required" and not text:
                message = field + " is missing"
            elif rule["rule_type"] == "email" and text and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", text):
                message = field + " is not a valid email"
            elif rule["rule_type"] == "minimum" and isinstance(value, (int, float)) and value < params.get("value", 0):
                message = field + " is below " + str(params.get("value"))
            elif rule["rule_type"] == "maximum" and isinstance(value, (int, float)) and value > params.get("value", 0):
                message = field + " is above " + str(params.get("value"))
            elif rule["rule_type"] == "not_expired" and text and text < date.today().isoformat():
                on_hand = conn.execute( "SELECT COALESCE(SUM(delta), 0) AS c FROM movements WHERE batch_id = ?", (row["id"],)).fetchone()["c"]
                if on_hand > 0:
                    message = "batch expired on " + text + " with stock remaining"
            elif rule["rule_type"] == "pattern" and text and not re.search(params.get("pattern", ""), text):
                message = field + " does not match the expected pattern"
            if message:
                failures.append((row["id"], message))
        return failures

    def run_quality_scan(self, ctx, body):
        self.require(ctx, "staff", "write"); seed_defaults = self.flag_value(body.get("seed_defaults", True), "seed_defaults")
        with self.db.tx() as conn:
            existing = conn.execute( "SELECT COUNT(*) AS c FROM plat_quality_rules WHERE org_id = ?", (ctx["org_id"],)).fetchone()["c"]
            if seed_defaults and not existing:
                for key, name, entity, field, rule_type, params, severity in self.default_quality_rules():
                    conn.execute( """INSERT OR IGNORE INTO plat_quality_rules(org_id, key, name,
                           entity_type, field, rule_type, params_json, severity, created_by)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (ctx["org_id"], key, name, entity, field, rule_type, self.dumps(params), severity, ctx["user_id"]))
            rules = [dict(r) for r in conn.execute( """SELECT * FROM plat_quality_rules WHERE org_id = ? AND active = 1
                   ORDER BY id""", (ctx["org_id"],)).fetchall()]
            scan_id = conn.execute( """INSERT INTO plat_quality_scans(org_id, status, rule_count, started_by) VALUES(?, 'running', ?, ?)""",
                (ctx["org_id"], len(rules), ctx["user_id"])).lastrowid
            issue_count = 0; by_severity = {}
            for rule in rules:
                for entity_id, message in self.quality_failures(conn, ctx["org_id"], rule):
                    open_issue = conn.execute( """SELECT id FROM plat_quality_issues WHERE org_id = ?
                           AND rule_id = ? AND entity_type = ? AND entity_id = ?
                           AND status = 'open'""",
                        (ctx["org_id"], rule["id"], rule["entity_type"], entity_id)).fetchone()
                    if open_issue:
                        conn.execute( "UPDATE plat_quality_issues SET scan_id = ?, message = ? " "WHERE id = ?", (scan_id, message, open_issue["id"]))
                    else:
                        conn.execute( """INSERT INTO plat_quality_issues(org_id, scan_id, rule_id, entity_type, entity_id, field, message, severity)
                               VALUES(?,?,?,?,?,?,?,?)""",
                            (ctx["org_id"], scan_id, rule["id"], rule["entity_type"], entity_id, rule["field"], message, rule["severity"]))
                    issue_count += 1; by_severity[rule["severity"]] = by_severity.get(rule["severity"], 0) + 1
            conn.execute( """UPDATE plat_quality_scans SET status = 'complete', issue_count = ?, finished_at = ? WHERE id = ?""",
                (issue_count, iso(now()), scan_id))
            if issue_count:
                self.notify_role(conn, ctx["org_id"], "manager", "quality", "Data quality scan found " + str(issue_count) + " issues",
                                 "", "quality_scan", scan_id,
                                 exclude_user_id=ctx["user_id"])
            self.record(conn, ctx, "quality_scan.completed", "quality_scan", scan_id, "Data quality scan completed",
                        {"rules": len(rules), "issues": issue_count, "by_severity": by_severity})
        return {"scan_id": scan_id, "status": "complete", "rule_count": len(rules), "issue_count": issue_count, "by_severity": by_severity}

    def list_quality_scans(self, ctx, query):
        self.require(ctx, "viewer", "read"); return self.list_rows(ctx, query, "plat_quality_scans", ["org_id = ?"], [ctx["org_id"]])

    def list_quality_issues(self, ctx, query):
        self.require(ctx, "viewer", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        status = self.qval(query, "status", "open")
        if status != "all": where.append("status = ?"); params.append(self.enum(status, "status", ("open", "resolved", "ignored")))
        severity = self.qval(query, "severity", "")
        if severity: where.append("severity = ?"); params.append(self.enum(severity, "severity", ("info", "warning", "error")))
        entity_type = self.qval(query, "entity_type", "")
        if entity_type: where.append("entity_type = ?"); params.append(self.enum(entity_type, "entity_type", tuple(self.QUALITY_ENTITIES)))
        return self.list_rows(ctx, query, "plat_quality_issues", where, params)

    def close_quality_issue(self, ctx, issue_id, status):
        self.require(ctx, "staff", "write"); issue = self.get_row("plat_quality_issues", ctx["org_id"], issue_id, "data quality issue")
        if issue["status"] != "open": raise ApiError(409, "data quality issue is already closed")
        with self.db.tx() as conn:
            conn.execute( """UPDATE plat_quality_issues SET status = ?, resolved_by = ?, resolved_at = ? WHERE org_id = ? AND id = ?""",
                (status, ctx["user_id"], iso(now()), ctx["org_id"], issue_id))
            self.record(conn, ctx, "quality_issue." + status, "quality_issue", issue_id,
                        "Data quality issue " + status, {"message": issue["message"]})
        return self.get_row("plat_quality_issues", ctx["org_id"], issue_id, "data quality issue")

    # ---------- global search and saved views ----------

    SEARCH_SOURCES = ( ("product", "products", "name", ("sku", "barcode", "name", "category")),
        ("customer", "customers", "name", ("name", "email", "phone")),
        ("supplier", "suppliers", "name", ("name", "email", "phone")),
        ("warehouse", "warehouses", "name", ("name", "code", "address")),
        ("task", "plat_tasks", "title", ("title", "description", "status")),
        ("document", "plat_documents", "title", ("title", "kind", "rendered_subject")),
        ("template", "plat_templates", "name", ("key", "name", "kind")),
        ("approval", "plat_approval_requests", "title", ("title", "details", "status")),
    )

    def search_rank(self, query, title, fields):
        lowered = query.lower(); title_lower = (title or "").lower()
        if title_lower == lowered: return 0
        if title_lower.startswith(lowered): return 1
        if lowered in title_lower: return 2
        if any(lowered == str(value or "").lower() for value in fields.values()): return 3
        return 4

    def global_search(self, ctx, query):
        self.require(ctx, "viewer", "read"); text = clean_text(self.qval(query, "q", ""), "q", max_len=200)
        if len(text) < 2: raise ApiError(422, "q must have at least two characters")
        requested = self.qval(query, "types", ""); allowed_types = None
        if requested:
            allowed_types = {part.strip() for part in str(requested).split(",") if part.strip()}
            known = {source[0] for source in self.SEARCH_SOURCES} | { "sales_order", "purchase_order", "member"}; unknown = allowed_types - known
            if unknown: raise ApiError(422, "search type " + sorted(unknown)[0] + " is not allowed")
        try:
            per_type = min(max(int(self.qval(query, "limit", "10")), 1), 50)
        except ValueError:
            raise ApiError(422, "limit must be a number")
        term = self.like_term(text); results = []
        for entity_type, table, title_field, fields in self.SEARCH_SOURCES:
            if allowed_types and entity_type not in allowed_types: continue
            clause = " OR ".join(field + " LIKE ? ESCAPE '\\'" for field in fields); columns = ", ".join(sorted(set(("id", title_field) + fields)))
            rows = self.db.query( "SELECT %s FROM %s WHERE org_id = ? AND (%s) ORDER BY id DESC LIMIT ?" % (columns, table, clause),
                [ctx["org_id"]] + [term] * len(fields) + [per_type * 3])
            for row in rows:
                subtitle_parts = []
                for field in fields:
                    if field != title_field and row.get(field):
                        subtitle_parts.append(str(row[field]))
                results.append({ "entity_type": entity_type, "entity_id": row["id"], "title": row[title_field],
                    "subtitle": " ".join(subtitle_parts)[:300],
                    "rank": self.search_rank(text, row[title_field], row),
                    "route": {"product": "/api/products/", "customer": "/api/customers/",
                              "supplier": "/api/suppliers/", "warehouse": "/api/warehouses/",
                              "task": "/api/platformops/tasks/",
                              "document": "/api/platformops/documents/",
                              "template": "/api/platformops/templates/",
                              "approval": "/api/platformops/approvals/"}.get(
                                  entity_type, "/api/platformops/search/") + str(row["id"]),
                })
        if not allowed_types or "sales_order" in allowed_types:
            rows = self.db.query( """SELECT s.id, s.status, s.total_cents, c.name AS customer_name
                   FROM sales_orders s LEFT JOIN customers c ON c.id = s.customer_id
                   WHERE s.org_id = ? AND (CAST(s.id AS TEXT) = ? OR s.status LIKE ?
                   OR c.name LIKE ? ESCAPE '\\') ORDER BY s.id DESC LIMIT ?""",
                (ctx["org_id"], text, term, term, per_type * 3))
            for row in rows:
                title = "Sales order " + str(row["id"])
                results.append({"entity_type": "sales_order", "entity_id": row["id"], "title": title,
                                "subtitle": " ".join(str(part) for part in (row["customer_name"] or "", row["status"],
                                                      self.format_money(row["total_cents"]))),
                                "rank": 0 if str(row["id"]) == text else 4,
                                "route": "/api/sales_orders/" + str(row["id"])})
        if not allowed_types or "purchase_order" in allowed_types:
            rows = self.db.query( """SELECT p.id, p.status, p.total_cents, s.name AS supplier_name
                   FROM purchase_orders p JOIN suppliers s ON s.id = p.supplier_id
                   WHERE p.org_id = ? AND (CAST(p.id AS TEXT) = ? OR p.status LIKE ?
                   OR s.name LIKE ? ESCAPE '\\') ORDER BY p.id DESC LIMIT ?""",
                (ctx["org_id"], text, term, term, per_type * 3))
            for row in rows:
                results.append({"entity_type": "purchase_order", "entity_id": row["id"], "title": "Purchase order " + str(row["id"]),
                                "subtitle": " ".join((row["supplier_name"], row["status"], self.format_money(row["total_cents"]))),
                                "rank": 0 if str(row["id"]) == text else 4,
                                "route": "/api/purchase_orders/" + str(row["id"])})
        if not allowed_types or "member" in allowed_types:
            rows = self.db.query( """SELECT u.id, u.name, u.email, m.role FROM memberships m JOIN users u ON u.id = m.user_id
                   WHERE m.org_id = ? AND (u.name LIKE ? ESCAPE '\\'
                   OR u.email LIKE ? ESCAPE '\\') ORDER BY u.id LIMIT ?""",
                (ctx["org_id"], term, term, per_type * 3))
            for row in rows:
                results.append({"entity_type": "member", "entity_id": row["id"], "title": row["name"], "subtitle": row["email"] + " " + row["role"],
                                "rank": self.search_rank(text, row["name"], row),
                                "route": "/api/members"})
        grouped = {}
        for item in sorted(results, key=lambda entry: (entry["rank"], entry["title"].lower())):
            grouped.setdefault(item["entity_type"], [])
            if len(grouped[item["entity_type"]]) < per_type: grouped[item["entity_type"]].append(item)
        flat = [item for items in grouped.values() for item in items]
        flat.sort(key=lambda entry: (entry["rank"], entry["entity_type"], entry["title"].lower()))
        return {"query": text, "items": flat, "groups": grouped, "total": len(flat)}

    def saved_view_values(self, body, current=None):
        merged = dict(current or {})
        for key in ("name", "entity_type", "filters", "columns", "sort", "is_shared"):
            if key in body: merged[key] = body[key]
        entity_type = self.enum(merged.get("entity_type"), "entity_type", ("products", "customers", "suppliers", "warehouses",
                                 "sales_orders", "purchase_orders", "tasks",
                                 "notifications", "approvals", "documents",
                                 "quality_issues", "imports", "exports"))
        filters = merged.get("filters")
        if filters is None and current: filters = self.loads(current.get("filters_json"), {})
        columns = merged.get("columns")
        if columns is None and current: columns = self.loads(current.get("columns_json"), [])
        sort = merged.get("sort")
        if sort is None and current: sort = self.loads(current.get("sort_json"), {})
        filters = self.json_value(filters or {}, "filters", (dict,)); columns = self.json_value(columns or [], "columns", (list,))
        sort = self.json_value(sort or {}, "sort", (dict,))
        if len(columns) > 50 or any(not isinstance(column, str) for column in columns): raise ApiError(422, "columns must be a list of column names")
        for column in columns:
            if not re.match(r"^[a-z][a-z0-9_]*$", column): raise ApiError(422, "column name " + column + " is not allowed")
        if sort:
            field = clean_text(sort.get("field") or "", "sort field", max_len=80)
            if field and not re.match(r"^[a-z][a-z0-9_]*$", field): raise ApiError(422, "sort field is not allowed")
            direction = self.enum(sort.get("direction") or "desc", "sort direction", ("asc", "desc"))
            sort = {"field": field, "direction": direction} if field else {}
        return { "name": clean_text(merged.get("name"), "name", max_len=200), "entity_type": entity_type, "filters": filters, "columns": columns,
            "sort": sort,
            "is_shared": self.flag_value(merged.get("is_shared", False), "is_shared"),
        }

    def list_saved_views(self, ctx, query):
        self.require(ctx, "viewer", "read"); where = ["org_id = ?", "(user_id = ? OR is_shared = 1)"]
        params = [ctx["org_id"], ctx["user_id"]]; entity_type = self.qval(query, "entity_type", "")
        if entity_type: where.append("entity_type = ?"); params.append(clean_text(entity_type, "entity_type", max_len=80))
        result = self.list_rows(ctx, query, "plat_saved_views", where, params, ("filters_json", "columns_json", "sort_json"), "entity_type, name")
        for item in result["items"]: item["is_mine"] = item["user_id"] == ctx["user_id"]
        return result

    def create_saved_view(self, ctx, body):
        self.require(ctx, "staff", "write"); values = self.saved_view_values(body)
        try:
            with self.db.tx() as conn:
                view_id = conn.execute( """INSERT INTO plat_saved_views(org_id, user_id, name, entity_type,
                       filters_json, columns_json, sort_json, is_shared)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], ctx["user_id"], values["name"], values["entity_type"], self.dumps(values["filters"]),
                     self.dumps(values["columns"]), self.dumps(values["sort"]),
                     values["is_shared"])).lastrowid
                self.record(conn, ctx, "saved_view.created", "saved_view", view_id,
                            "Saved view created", {"name": values["name"], "entity_type": values["entity_type"]})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a saved view with that name already exists")
        return self.present(self.get_row("plat_saved_views", ctx["org_id"], view_id, "saved view"), ("filters_json", "columns_json", "sort_json"))

    def get_saved_view(self, ctx, view_id):
        self.require(ctx, "viewer", "read")
        row = self.db.one( """SELECT * FROM plat_saved_views WHERE org_id = ? AND id = ? AND (user_id = ? OR is_shared = 1)""",
            (ctx["org_id"], view_id, ctx["user_id"]))
        if not row: raise ApiError(404, "saved view not found")
        item = self.present(row, ("filters_json", "columns_json", "sort_json")); item["is_mine"] = row["user_id"] == ctx["user_id"]; return item

    def update_saved_view(self, ctx, view_id, body):
        self.require(ctx, "staff", "write")
        row = self.db.one( "SELECT * FROM plat_saved_views WHERE org_id = ? AND id = ? AND user_id = ?", (ctx["org_id"], view_id, ctx["user_id"]))
        if not row: raise ApiError(404, "saved view not found")
        self.check_version(row, body); values = self.saved_view_values(body, row)
        try:
            with self.db.tx() as conn:
                cursor = conn.execute( """UPDATE plat_saved_views SET name = ?, entity_type = ?,
                       filters_json = ?, columns_json = ?, sort_json = ?, is_shared = ?,
                       version = version + 1, updated_at = ?
                       WHERE org_id = ? AND id = ? AND user_id = ? AND version = ?""",
                    (values["name"], values["entity_type"], self.dumps(values["filters"]), self.dumps(values["columns"]), self.dumps(values["sort"]),
                     values["is_shared"], iso(now()), ctx["org_id"], view_id,
                     ctx["user_id"], row["version"]))
                if not cursor.rowcount: raise ApiError(409, "record changed since you loaded it")
                self.record(conn, ctx, "saved_view.updated", "saved_view", view_id, "Saved view updated", {"name": values["name"]})
        except sqlite3.IntegrityError:
            raise ApiError(409, "a saved view with that name already exists")
        return self.get_saved_view(ctx, view_id)

    def delete_saved_view(self, ctx, view_id):
        self.require(ctx, "staff", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( "DELETE FROM plat_saved_views WHERE org_id = ? AND id = ? AND user_id = ?",
                (ctx["org_id"], view_id, ctx["user_id"]))
            if not cursor.rowcount: raise ApiError(404, "saved view not found")
            self.record(conn, ctx, "saved_view.deleted", "saved_view", view_id, "Saved view deleted", {})
        return {"deleted": True, "id": view_id}

    # ---------- API usage metering and rate limit policies ----------

    def route_matches(self, pattern, route):
        if pattern == "*": return True
        if pattern.endswith("/*"): return route.startswith(pattern[:-1])
        return pattern == route

    def rate_decision(self, conn, ctx, method, route):
        policies = [dict(r) for r in conn.execute( "SELECT * FROM plat_rate_policies WHERE org_id = ? AND active = 1 ORDER BY id",
            (ctx["org_id"],)).fetchall()]
        decisions = []
        for policy in policies:
            if policy["method"] not in ("*", method): continue
            if not self.route_matches(policy["route_pattern"], route): continue
            since = iso(now() - timedelta(seconds=policy["window_seconds"]))
            used = conn.execute( """SELECT COALESCE(SUM(units), 0) AS c FROM plat_api_usage WHERE org_id = ? AND user_id = ? AND created_at >= ?
                   AND (method = ? OR ? = '*')""",
                (ctx["org_id"], ctx["user_id"], since, method, policy["method"])).fetchone()["c"]
            matching = 0
            rows = conn.execute( """SELECT route, units FROM plat_api_usage WHERE org_id = ?
                   AND user_id = ? AND created_at >= ? AND (method = ? OR ? = '*')""",
                (ctx["org_id"], ctx["user_id"], since, method, policy["method"])).fetchall()
            for row in rows:
                if self.route_matches(policy["route_pattern"], row["route"]): matching += row["units"]
            decisions.append({ "policy_id": policy["id"], "name": policy["name"], "route_pattern": policy["route_pattern"],
                "limit_count": policy["limit_count"],
                "window_seconds": policy["window_seconds"],
                "action": policy["action"],
                "used": matching,
                "remaining": max(policy["limit_count"] - matching, 0),
                "allowed": matching < policy["limit_count"],
            })
        blocked = [item for item in decisions if not item["allowed"] and item["action"] == "block"]
        warned = [item for item in decisions if not item["allowed"] and item["action"] == "warn"]
        return {"allowed": not blocked, "blocked_by": blocked, "warnings": warned, "policies": decisions}

    def enforce_rate_limit(self, ctx, method, route):
        exempt = ("/api/platformops/rate_policies", "/api/platformops/usage")
        if any(route.startswith(prefix) for prefix in exempt): return {"allowed": True, "warnings": []}
        decision = self.rate_decision(self.db.connect(), ctx, method, route)
        if not decision["allowed"]:
            policy = decision["blocked_by"][0]
            raise ApiError(429, "rate limit reached for policy " + policy["name"] + ". Try again after the window resets")
        return decision

    def meter(self, ctx, method, route, status_code, units=1, warned=False):
        if not ctx or not ctx.get("org_id"): return
        try:
            self.db.connect().execute( """INSERT INTO plat_api_usage(org_id, user_id, method, route,
                   status_code, units, rate_warned) VALUES(?,?,?,?,?,?,?)""",
                (ctx["org_id"], ctx.get("user_id"), method, route[:300], status_code, units, 1 if warned else 0))
        except sqlite3.Error:
            pass  # metering must never break the request it measures

    def record_usage(self, ctx, body):
        self.require(ctx, "admin", "write")
        method = self.enum((body.get("method") or "GET").upper(), "method", ("GET", "POST", "PATCH", "PUT", "DELETE"))
        route = clean_text(body.get("route"), "route", max_len=300)
        if not route.startswith("/api/"): raise ApiError(422, "route must start with /api/")
        status_code = clean_int(body.get("status_code", 200), "status_code", 100, 599); units = clean_int(body.get("units", 1), "units", 1, 1000)
        user_id = clean_int(body.get("user_id", ctx["user_id"]), "user_id", 1)
        with self.db.tx() as conn:
            self.member(conn, ctx["org_id"], user_id)
            usage_id = conn.execute( """INSERT INTO plat_api_usage(org_id, user_id, method, route, status_code, units) VALUES(?,?,?,?,?,?)""",
                (ctx["org_id"], user_id, method, route, status_code, units)).lastrowid
        return {"id": usage_id, "method": method, "route": route, "units": units}

    def list_usage(self, ctx, query):
        self.require(ctx, "admin", "read")
        where, params = ["org_id = ?"], [ctx["org_id"]]
        route = self.qval(query, "route", "")
        if route: where.append("route = ?"); params.append(clean_text(route, "route", max_len=300))
        return self.list_rows(ctx, query, "plat_api_usage", where, params)

    def usage_summary(self, ctx, query):
        self.require(ctx, "admin", "read")
        try:
            days = min(max(int(self.qval(query, "days", "30")), 1), 365)
        except ValueError:
            raise ApiError(422, "days must be a number")
        since = iso(now() - timedelta(days=days)); org_id = ctx["org_id"]
        total = self.db.one( """SELECT COUNT(*) AS requests, COALESCE(SUM(units), 0) AS units,
               SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS errors,
               SUM(rate_warned) AS warnings FROM plat_api_usage
               WHERE org_id = ? AND created_at >= ?""", (org_id, since))
        by_route = self.db.query( """SELECT route, method, COUNT(*) AS requests, SUM(units) AS units
               FROM plat_api_usage WHERE org_id = ? AND created_at >= ?
               GROUP BY route, method ORDER BY units DESC LIMIT 50""", (org_id, since))
        by_day = self.db.query( """SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS requests, SUM(units) AS units FROM plat_api_usage
               WHERE org_id = ? AND created_at >= ? GROUP BY day ORDER BY day""",
            (org_id, since))
        by_user = self.db.query( """SELECT u.id AS user_id, u.name, COUNT(*) AS requests, SUM(a.units) AS units
               FROM plat_api_usage a LEFT JOIN users u ON u.id = a.user_id
               WHERE a.org_id = ? AND a.created_at >= ?
               GROUP BY a.user_id ORDER BY units DESC LIMIT 50""", (org_id, since))
        return {"days": days, "since": since, "total": total, "by_route": by_route, "by_day": by_day, "by_user": by_user}

    def rate_policy_values(self, body, current=None):
        merged = dict(current or {})
        for key in ("name", "route_pattern", "method", "limit_count", "window_seconds", "action", "active"):
            if key in body: merged[key] = body[key]
        pattern = clean_text(merged.get("route_pattern"), "route_pattern", max_len=300)
        if pattern != "*" and not pattern.startswith("/api/"): raise ApiError(422, "route pattern must start with /api/ or be a star")
        if "*" in pattern and not (pattern == "*" or pattern.endswith("/*")):
            raise ApiError(422, "star is only allowed at the end of a route pattern")
        method = merged.get("method") or "*"
        if method != "*": method = self.enum(str(method).upper(), "method", ("GET", "POST", "PATCH", "PUT", "DELETE"))
        return { "name": clean_text(merged.get("name"), "name", max_len=200), "route_pattern": pattern, "method": method,
            "limit_count": clean_int(merged.get("limit_count"), "limit_count", 1, 1000000),
            "window_seconds": clean_int(merged.get("window_seconds"), "window_seconds", 1, 2592000),
            "action": self.enum(merged.get("action") or "block", "action", ("block", "warn")),
            "active": self.flag_value(merged.get("active", True), "active"),
        }

    def list_rate_policies(self, ctx, query):
        self.require(ctx, "admin", "read"); return self.list_rows(ctx, query, "plat_rate_policies", ["org_id = ?"], [ctx["org_id"]], order="name")

    def create_rate_policy(self, ctx, body):
        self.require(ctx, "admin", "write"); values = self.rate_policy_values(body)
        try:
            with self.db.tx() as conn:
                policy_id = conn.execute( """INSERT INTO plat_rate_policies(org_id, name, route_pattern, method,
                       limit_count, window_seconds, action, active, created_by)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], values["name"], values["route_pattern"], values["method"], values["limit_count"], values["window_seconds"],
                     values["action"], values["active"], ctx["user_id"])).lastrowid
                self.record(conn, ctx, "rate_policy.created", "rate_policy", policy_id, "Rate limit policy created", values)
        except sqlite3.IntegrityError:
            raise ApiError(409, "a rate limit policy with that name already exists")
        return self.get_row("plat_rate_policies", ctx["org_id"], policy_id, "rate limit policy")

    def update_rate_policy(self, ctx, policy_id, body):
        self.require(ctx, "admin", "write"); row = self.get_row("plat_rate_policies", ctx["org_id"], policy_id, "rate limit policy")
        self.check_version(row, body); values = self.rate_policy_values(body, row)
        try:
            with self.db.tx() as conn:
                cursor = conn.execute( """UPDATE plat_rate_policies SET name = ?, route_pattern = ?,
                       method = ?, limit_count = ?, window_seconds = ?, action = ?,
                       active = ?, version = version + 1
                       WHERE org_id = ? AND id = ? AND version = ?""",
                    (values["name"], values["route_pattern"], values["method"], values["limit_count"], values["window_seconds"], values["action"],
                     values["active"], ctx["org_id"], policy_id, row["version"]))
                if not cursor.rowcount: raise ApiError(409, "record changed since you loaded it")
                self.record(conn, ctx, "rate_policy.updated", "rate_policy", policy_id, "Rate limit policy updated", values)
        except sqlite3.IntegrityError:
            raise ApiError(409, "a rate limit policy with that name already exists")
        return self.get_row("plat_rate_policies", ctx["org_id"], policy_id, "rate limit policy")

    def delete_rate_policy(self, ctx, policy_id):
        self.require(ctx, "admin", "write"); row = self.get_row("plat_rate_policies", ctx["org_id"], policy_id, "rate limit policy")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM plat_rate_policies WHERE org_id = ? AND id = ?", (ctx["org_id"], policy_id))
            self.record(conn, ctx, "rate_policy.deleted", "rate_policy", policy_id, "Rate limit policy deleted", {"name": row["name"]})
        return {"deleted": True, "id": policy_id}

    def evaluate_rate_policy(self, ctx, body):
        self.require(ctx, "admin", "read")
        method = self.enum((body.get("method") or "GET").upper(), "method", ("GET", "POST", "PATCH", "PUT", "DELETE"))
        route = clean_text(body.get("route"), "route", max_len=300)
        subject = dict(ctx)
        if body.get("user_id") is not None:
            subject["user_id"] = clean_int(body.get("user_id"), "user_id", 1)
            self.member(self.db.connect(), ctx["org_id"], subject["user_id"])
        return self.rate_decision(self.db.connect(), subject, method, route)

    # ---------- retention policies and audit export ----------

    def retention_values(self, body, current=None):
        merged = dict(current or {})
        for key in ("entity_type", "retain_days", "action", "active"):
            if key in body: merged[key] = body[key]
        entity_type = self.enum(merged.get("entity_type"), "entity_type", tuple(RETENTION_TARGETS))
        action = self.enum(merged.get("action") or "delete", "action", ("delete", "archive_only"))
        if entity_type == "audit_log" and action == "delete": action = "archive_only"
        return { "entity_type": entity_type, "retain_days": clean_int(merged.get("retain_days"), "retain_days", 1, 3650), "action": action,
            "active": self.flag_value(merged.get("active", True), "active"),
        }

    def list_retention_policies(self, ctx, query):
        self.require(ctx, "admin", "read")
        return self.list_rows(ctx, query, "plat_retention_policies", ["org_id = ?"], [ctx["org_id"]], order="entity_type")

    def create_retention_policy(self, ctx, body):
        self.require(ctx, "admin", "write"); values = self.retention_values(body)
        try:
            with self.db.tx() as conn:
                policy_id = conn.execute( """INSERT INTO plat_retention_policies(org_id, entity_type, retain_days,
                       action, active, created_by) VALUES(?,?,?,?,?,?)""",
                    (ctx["org_id"], values["entity_type"], values["retain_days"], values["action"], values["active"], ctx["user_id"])).lastrowid
                self.record(conn, ctx, "retention_policy.created", "retention_policy", policy_id, "Retention policy created", values)
        except sqlite3.IntegrityError:
            raise ApiError(409, "a retention policy for that entity already exists")
        return self.get_row("plat_retention_policies", ctx["org_id"], policy_id, "retention policy")

    def update_retention_policy(self, ctx, policy_id, body):
        self.require(ctx, "admin", "write"); row = self.get_row("plat_retention_policies", ctx["org_id"], policy_id, "retention policy")
        values = self.retention_values(body, row)
        try:
            with self.db.tx() as conn:
                conn.execute( """UPDATE plat_retention_policies SET entity_type = ?, retain_days = ?,
                       action = ?, active = ? WHERE org_id = ? AND id = ?""",
                    (values["entity_type"], values["retain_days"], values["action"], values["active"], ctx["org_id"], policy_id))
                self.record(conn, ctx, "retention_policy.updated", "retention_policy", policy_id, "Retention policy updated", values)
        except sqlite3.IntegrityError:
            raise ApiError(409, "a retention policy for that entity already exists")
        return self.get_row("plat_retention_policies", ctx["org_id"], policy_id, "retention policy")

    def delete_retention_policy(self, ctx, policy_id):
        self.require(ctx, "admin", "write"); row = self.get_row("plat_retention_policies", ctx["org_id"], policy_id, "retention policy")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM plat_retention_policies WHERE org_id = ? AND id = ?", (ctx["org_id"], policy_id))
            self.record(conn, ctx, "retention_policy.deleted", "retention_policy", policy_id, "Retention policy deleted",
                        {"entity_type": row["entity_type"]})
        return {"deleted": True, "id": policy_id}

    def retention_preview(self, ctx, policy_id):
        self.require(ctx, "admin", "read"); policy = self.get_row("plat_retention_policies", ctx["org_id"], policy_id, "retention policy")
        table, date_column, guard = RETENTION_TARGETS[policy["entity_type"]]
        cutoff = iso(now() - timedelta(days=policy["retain_days"]))
        count = self.db.one( "SELECT COUNT(*) AS c FROM %s WHERE org_id = ? AND %s < ? AND %s"
            % (table, date_column, guard), (ctx["org_id"], cutoff))["c"]
        note = "Rows older than the cutoff would be deleted."
        if policy["entity_type"] == "audit_log":
            note = "Audit history is never deleted. Export it for archive instead."
        elif policy["action"] == "archive_only": note = "Policy is archive only. Running it deletes nothing."
        return {"policy": policy, "cutoff": cutoff, "eligible_rows": count, "dry_run": True, "note": note}

    def run_retention_policy(self, ctx, policy_id):
        self.require(ctx, "admin", "write"); policy = self.get_row("plat_retention_policies", ctx["org_id"], policy_id, "retention policy")
        if not policy["active"]: raise ApiError(409, "retention policy is not active")
        preview = self.retention_preview(ctx, policy_id)
        table, date_column, guard = RETENTION_TARGETS[policy["entity_type"]]
        deleted = 0
        with self.db.tx() as conn:
            if policy["action"] == "delete" and policy["entity_type"] != "audit_log":
                if policy["entity_type"] == "export_jobs":
                    cursor = conn.execute( """UPDATE plat_export_jobs SET status = 'expired', content = ''
                           WHERE org_id = ? AND created_at < ? AND status = 'ready'""",
                        (ctx["org_id"], preview["cutoff"]))
                else:
                    cursor = conn.execute( "DELETE FROM %s WHERE org_id = ? AND %s < ? AND %s" % (table, date_column, guard),
                        (ctx["org_id"], preview["cutoff"]))
                deleted = cursor.rowcount
            conn.execute( """UPDATE plat_retention_policies SET last_run_at = ?, last_deleted = ? WHERE id = ?""", (iso(now()), deleted, policy_id))
            self.record(conn, ctx, "retention_policy.run", "retention_policy", policy_id, "Retention policy run",
                        {"entity_type": policy["entity_type"], "deleted": deleted, "cutoff": preview["cutoff"]})
        return {"policy_id": policy_id, "entity_type": policy["entity_type"], "cutoff": preview["cutoff"], "eligible_rows": preview["eligible_rows"],
                "deleted": deleted, "note": preview["note"]}

    def audit_export(self, ctx, query, body):
        self.require(ctx, "admin", "read")
        export_format = self.enum(body.get("format") or self.qval(query, "format", "json"), "format", ("json", "csv")); where = ["org_id = ?"]
        params = [ctx["org_id"]]; action = body.get("action") or self.qval(query, "action", "")
        if action: where.append("action LIKE ? ESCAPE '\\'"); params.append(self.like_term(clean_text(action, "action", max_len=200)))
        entity = body.get("entity") or self.qval(query, "entity", "")
        if entity: where.append("entity = ?"); params.append(clean_text(entity, "entity", max_len=100))
        since = body.get("since") or self.qval(query, "since", "")
        if since: where.append("created_at >= ?"); params.append(self.parse_moment(since, "since", True))
        until = body.get("until") or self.qval(query, "until", "")
        if until: where.append("created_at <= ?"); params.append(self.parse_moment(until, "until", True))
        try:
            limit = min(max(int(body.get("limit") or self.qval(query, "limit", "1000")), 1), MAX_EXPORT_ROWS)
        except (TypeError, ValueError):
            raise ApiError(422, "limit must be a number")
        rows = self.db.query( """SELECT id, org_id, user_id, action, entity, entity_id, details,
               prev_hash, entry_hash, payload, created_at FROM audit_log
               WHERE %s ORDER BY id LIMIT ?""" % " AND ".join(where),
            params + [limit])
        verified = 0; broken = []
        for row in rows:
            payload = row.pop("payload", "")
            if payload and hashlib.sha256(payload.encode()).hexdigest() == row["entry_hash"]:
                verified += 1; row["chain_valid"] = True
            else:
                row["chain_valid"] = False
                broken.append(row["id"])
        chain = {"checked": len(rows), "valid_entries": verified, "broken_entry_ids": broken, "valid": not broken}
        if export_format == "csv":
            columns = ("id", "created_at", "user_id", "action", "entity", "entity_id", "details", "prev_hash", "entry_hash", "chain_valid")
            content = self.rows_to_csv(columns, rows); content_type = "text/csv"
        else:
            content = json.dumps({"organisation_id": ctx["org_id"], "exported_at": iso(now()), "chain": chain,
                                  "entries": rows}, sort_keys=True, indent=2)
            content_type = "application/json"
        checksum = hashlib.sha256(content.encode()).hexdigest()
        with self.db.tx() as conn:
            self.record(conn, ctx, "audit.exported", "audit_log", None, "Audit log exported",
                        {"rows": len(rows), "format": export_format, "checksum": checksum})
        return {"format": export_format, "content_type": content_type, "filename": "stockvault_audit." + export_format,
                "content": content, "row_count": len(rows),
                "checksum": checksum, "chain": chain,
                "note": "This export event is recorded after the export is built."}

    # ---------- dashboard ----------

    def dashboard(self, ctx):
        self.require(ctx, "viewer", "read"); org_id = ctx["org_id"]; stamp = iso(now())

        def count(sql, params):
            return self.db.one(sql, params)["c"]

        last_backup = self.db.one( """SELECT id, name, status, row_count, created_at FROM plat_backups
               WHERE org_id = ? ORDER BY id DESC LIMIT 1""", (org_id,))
        return { "settings": self.settings_map(org_id), "feature_flags_enabled": count( "SELECT COUNT(*) AS c FROM plat_feature_flags "
                "WHERE org_id = ? AND enabled = 1", (org_id,)),
            "approvals_pending": count( "SELECT COUNT(*) AS c FROM plat_approval_requests " "WHERE org_id = ? AND status = 'pending'", (org_id,)),
            "approvals_overdue": count( """SELECT COUNT(*) AS c FROM plat_approval_requests r JOIN plat_approval_request_steps s
                     ON s.request_id = r.id AND s.position = r.current_position
                   WHERE r.org_id = ? AND r.status = 'pending'
                   AND s.due_at IS NOT NULL AND s.due_at < ?""", (org_id, stamp)),
            "tasks_open": count( "SELECT COUNT(*) AS c FROM plat_tasks WHERE org_id = ? " "AND status NOT IN ('done', 'cancelled')", (org_id,)),
            "tasks_overdue": count( "SELECT COUNT(*) AS c FROM plat_tasks WHERE org_id = ? " "AND status NOT IN ('done', 'cancelled') AND due_at < ?",
                (org_id, stamp)),
            "tasks_assigned_to_you": count( "SELECT COUNT(*) AS c FROM plat_tasks WHERE org_id = ? "
                "AND assignee_id = ? AND status NOT IN ('done', 'cancelled')",
                (org_id, ctx["user_id"])),
            "notifications_unread": count( "SELECT COUNT(*) AS c FROM plat_notifications WHERE org_id = ? "
                "AND user_id = ? AND read_at IS NULL", (org_id, ctx["user_id"])),
            "mentions_unseen": count( "SELECT COUNT(*) AS c FROM plat_mentions WHERE org_id = ? " "AND mentioned_user_id = ? AND seen_at IS NULL",
                (org_id, ctx["user_id"])),
            "imports_waiting": count( "SELECT COUNT(*) AS c FROM plat_import_jobs WHERE org_id = ? "
                "AND status IN ('staged', 'validated')", (org_id,)),
            "quality_issues_open": count( "SELECT COUNT(*) AS c FROM plat_quality_issues WHERE org_id = ? " "AND status = 'open'", (org_id,)),
            "documents_issued": count( "SELECT COUNT(*) AS c FROM plat_documents WHERE org_id = ? " "AND status = 'issued'", (org_id,)),
            "usage_today": count( "SELECT COALESCE(SUM(units), 0) AS c FROM plat_api_usage " "WHERE org_id = ? AND substr(created_at, 1, 10) = ?",
                (org_id, stamp[:10])),
            "last_backup": last_backup,
            "recent_activity": self.activity_feed(ctx, {"limit": ["10"]})["items"],
        }

    # ---------- routing ----------

    def handle(self, method, path, query=None, body=None, ctx=None, environ=None):
        """Route one request. Returns None for paths owned by the core app."""
        if not isinstance(path, str) or not ( path == "/api/platformops" or path.startswith("/api/platformops/")): return None
        method = str(method or "GET").upper(); body = self.body_dict(body); query = query or {}
        if isinstance(ctx, dict) and ("REQUEST_METHOD" in ctx or "HTTP_AUTHORIZATION" in ctx or "HTTP_COOKIE" in ctx): environ = ctx; ctx = None
        if ctx is None:
            if environ is None: raise ApiError(401, "sign in required")
            ctx = self.app.authenticate(environ)
        route = path.rstrip("/") or "/api/platformops"; decision = {"allowed": True, "warnings": []}
        try:
            decision = self.enforce_rate_limit(ctx, method, route); status, data = self.dispatch(method, route, query, body, ctx)
        except ApiError as exc:
            self.meter(ctx, method, route, exc.status); raise
        except Exception:
            self.meter(ctx, method, route, 500); raise
        self.meter(ctx, method, route, status, warned=bool(decision.get("warnings")))
        if decision.get("warnings") and isinstance(data, dict): data = dict(data); data["rate_warnings"] = decision["warnings"]
        return status, data

    def dispatch(self, method, route, query, body, ctx):
        rest = route[len("/api/platformops"):]; parts = [part for part in rest.split("/") if part]

        def is_id(value):
            return value.isdigit()

        if not parts:
            if method == "GET": return 200, self.dashboard(ctx)
            raise ApiError(404, "route not found")
        head = parts[0]

        if head == "dashboard" and len(parts) == 1 and method == "GET": return 200, self.dashboard(ctx)

        if head == "settings":
            if len(parts) == 1 and method == "GET": return 200, self.get_settings(ctx)
            if len(parts) == 1 and method in ("PATCH", "PUT", "POST"): return 200, self.update_settings(ctx, body)
            if len(parts) == 2 and parts[1] == "organisation":
                if method == "GET": return 200, self.get_settings(ctx)
                if method in ("PATCH", "PUT", "POST"): return 200, self.update_organisation(ctx, body)

        if head == "feature_flags":
            if len(parts) == 1 and method == "GET": return 200, self.list_flags(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_flag(ctx, body)
            if len(parts) == 2 and parts[1] == "evaluate" and method == "GET": return 200, self.evaluate_flag(ctx, query)
            if len(parts) == 2 and is_id(parts[1]):
                flag_id = int(parts[1])
                if method == "GET":
                    self.require(ctx, "viewer", "read")
                    return 200, self.present( self.get_row("plat_feature_flags", ctx["org_id"], flag_id, "feature flag"), ("roles_json",))
                if method in ("PATCH", "PUT"): return 200, self.update_flag(ctx, flag_id, body)
                if method == "DELETE": return 200, self.delete_flag(ctx, flag_id)
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "toggle" and method == "POST":
                return 200, self.toggle_flag(ctx, int(parts[1]), body)

        if head == "approval_workflows":
            if len(parts) == 1 and method == "GET": return 200, self.list_workflows(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_workflow(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                workflow_id = int(parts[1])
                if method == "GET": self.require(ctx, "viewer", "read"); return 200, self.workflow_detail(ctx["org_id"], workflow_id)
                if method in ("PATCH", "PUT"): return 200, self.update_workflow(ctx, workflow_id, body)

        if head == "approvals":
            if len(parts) == 1 and method == "GET": return 200, self.list_approvals(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_approval(ctx, body)
            if len(parts) == 2 and parts[1] == "escalate_overdue" and method == "POST": return 200, self.escalate_overdue(ctx)
            if len(parts) == 2 and is_id(parts[1]) and method == "GET":
                self.require(ctx, "viewer", "read"); return 200, self.approval_detail(ctx["org_id"], int(parts[1]))
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "actions" and method == "POST":
                return 200, self.approval_action(ctx, int(parts[1]), body)

        if head == "delegations":
            if len(parts) == 1 and method == "GET": return 200, self.list_delegations(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_delegation(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                delegation_id = int(parts[1])
                if method in ("PATCH", "PUT"): return 200, self.update_delegation(ctx, delegation_id, body)
                if method == "DELETE": return 200, self.delete_delegation(ctx, delegation_id)

        if head == "tasks":
            if len(parts) == 1 and method == "GET": return 200, self.list_tasks(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_task(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                task_id = int(parts[1])
                if method == "GET": self.require(ctx, "viewer", "read"); return 200, self.task_detail(ctx["org_id"], task_id)
                if method in ("PATCH", "PUT"): return 200, self.update_task(ctx, task_id, body)
                if method == "DELETE": return 200, self.delete_task(ctx, task_id)
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "comments":
                task_id = int(parts[1])
                if method == "GET": return 200, self.list_comments(ctx, query, task_id)
                if method == "POST": return 201, self.add_comment(ctx, body, task_id)

        if head == "comments" and len(parts) == 1:
            if method == "GET": return 200, self.list_comments(ctx, query)
            if method == "POST": return 201, self.add_comment(ctx, body)

        if head == "activity" and len(parts) == 1 and method == "GET": return 200, self.activity_feed(ctx, query)

        if head == "mentions":
            if len(parts) == 1 and method == "GET": return 200, self.list_mentions(ctx, query)
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "seen" and method == "POST": return 200, self.mark_mention_seen(ctx, int(parts[1]))

        if head == "notifications":
            if len(parts) == 1 and method == "GET": return 200, self.list_notifications(ctx, query)
            if len(parts) == 2 and parts[1] == "read_all" and method == "POST": return 200, self.mark_all_notifications_read(ctx)
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "read" and method == "POST":
                return 200, self.mark_notification_read(ctx, int(parts[1]))

        if head == "notification_preferences" and len(parts) == 1:
            if method == "GET": return 200, self.get_preferences(ctx)
            if method in ("PUT", "PATCH", "POST"): return 200, self.update_preferences(ctx, body)

        if head == "digest_rules":
            if len(parts) == 1 and method == "GET": return 200, self.list_digest_rules(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_digest_rule(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                rule_id = int(parts[1])
                if method in ("PATCH", "PUT"): return 200, self.update_digest_rule(ctx, rule_id, body)
                if method == "DELETE": return 200, self.delete_digest_rule(ctx, rule_id)
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "run" and method == "POST": return 200, self.run_digest_rule(ctx, int(parts[1]))

        if head == "digests" and len(parts) == 2 and parts[1] == "run_due" and method == "POST": return 200, self.run_due_digests(ctx)

        if head == "templates":
            if len(parts) == 1 and method == "GET": return 200, self.list_templates(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_template(ctx, body)
            if len(parts) == 2 and parts[1] == "validate" and method == "POST": return 200, self.validate_template(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                template_id = int(parts[1])
                if method == "GET":
                    self.require(ctx, "viewer", "read")
                    return 200, self.template_present(self.get_row( "plat_templates", ctx["org_id"], template_id, "template"))
                if method in ("PATCH", "PUT"): return 200, self.update_template(ctx, template_id, body)
                if method == "DELETE": return 200, self.delete_template(ctx, template_id)
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "render" and method == "POST":
                return 200, self.render_template(ctx, int(parts[1]), body)

        if head == "documents":
            if len(parts) == 1 and method == "GET": return 200, self.list_documents(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_document(ctx, body)
            if len(parts) == 2 and is_id(parts[1]) and method == "GET":
                self.require(ctx, "viewer", "read")
                return 200, self.present(self.get_row( "plat_documents", ctx["org_id"], int(parts[1]), "document"), ("variables_json",))
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "void" and method == "POST":
                return 200, self.void_document(ctx, int(parts[1]), body)

        if head == "imports":
            if len(parts) == 1 and method == "GET": return 200, self.list_imports(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_import(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                job_id = int(parts[1])
                if method == "GET": self.require(ctx, "manager", "read"); return 200, self.import_detail(ctx["org_id"], job_id)
                if method == "DELETE": return 200, self.delete_import(ctx, job_id)
            if len(parts) == 3 and is_id(parts[1]):
                job_id = int(parts[1])
                if parts[2] == "mapping" and method in ("PATCH", "PUT", "POST"): return 200, self.update_import_mapping(ctx, job_id, body)
                if parts[2] == "validate" and method == "POST": return 200, self.validate_import(ctx, job_id)
                if parts[2] == "commit" and method == "POST": return 200, self.commit_import(ctx, job_id, body)
                if parts[2] == "rollback" and method == "POST": return 200, self.rollback_import(ctx, job_id)

        if head == "exports":
            if len(parts) == 1 and method == "GET": return 200, self.list_exports(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_export(ctx, body)
            if len(parts) == 2 and parts[1] == "purge_expired" and method == "POST": return 200, self.purge_expired_exports(ctx)
            if len(parts) == 2 and is_id(parts[1]) and method == "GET":
                self.require(ctx, "manager", "read")
                result = self.present(self.get_row( "plat_export_jobs", ctx["org_id"], int(parts[1]), "export job"), ("filters_json",))
                result.pop("content", None); return 200, result
            if len(parts) == 3 and is_id(parts[1]) and parts[2] == "download" and method == "GET":
                return 200, self.download_export(ctx, int(parts[1]))

        if head == "backups":
            if len(parts) == 1 and method == "GET": return 200, self.list_backups(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_backup(ctx, body)
            if len(parts) == 2 and parts[1] == "verify_manifest" and method == "POST": return 200, self.verify_manifest(ctx, body)
            if len(parts) == 2 and is_id(parts[1]) and method == "GET":
                self.require(ctx, "admin", "read"); return 200, self.backup_detail(ctx["org_id"], int(parts[1]))
            if len(parts) == 3 and is_id(parts[1]):
                backup_id = int(parts[1])
                if parts[2] == "verify" and method == "POST": return 200, self.verify_backup(ctx, backup_id)
                if parts[2] == "restore_dry_run" and method == "POST": return 200, self.restore_dry_run(ctx, backup_id, body)

        if head == "quality_rules":
            if len(parts) == 1 and method == "GET": return 200, self.list_quality_rules(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_quality_rule(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                rule_id = int(parts[1])
                if method in ("PATCH", "PUT"): return 200, self.update_quality_rule(ctx, rule_id, body)
                if method == "DELETE": return 200, self.delete_quality_rule(ctx, rule_id)

        if head == "quality_scans":
            if len(parts) == 1 and method == "GET": return 200, self.list_quality_scans(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.run_quality_scan(ctx, body)

        if head == "quality_issues":
            if len(parts) == 1 and method == "GET": return 200, self.list_quality_issues(ctx, query)
            if len(parts) == 3 and is_id(parts[1]) and method == "POST":
                if parts[2] == "resolve": return 200, self.close_quality_issue(ctx, int(parts[1]), "resolved")
                if parts[2] == "ignore": return 200, self.close_quality_issue(ctx, int(parts[1]), "ignored")

        if head == "search" and len(parts) == 1 and method == "GET": return 200, self.global_search(ctx, query)

        if head == "saved_views":
            if len(parts) == 1 and method == "GET": return 200, self.list_saved_views(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_saved_view(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                view_id = int(parts[1])
                if method == "GET": return 200, self.get_saved_view(ctx, view_id)
                if method in ("PATCH", "PUT"): return 200, self.update_saved_view(ctx, view_id, body)
                if method == "DELETE": return 200, self.delete_saved_view(ctx, view_id)

        if head == "usage":
            if len(parts) == 1 and method == "GET": return 200, self.list_usage(ctx, query)
            if len(parts) == 2 and parts[1] == "summary" and method == "GET": return 200, self.usage_summary(ctx, query)
            if len(parts) == 2 and parts[1] == "record" and method == "POST": return 201, self.record_usage(ctx, body)

        if head == "rate_policies":
            if len(parts) == 1 and method == "GET": return 200, self.list_rate_policies(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_rate_policy(ctx, body)
            if len(parts) == 2 and parts[1] == "evaluate" and method == "POST": return 200, self.evaluate_rate_policy(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                policy_id = int(parts[1])
                if method in ("PATCH", "PUT"): return 200, self.update_rate_policy(ctx, policy_id, body)
                if method == "DELETE": return 200, self.delete_rate_policy(ctx, policy_id)

        if head == "retention_policies":
            if len(parts) == 1 and method == "GET": return 200, self.list_retention_policies(ctx, query)
            if len(parts) == 1 and method == "POST": return 201, self.create_retention_policy(ctx, body)
            if len(parts) == 2 and is_id(parts[1]):
                policy_id = int(parts[1])
                if method in ("PATCH", "PUT"): return 200, self.update_retention_policy(ctx, policy_id, body)
                if method == "DELETE": return 200, self.delete_retention_policy(ctx, policy_id)
            if len(parts) == 3 and is_id(parts[1]) and method == "POST":
                policy_id = int(parts[1])
                if parts[2] == "preview": return 200, self.retention_preview(ctx, policy_id)
                if parts[2] == "run": return 200, self.run_retention_policy(ctx, policy_id)

        if head == "audit" and len(parts) == 2 and parts[1] == "export" and method in ("GET", "POST"): return 200, self.audit_export(ctx, query, body)

        raise ApiError(404, "route not found")

__all__ = ["SCHEMA", "PlatformOpsService", "ApiError", "clean_text", "clean_int"]
