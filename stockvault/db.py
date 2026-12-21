import os, sqlite3, threading
try:
    import fcntl
except ImportError:
    fcntl = None
from contextlib import contextmanager

SCHEMA = r"""
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS orgs(id INTEGER PRIMARY KEY, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, currency TEXT NOT NULL DEFAULT 'NGN', tax_bps INTEGER NOT NULL DEFAULT 0 CHECK(tax_bps BETWEEN 0 AND 10000), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL, password_hash TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS memberships(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, role TEXT NOT NULL CHECK(role IN ('owner','admin','manager','staff','viewer')), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,user_id));
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, org_id INTEGER REFERENCES orgs(id) ON DELETE CASCADE, expires_at TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, ip TEXT, user_agent TEXT);
CREATE TABLE IF NOT EXISTS invites(id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, email TEXT NOT NULL COLLATE NOCASE, role TEXT NOT NULL, expires_at TEXT NOT NULL, accepted_at TEXT, created_by INTEGER REFERENCES users(id));
CREATE TABLE IF NOT EXISTS api_tokens(id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL, scopes TEXT NOT NULL DEFAULT 'read', expires_at TEXT, revoked_at TEXT, last_used_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS login_attempts(id INTEGER PRIMARY KEY, email TEXT NOT NULL COLLATE NOCASE, ip TEXT, success INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS warehouses(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL, code TEXT NOT NULL, address TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,code));
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, sku TEXT NOT NULL, barcode TEXT DEFAULT '', name TEXT NOT NULL, category TEXT DEFAULT '', unit TEXT NOT NULL DEFAULT 'unit', cost_cents INTEGER NOT NULL DEFAULT 0 CHECK(cost_cents>=0), price_cents INTEGER NOT NULL DEFAULT 0 CHECK(price_cents>=0), reorder_level INTEGER NOT NULL DEFAULT 0 CHECK(reorder_level>=0), track_expiry INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,sku));
CREATE TABLE IF NOT EXISTS suppliers(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL, email TEXT DEFAULT '', phone TEXT DEFAULT '', address TEXT DEFAULT '', tax_id TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL, email TEXT DEFAULT '', phone TEXT DEFAULT '', address TEXT DEFAULT '', tax_id TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), lot TEXT NOT NULL, expiry_date TEXT, cost_cents INTEGER NOT NULL CHECK(cost_cents>=0), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,product_id,warehouse_id,lot));
CREATE TABLE IF NOT EXISTS movements(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), batch_id INTEGER NOT NULL REFERENCES batches(id), delta INTEGER NOT NULL CHECK(delta<>0), reason TEXT NOT NULL, ref_type TEXT DEFAULT '', ref_id INTEGER, user_id INTEGER REFERENCES users(id), note TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TRIGGER IF NOT EXISTS movements_no_update BEFORE UPDATE ON movements BEGIN SELECT RAISE(ABORT,'stock ledger is immutable'); END;
CREATE TRIGGER IF NOT EXISTS movements_no_delete BEFORE DELETE ON movements BEGIN SELECT RAISE(ABORT,'stock ledger is immutable'); END;
CREATE TABLE IF NOT EXISTS purchase_orders(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'draft', subtotal_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0, total_cents INTEGER NOT NULL DEFAULT 0, expected_date TEXT, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS purchase_lines(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), qty_ordered INTEGER NOT NULL CHECK(qty_ordered>0), qty_received INTEGER NOT NULL DEFAULT 0 CHECK(qty_received>=0), unit_cost_cents INTEGER NOT NULL CHECK(unit_cost_cents>=0));
CREATE TABLE IF NOT EXISTS sales_orders(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, customer_id INTEGER REFERENCES customers(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'draft', subtotal_cents INTEGER NOT NULL DEFAULT 0, discount_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0, total_cents INTEGER NOT NULL DEFAULT 0, paid_cents INTEGER NOT NULL DEFAULT 0, cogs_cents INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, shipped_at TEXT);
CREATE TABLE IF NOT EXISTS sales_lines(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK(qty>0), unit_price_cents INTEGER NOT NULL CHECK(unit_price_cents>=0), discount_bps INTEGER NOT NULL DEFAULT 0 CHECK(discount_bps BETWEEN 0 AND 10000), line_total_cents INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS reservations(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id) ON DELETE CASCADE, sales_line_id INTEGER NOT NULL REFERENCES sales_lines(id) ON DELETE CASCADE, batch_id INTEGER NOT NULL REFERENCES batches(id), qty INTEGER NOT NULL CHECK(qty>0), status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','released','consumed')), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), amount_cents INTEGER NOT NULL CHECK(amount_cents>0), method TEXT NOT NULL, reference TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'recorded', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,reference));
CREATE TABLE IF NOT EXISTS transfers(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, from_warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), to_warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'completed', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS transfer_lines(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, transfer_id INTEGER NOT NULL REFERENCES transfers(id) ON DELETE CASCADE, product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, qty INTEGER NOT NULL CHECK(qty>0));
CREATE TABLE IF NOT EXISTS stocktakes(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'open', created_by INTEGER REFERENCES users(id), approved_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, approved_at TEXT);
CREATE TABLE IF NOT EXISTS stocktake_lines(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, stocktake_id INTEGER NOT NULL REFERENCES stocktakes(id) ON DELETE CASCADE, product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, expected_qty INTEGER NOT NULL, counted_qty INTEGER NOT NULL CHECK(counted_qty>=0));
CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, user_id INTEGER REFERENCES users(id), action TEXT NOT NULL, entity TEXT NOT NULL, entity_id INTEGER, details TEXT NOT NULL DEFAULT '{}', prev_hash TEXT NOT NULL, entry_hash TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS idempotency_keys(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, idem_key TEXT NOT NULL, endpoint TEXT NOT NULL, request_hash TEXT NOT NULL, response_status INTEGER NOT NULL, response_body TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,idem_key,endpoint));
CREATE TABLE IF NOT EXISTS webhooks(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, url TEXT NOT NULL, secret_cipher TEXT NOT NULL, events TEXT NOT NULL DEFAULT '*', active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, webhook_id INTEGER NOT NULL REFERENCES webhooks(id) ON DELETE CASCADE, event TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_error TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_movements_batch ON movements(batch_id);
CREATE INDEX IF NOT EXISTS idx_movements_org_product ON movements(org_id,product_id,warehouse_id);
CREATE INDEX IF NOT EXISTS idx_batches_fefo ON batches(org_id,product_id,warehouse_id,expiry_date,id);
CREATE INDEX IF NOT EXISTS idx_reservations_batch ON reservations(batch_id,status);
CREATE INDEX IF NOT EXISTS idx_products_org_name ON products(org_id,name);
CREATE INDEX IF NOT EXISTS idx_sales_org_created ON sales_orders(org_id,created_at);
CREATE INDEX IF NOT EXISTS idx_purchase_org_created ON purchase_orders(org_id,created_at);
CREATE INDEX IF NOT EXISTS idx_audit_org ON audit_log(org_id,id);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(status,next_at);
CREATE INDEX IF NOT EXISTS idx_login_email_time ON login_attempts(email,created_at);
INSERT OR IGNORE INTO schema_migrations(version) VALUES(1);
"""

class Database:
    def __init__(self, path=None):
        self.path = path or os.environ.get("STOCKVAULT_DB", "stockvault.db")
        if self.path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(parent, exist_ok=True)
        self._local = threading.local()
        self.migrate()
    def connect(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn
    @contextmanager
    def migration_lock(self):
        """Serialise schema setup across worker processes on one host."""
        if self.path == ":memory:" or fcntl is None:
            yield
            return
        lock_path = os.path.abspath(self.path) + ".migrate.lock"
        handle = open(lock_path, "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
    def migrate(self):
        with self.migration_lock():
            conn = self.connect()
            conn.executescript(SCHEMA)
            columns = [r[1] for r in conn.execute("PRAGMA table_info(audit_log)").fetchall()]
            if "payload" not in columns:
                conn.execute("ALTER TABLE audit_log ADD COLUMN payload TEXT NOT NULL DEFAULT ''")
    @contextmanager
    def tx(self, immediate=True):
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    def query(self, sql, params=()):
        return [dict(r) for r in self.connect().execute(sql, params).fetchall()]
    def one(self, sql, params=()):
        row = self.connect().execute(sql, params).fetchone()
        return dict(row) if row else None
