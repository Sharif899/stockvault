import csv, hashlib, http.client, io, ipaddress, json, os, re, secrets, socket, sqlite3, ssl, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone, date
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlparse
from .db import Database
from .security import hash_password, verify_password, new_token, token_hash, encrypt_secret, decrypt_secret, sign_payload

ROLE_RANK = {"viewer": 1, "staff": 2, "manager": 3, "admin": 4, "owner": 5}
MAX_BODY = 1_000_000

class ApiError(Exception):
    def __init__(self, status, message, code="error"):
        self.status, self.message, self.code = status, message, code

def now():
    return datetime.now(timezone.utc)
def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
def clean_text(value, field, required=True, max_len=500):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ApiError(422, field + " must be text")
    value = value.strip()
    if required and not value:
        raise ApiError(422, field + " is required")
    if len(value) > max_len:
        raise ApiError(422, field + " is too long")
    return value
def clean_int(value, field, minimum=None, maximum=10_000_000_000):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(422, field + " must be a whole number")
    if minimum is not None and value < minimum:
        raise ApiError(422, field + " is below the allowed minimum")
    if value > maximum:
        raise ApiError(422, field + " is too large")
    return value
def clean_email(value):
    value = clean_text(value, "email", max_len=254).lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", value):
        raise ApiError(422, "email is not valid")
    return value
def clean_date(value, field, required=False):
    if not value:
        if required:
            raise ApiError(422, field + " is required")
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ApiError(422, field + " must be a valid date")
def slugify(value):
    slug = re.sub(r"[^a-z0-9]+", "", value.lower())[:48]
    return slug or "org"

class App:
    def __init__(self, db_path=None):
        self.db = Database(db_path)
        from .analytics import AnalyticsService
        from .finance import SCHEMA as FINANCE_SCHEMA, FinanceService
        from .platformops import PlatformOpsService
        from .procurement import SCHEMA as PROCUREMENT_SCHEMA, ProcurementService
        from .salesops import SCHEMA as SALESOPS_SCHEMA, SalesOpsService
        from .warehouseops import WarehouseOpsService
        with self.db.migration_lock():
            conn = self.db.connect()
            for schema in (FINANCE_SCHEMA, PROCUREMENT_SCHEMA, SALESOPS_SCHEMA):
                conn.executescript(schema)
            self.extensions = {
                "finance": FinanceService(self),
                "procurement": ProcurementService(self),
                "salesops": SalesOpsService(self),
                "warehouseops": WarehouseOpsService(self),
                "analytics": AnalyticsService(self),
                "platformops": PlatformOpsService(self),
            }
        self.started = time.time()
        self.requests = 0
        self.errors = 0

    # ---------- helpers ----------
    def audit(self, conn, org_id, user_id, action, entity, entity_id=None, details=None):
        prev = conn.execute("SELECT entry_hash FROM audit_log WHERE org_id=? ORDER BY id DESC LIMIT 1", (org_id,)).fetchone()
        prev_hash = prev[0] if prev else "0" * 64
        payload = json.dumps({"org": org_id, "user": user_id, "action": action, "entity": entity, "id": entity_id, "details": details or {}, "prev": prev_hash, "at": iso(now())}, sort_keys=True)
        entry_hash = hashlib.sha256(payload.encode()).hexdigest()
        conn.execute("INSERT INTO audit_log(org_id,user_id,action,entity,entity_id,details,prev_hash,entry_hash,payload) VALUES(?,?,?,?,?,?,?,?,?)",
                     (org_id, user_id, action, entity, entity_id, json.dumps(details or {}, sort_keys=True), prev_hash, entry_hash, payload))
        self.enqueue_event(conn, org_id, action, {"entity": entity, "entity_id": entity_id, "details": details or {}})
        return entry_hash

    def enqueue_event(self, conn, org_id, event, data):
        hooks = conn.execute("SELECT * FROM webhooks WHERE org_id=? AND active=1", (org_id,)).fetchall()
        for hook in hooks:
            events = [e.strip() for e in hook["events"].split(",")]
            if "*" in events or event in events:
                payload = json.dumps({"event": event, "org_id": org_id, "data": data, "sent_at": iso(now())}, sort_keys=True)
                conn.execute("INSERT INTO outbox(org_id,webhook_id,event,payload) VALUES(?,?,?,?)", (org_id, hook["id"], event, payload))

    def authenticate(self, environ):
        auth = environ.get("HTTP_AUTHORIZATION", "")
        if auth.startswith("Bearer "):
            token = auth[7:].strip()
            if token.startswith("svk_"):
                row = self.db.one("""SELECT t.*, u.email, u.name, u.disabled, m.role FROM api_tokens t
                    JOIN users u ON u.id=t.user_id JOIN memberships m ON m.org_id=t.org_id AND m.user_id=t.user_id
                    WHERE t.token_hash=? AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at>?)""", (token_hash(token), iso(now())))
                if not row or row["disabled"]:
                    raise ApiError(401, "invalid token")
                self.db.connect().execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (iso(now()), row["id"]))
                return {"user_id": row["user_id"], "org_id": row["org_id"], "role": row["role"], "email": row["email"], "name": row["name"], "scopes": row["scopes"].split(","), "via": "token"}
            token_value = token
        else:
            cookie = SimpleCookie(environ.get("HTTP_COOKIE", ""))
            morsel = cookie.get("sv_session")
            token_value = morsel.value if morsel else ""
        if not token_value:
            raise ApiError(401, "sign in required")
        row = self.db.one("""SELECT s.*, u.email, u.name, u.disabled, m.role FROM sessions s
            JOIN users u ON u.id=s.user_id LEFT JOIN memberships m ON m.org_id=s.org_id AND m.user_id=s.user_id
            WHERE s.token_hash=? AND s.expires_at>?""", (token_hash(token_value), iso(now())))
        if not row or row["disabled"]:
            raise ApiError(401, "session expired")
        return {"user_id": row["user_id"], "org_id": row["org_id"], "role": row["role"], "email": row["email"], "name": row["name"], "scopes": ["read", "write", "admin"], "via": "session", "session_token": token_value}

    def require(self, ctx, role="viewer", scope="read"):
        if not ctx.get("org_id") or not ctx.get("role"):
            raise ApiError(403, "choose an organisation first")
        if ROLE_RANK[ctx["role"]] < ROLE_RANK[role]:
            raise ApiError(403, "your role cannot do this")
        if scope not in ctx["scopes"] and "admin" not in ctx["scopes"]:
            raise ApiError(403, "token scope cannot do this")

    def pagination(self, query):
        try:
            limit = min(max(int(query.get("limit", ["50"])[0]), 1), 200)
            offset = max(int(query.get("offset", ["0"])[0]), 0)
        except ValueError:
            raise ApiError(422, "limit and offset must be numbers")
        return limit, offset

    def get_org_row(self, table, org_id, row_id):
        row = self.db.one("SELECT * FROM %s WHERE org_id=? AND id=?" % table, (org_id, row_id))
        if not row:
            raise ApiError(404, "record not found")
        return row

    def batch_balances(self, conn, org_id, product_id=None, warehouse_id=None):
        sql = """SELECT b.*, p.sku, p.name AS product_name, w.name AS warehouse_name,
            COALESCE((SELECT SUM(delta) FROM movements WHERE batch_id=b.id),0) AS on_hand,
            COALESCE((SELECT SUM(qty) FROM reservations WHERE batch_id=b.id AND status='active'),0) AS reserved
            FROM batches b JOIN products p ON p.id=b.product_id JOIN warehouses w ON w.id=b.warehouse_id WHERE b.org_id=?"""
        params = [org_id]
        if product_id:
            sql += " AND b.product_id=?"; params.append(product_id)
        if warehouse_id:
            sql += " AND b.warehouse_id=?"; params.append(warehouse_id)
        sql += " ORDER BY (b.expiry_date IS NULL), b.expiry_date, b.id"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        for r in rows:
            r["available"] = r["on_hand"] - r["reserved"]
            r["value_cents"] = r["on_hand"] * r["cost_cents"]
        return rows

    def move_stock(self, conn, ctx, product_id, warehouse_id, batch_id, delta, reason, ref_type="", ref_id=None, note=""):
        conn.execute("INSERT INTO movements(org_id,product_id,warehouse_id,batch_id,delta,reason,ref_type,ref_id,user_id,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (ctx["org_id"], product_id, warehouse_id, batch_id, delta, reason, ref_type, ref_id, ctx["user_id"], note))

    def get_or_create_batch(self, conn, org_id, product_id, warehouse_id, lot, expiry, cost):
        row = conn.execute("SELECT * FROM batches WHERE org_id=? AND product_id=? AND warehouse_id=? AND lot=?", (org_id, product_id, warehouse_id, lot)).fetchone()
        if row:
            return dict(row)
        cur = conn.execute("INSERT INTO batches(org_id,product_id,warehouse_id,lot,expiry_date,cost_cents) VALUES(?,?,?,?,?,?)", (org_id, product_id, warehouse_id, lot, expiry, cost))
        return {"id": cur.lastrowid, "org_id": org_id, "product_id": product_id, "warehouse_id": warehouse_id, "lot": lot, "expiry_date": expiry, "cost_cents": cost}

    # ---------- auth and org ----------
    def register(self, body, environ):
        org_name = clean_text(body.get("org_name"), "organisation name")
        name = clean_text(body.get("name"), "name")
        email = clean_email(body.get("email"))
        password = clean_text(body.get("password"), "password", max_len=200)
        if len(password) < 10:
            raise ApiError(422, "password must be at least 10 characters")
        currency = clean_text(body.get("currency") or "NGN", "currency", max_len=3).upper()
        tax_bps = clean_int(body.get("tax_bps", 0), "tax_bps", 0, 10000)
        slug = slugify(org_name)
        with self.db.tx() as conn:
            if conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
                raise ApiError(409, "email already registered")
            base, n = slug, 2
            while conn.execute("SELECT id FROM orgs WHERE slug=?", (slug,)).fetchone():
                slug = base + str(n); n += 1
            org_id = conn.execute("INSERT INTO orgs(name,slug,currency,tax_bps) VALUES(?,?,?,?)", (org_name, slug, currency, tax_bps)).lastrowid
            user_id = conn.execute("INSERT INTO users(email,name,password_hash) VALUES(?,?,?)", (email, name, hash_password(password))).lastrowid
            conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES(?,?,'owner')", (org_id, user_id))
            ctx = {"org_id": org_id, "user_id": user_id}
            self.audit(conn, org_id, user_id, "org.created", "org", org_id, {"name": org_name})
            token = self.create_session(conn, user_id, org_id, environ)
        return 201, {"org": {"id": org_id, "name": org_name, "slug": slug, "currency": currency}, "user": {"id": user_id, "email": email, "name": name, "role": "owner"}}, token

    def create_session(self, conn, user_id, org_id, environ):
        token = new_token()
        conn.execute("INSERT INTO sessions(token_hash,user_id,org_id,expires_at,ip,user_agent) VALUES(?,?,?,?,?,?)",
                     (token_hash(token), user_id, org_id, iso(now() + timedelta(days=14)), environ.get("REMOTE_ADDR", ""), environ.get("HTTP_USER_AGENT", "")[:300]))
        return token

    def login(self, body, environ):
        email = clean_email(body.get("email"))
        password = clean_text(body.get("password"), "password", max_len=200)
        ip = environ.get("REMOTE_ADDR", "")
        recent = self.db.one("SELECT COUNT(*) AS c FROM login_attempts WHERE email=? AND success=0 AND created_at>?", (email, iso(now() - timedelta(minutes=15))))
        recent_ip = self.db.one("SELECT COUNT(*) AS c FROM login_attempts WHERE ip=? AND success=0 AND created_at>?", (ip, iso(now() - timedelta(minutes=15)))) if ip else {"c": 0}
        if (recent and recent["c"] >= 8) or (recent_ip and recent_ip["c"] >= 30):
            raise ApiError(429, "too many failed attempts. Try again later")
        user = self.db.one("SELECT * FROM users WHERE email=?", (email,))
        ok = bool(user and not user["disabled"] and verify_password(password, user["password_hash"]))
        self.db.connect().execute("INSERT INTO login_attempts(email,ip,success) VALUES(?,?,?)", (email, ip, 1 if ok else 0))
        if not ok:
            raise ApiError(401, "email or password is wrong")
        memberships = self.db.query("SELECT m.org_id,m.role,o.name,o.slug,o.currency FROM memberships m JOIN orgs o ON o.id=m.org_id WHERE m.user_id=? ORDER BY m.id", (user["id"],))
        if not memberships:
            raise ApiError(403, "no organisation membership")
        chosen = memberships[0]
        if body.get("org_id"):
            match = [m for m in memberships if m["org_id"] == body["org_id"]]
            if not match:
                raise ApiError(403, "no access to that organisation")
            chosen = match[0]
        with self.db.tx() as conn:
            token = self.create_session(conn, user["id"], chosen["org_id"], environ)
            self.audit(conn, chosen["org_id"], user["id"], "user.signed_in", "user", user["id"], {})
        return 200, {"user": {"id": user["id"], "email": email, "name": user["name"], "role": chosen["role"]}, "org": chosen, "memberships": memberships}, token

    # ---------- catalogue ----------
    def create_simple(self, ctx, table, body, fields):
        self.require(ctx, "staff", "write")
        values = {}
        for field, kind, required in fields:
            if kind == "text":
                values[field] = clean_text(body.get(field), field, required=required, max_len=300)
            elif kind == "int":
                values[field] = clean_int(body.get(field, 0), field, 0)
            elif kind == "bool":
                values[field] = 1 if body.get(field) else 0
        cols = ",".join(values.keys())
        marks = ",".join("?" for _ in values)
        try:
            with self.db.tx() as conn:
                cur = conn.execute("INSERT INTO %s(org_id,%s) VALUES(?,%s)" % (table, cols, marks), [ctx["org_id"]] + list(values.values()))
                row_id = cur.lastrowid
                self.audit(conn, ctx["org_id"], ctx["user_id"], table + ".created", table, row_id, values)
        except sqlite3.IntegrityError:
            raise ApiError(409, "that record already exists")
        return self.get_org_row(table, ctx["org_id"], row_id)

    def list_simple(self, ctx, table, query, search_fields):
        self.require(ctx, "viewer", "read")
        limit, offset = self.pagination(query)
        where, params = ["org_id=?"], [ctx["org_id"]]
        q = query.get("q", [""])[0].strip()
        if q:
            where.append("(" + " OR ".join(f + " LIKE ?" for f in search_fields) + ")")
            params += ["%" + q + "%"] * len(search_fields)
        total = self.db.one("SELECT COUNT(*) AS c FROM %s WHERE %s" % (table, " AND ".join(where)), params)["c"]
        rows = self.db.query("SELECT * FROM %s WHERE %s ORDER BY id DESC LIMIT ? OFFSET ?" % (table, " AND ".join(where)), params + [limit, offset])
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def update_simple(self, ctx, table, row_id, body, fields):
        self.require(ctx, "staff", "write")
        row = self.get_org_row(table, ctx["org_id"], row_id)
        if "version" in body and body["version"] != row["version"]:
            raise ApiError(409, "record changed since you loaded it")
        updates = {}
        for field, kind, required in fields:
            if field not in body:
                continue
            if kind == "text":
                updates[field] = clean_text(body.get(field), field, required=required, max_len=300)
            elif kind == "int":
                updates[field] = clean_int(body.get(field), field, 0)
            elif kind == "bool":
                updates[field] = 1 if body.get(field) else 0
        if not updates:
            raise ApiError(422, "nothing to update")
        sets = ",".join(k + "=?" for k in updates) + ",version=version+1"
        try:
            with self.db.tx() as conn:
                cur = conn.execute("UPDATE %s SET %s WHERE org_id=? AND id=? AND version=?" % (table, sets), list(updates.values()) + [ctx["org_id"], row_id, row["version"]])
                if cur.rowcount != 1:
                    raise ApiError(409, "record changed since you loaded it")
                self.audit(conn, ctx["org_id"], ctx["user_id"], table + ".updated", table, row_id, updates)
        except sqlite3.IntegrityError:
            raise ApiError(409, "that record already exists")
        return self.get_org_row(table, ctx["org_id"], row_id)

    def stock_summary(self, ctx, query):
        self.require(ctx, "viewer", "read")
        warehouse_id = query.get("warehouse_id", [None])[0]
        conn = self.db.connect()
        batches = self.batch_balances(conn, ctx["org_id"], warehouse_id=int(warehouse_id) if warehouse_id else None)
        products = {}
        for b in batches:
            p = products.setdefault(b["product_id"], {"product_id": b["product_id"], "sku": b["sku"], "name": b["product_name"], "on_hand": 0, "reserved": 0, "available": 0, "value_cents": 0, "batches": []})
            p["on_hand"] += b["on_hand"]; p["reserved"] += b["reserved"]; p["available"] += b["available"]; p["value_cents"] += b["value_cents"]; p["batches"].append(b)
        # include products with no batches
        for prod in self.db.query("SELECT id,sku,name,reorder_level FROM products WHERE org_id=? AND active=1", (ctx["org_id"],)):
            if prod["id"] not in products:
                products[prod["id"]] = {"product_id": prod["id"], "sku": prod["sku"], "name": prod["name"], "on_hand": 0, "reserved": 0, "available": 0, "value_cents": 0, "batches": []}
            products[prod["id"]]["reorder_level"] = prod["reorder_level"]
        items = sorted(products.values(), key=lambda x: x["name"].lower())
        return {"items": items, "total_value_cents": sum(x["value_cents"] for x in items), "total_units": sum(x["on_hand"] for x in items)}

    def receive_stock(self, ctx, body):
        self.require(ctx, "staff", "write")
        product_id = clean_int(body.get("product_id"), "product_id", 1)
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        qty = clean_int(body.get("qty"), "qty", 1, 1_000_000)
        lot = clean_text(body.get("lot") or ("LOT" + secrets.token_hex(4).upper()), "lot", max_len=80)
        expiry = clean_date(body.get("expiry_date"), "expiry_date")
        product = self.get_org_row("products", ctx["org_id"], product_id)
        self.get_org_row("warehouses", ctx["org_id"], warehouse_id)
        cost = clean_int(body.get("cost_cents", product["cost_cents"]), "cost_cents", 0)
        with self.db.tx() as conn:
            batch = self.get_or_create_batch(conn, ctx["org_id"], product_id, warehouse_id, lot, expiry, cost)
            self.move_stock(conn, ctx, product_id, warehouse_id, batch["id"], qty, "receipt", "manual", None, clean_text(body.get("note") or "", "note", required=False))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "stock.received", "batch", batch["id"], {"product_id": product_id, "qty": qty, "lot": lot})
        return {"batch_id": batch["id"], "lot": lot, "qty": qty}

    def adjust_stock(self, ctx, body):
        self.require(ctx, "manager", "write")
        batch_id = clean_int(body.get("batch_id"), "batch_id", 1)
        delta = body.get("delta")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0:
            raise ApiError(422, "delta must be a nonzero whole number")
        reason = clean_text(body.get("reason"), "reason", max_len=200)
        with self.db.tx() as conn:
            rows = self.batch_balances(conn, ctx["org_id"])
            batch = next((b for b in rows if b["id"] == batch_id), None)
            if not batch:
                raise ApiError(404, "batch not found")
            if batch["available"] + delta < 0:
                raise ApiError(409, "adjustment would make available stock negative")
            self.move_stock(conn, ctx, batch["product_id"], batch["warehouse_id"], batch_id, delta, "adjustment", "manual", None, reason)
            self.audit(conn, ctx["org_id"], ctx["user_id"], "stock.adjusted", "batch", batch_id, {"delta": delta, "reason": reason})
        return {"batch_id": batch_id, "delta": delta}

    def transfer_stock(self, ctx, body):
        self.require(ctx, "staff", "write")
        from_id = clean_int(body.get("from_warehouse_id"), "from_warehouse_id", 1)
        to_id = clean_int(body.get("to_warehouse_id"), "to_warehouse_id", 1)
        if from_id == to_id:
            raise ApiError(422, "warehouses must differ")
        lines = body.get("lines")
        if not isinstance(lines, list) or not lines:
            raise ApiError(422, "lines are required")
        self.get_org_row("warehouses", ctx["org_id"], from_id); self.get_org_row("warehouses", ctx["org_id"], to_id)
        with self.db.tx() as conn:
            transfer_id = conn.execute("INSERT INTO transfers(org_id,from_warehouse_id,to_warehouse_id,created_by) VALUES(?,?,?,?)", (ctx["org_id"], from_id, to_id, ctx["user_id"])).lastrowid
            balances = {b["id"]: b for b in self.batch_balances(conn, ctx["org_id"], warehouse_id=from_id)}
            for line in lines:
                batch_id = clean_int(line.get("batch_id"), "batch_id", 1)
                qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
                batch = balances.get(batch_id)
                if not batch:
                    raise ApiError(404, "batch not found in source warehouse")
                if batch["available"] < qty:
                    raise ApiError(409, "not enough available stock to transfer")
                dest = self.get_or_create_batch(conn, ctx["org_id"], batch["product_id"], to_id, batch["lot"], batch["expiry_date"], batch["cost_cents"])
                self.move_stock(conn, ctx, batch["product_id"], from_id, batch_id, -qty, "transfer_out", "transfer", transfer_id)
                self.move_stock(conn, ctx, batch["product_id"], to_id, dest["id"], qty, "transfer_in", "transfer", transfer_id)
                conn.execute("INSERT INTO transfer_lines(org_id,transfer_id,product_id,batch_id,qty) VALUES(?,?,?,?,?)", (ctx["org_id"], transfer_id, batch["product_id"], batch_id, qty))
                batch["available"] -= qty
            self.audit(conn, ctx["org_id"], ctx["user_id"], "stock.transferred", "transfer", transfer_id, {"from": from_id, "to": to_id, "lines": len(lines)})
        return {"transfer_id": transfer_id, "status": "completed"}

    # ---------- purchase orders ----------
    def create_purchase_order(self, ctx, body):
        self.require(ctx, "staff", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        self.get_org_row("suppliers", ctx["org_id"], supplier_id); self.get_org_row("warehouses", ctx["org_id"], warehouse_id)
        lines = body.get("lines")
        if not isinstance(lines, list) or not lines or len(lines) > 200:
            raise ApiError(422, "lines are required")
        org = self.db.one("SELECT * FROM orgs WHERE id=?", (ctx["org_id"],))
        prepared, subtotal = [], 0
        for line in lines:
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            product = self.get_org_row("products", ctx["org_id"], product_id)
            qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
            cost = clean_int(line.get("unit_cost_cents", product["cost_cents"]), "unit_cost_cents", 0)
            prepared.append((product_id, qty, cost)); subtotal += qty * cost
        tax = (subtotal * org["tax_bps"] + 5000) // 10000
        with self.db.tx() as conn:
            po_id = conn.execute("INSERT INTO purchase_orders(org_id,supplier_id,warehouse_id,status,subtotal_cents,tax_cents,total_cents,expected_date,created_by) VALUES(?,?,?,'approved',?,?,?,?,?)",
                                 (ctx["org_id"], supplier_id, warehouse_id, subtotal, tax, subtotal + tax, clean_date(body.get("expected_date"), "expected_date"), ctx["user_id"])).lastrowid
            for product_id, qty, cost in prepared:
                conn.execute("INSERT INTO purchase_lines(org_id,purchase_order_id,product_id,qty_ordered,unit_cost_cents) VALUES(?,?,?,?,?)", (ctx["org_id"], po_id, product_id, qty, cost))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "purchase_order.created", "purchase_order", po_id, {"total_cents": subtotal + tax})
        return self.purchase_order_detail(ctx, po_id)

    def purchase_order_detail(self, ctx, po_id):
        self.require(ctx, "viewer", "read")
        po = self.get_org_row("purchase_orders", ctx["org_id"], po_id)
        po["lines"] = self.db.query("SELECT l.*,p.sku,p.name FROM purchase_lines l JOIN products p ON p.id=l.product_id WHERE l.purchase_order_id=?", (po_id,))
        return po

    def receive_purchase_order(self, ctx, po_id, body):
        self.require(ctx, "staff", "write")
        lines = body.get("lines")
        if not isinstance(lines, list) or not lines:
            raise ApiError(422, "lines are required")
        with self.db.tx() as conn:
            po = conn.execute("SELECT * FROM purchase_orders WHERE org_id=? AND id=?", (ctx["org_id"], po_id)).fetchone()
            if not po:
                raise ApiError(404, "purchase order not found")
            if po["status"] in ("received", "cancelled"):
                raise ApiError(409, "purchase order is closed")
            for item in lines:
                line_id = clean_int(item.get("line_id"), "line_id", 1)
                qty = clean_int(item.get("qty"), "qty", 1, 1_000_000)
                line = conn.execute("SELECT * FROM purchase_lines WHERE id=? AND purchase_order_id=? AND org_id=?", (line_id, po_id, ctx["org_id"])).fetchone()
                if not line:
                    raise ApiError(404, "purchase line not found")
                if line["qty_received"] + qty > line["qty_ordered"]:
                    raise ApiError(409, "receiving more than ordered")
                lot = clean_text(item.get("lot") or ("PO%dL%d" % (po_id, line_id)), "lot", max_len=80)
                expiry = clean_date(item.get("expiry_date"), "expiry_date")
                batch = self.get_or_create_batch(conn, ctx["org_id"], line["product_id"], po["warehouse_id"], lot, expiry, line["unit_cost_cents"])
                self.move_stock(conn, ctx, line["product_id"], po["warehouse_id"], batch["id"], qty, "purchase_receipt", "purchase_order", po_id)
                conn.execute("UPDATE purchase_lines SET qty_received=qty_received+? WHERE id=?", (qty, line_id))
            totals = conn.execute("SELECT SUM(qty_ordered) AS ordered, SUM(qty_received) AS received FROM purchase_lines WHERE purchase_order_id=?", (po_id,)).fetchone()
            status = "received" if totals["ordered"] == totals["received"] else "partly_received"
            conn.execute("UPDATE purchase_orders SET status=?,version=version+1 WHERE id=?", (status, po_id))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "purchase_order.received", "purchase_order", po_id, {"status": status})
        return self.purchase_order_detail(ctx, po_id)

    def cancel_purchase_order(self, ctx, po_id):
        self.require(ctx, "manager", "write")
        with self.db.tx() as conn:
            po = conn.execute("SELECT * FROM purchase_orders WHERE org_id=? AND id=?", (ctx["org_id"], po_id)).fetchone()
            if not po:
                raise ApiError(404, "purchase order not found")
            if po["status"] not in ("draft", "approved"):
                raise ApiError(409, "only an unreceived purchase order can be cancelled")
            conn.execute("UPDATE purchase_orders SET status='cancelled',version=version+1 WHERE id=?", (po_id,))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "purchase_order.cancelled", "purchase_order", po_id, {})
        return self.purchase_order_detail(ctx, po_id)

    # ---------- sales orders ----------
    def create_sales_order(self, ctx, body):
        self.require(ctx, "staff", "write")
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        self.get_org_row("warehouses", ctx["org_id"], warehouse_id)
        customer_id = body.get("customer_id")
        if customer_id is not None:
            customer_id = clean_int(customer_id, "customer_id", 1)
            self.get_org_row("customers", ctx["org_id"], customer_id)
        lines = body.get("lines")
        if not isinstance(lines, list) or not lines or len(lines) > 200:
            raise ApiError(422, "lines are required")
        org = self.db.one("SELECT * FROM orgs WHERE id=?", (ctx["org_id"],))
        prepared, subtotal, discount_total = [], 0, 0
        for line in lines:
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            product = self.get_org_row("products", ctx["org_id"], product_id)
            qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
            price = clean_int(line.get("unit_price_cents", product["price_cents"]), "unit_price_cents", 0)
            discount_bps = clean_int(line.get("discount_bps", 0), "discount_bps", 0, 10000)
            gross = qty * price
            discount = (gross * discount_bps + 5000) // 10000
            prepared.append((product_id, qty, price, discount_bps, gross - discount))
            subtotal += gross; discount_total += discount
        taxable = subtotal - discount_total
        tax = (taxable * org["tax_bps"] + 5000) // 10000
        reserve = body.get("reserve", True)
        with self.db.tx() as conn:
            so_id = conn.execute("INSERT INTO sales_orders(org_id,customer_id,warehouse_id,status,subtotal_cents,discount_cents,tax_cents,total_cents,created_by) VALUES(?,?,?, ?,?,?,?,?,?)",
                                 (ctx["org_id"], customer_id, warehouse_id, "reserved" if reserve else "draft", subtotal, discount_total, tax, taxable + tax, ctx["user_id"])).lastrowid
            balances = self.batch_balances(conn, ctx["org_id"], warehouse_id=warehouse_id)
            by_product = {}
            for b in balances:
                by_product.setdefault(b["product_id"], []).append(b)
            for product_id, qty, price, discount_bps, line_total in prepared:
                line_id = conn.execute("INSERT INTO sales_lines(org_id,sales_order_id,product_id,qty,unit_price_cents,discount_bps,line_total_cents) VALUES(?,?,?,?,?,?,?)",
                                       (ctx["org_id"], so_id, product_id, qty, price, discount_bps, line_total)).lastrowid
                if reserve:
                    remaining = qty
                    today = date.today().isoformat()
                    for batch in by_product.get(product_id, []):
                        if remaining == 0:
                            break
                        if batch["expiry_date"] and batch["expiry_date"] < today:
                            continue
                        take = min(remaining, max(batch["available"], 0))
                        if take > 0:
                            conn.execute("INSERT INTO reservations(org_id,sales_order_id,sales_line_id,batch_id,qty) VALUES(?,?,?,?,?)", (ctx["org_id"], so_id, line_id, batch["id"], take))
                            batch["available"] -= take; remaining -= take
                    if remaining:
                        raise ApiError(409, "not enough available stock for product %d" % product_id)
            self.audit(conn, ctx["org_id"], ctx["user_id"], "sales_order.created", "sales_order", so_id, {"total_cents": taxable + tax, "reserved": bool(reserve)})
        return self.sales_order_detail(ctx, so_id)

    def sales_order_detail(self, ctx, so_id):
        self.require(ctx, "viewer", "read")
        so = self.get_org_row("sales_orders", ctx["org_id"], so_id)
        so["lines"] = self.db.query("SELECT l.*,p.sku,p.name FROM sales_lines l JOIN products p ON p.id=l.product_id WHERE l.sales_order_id=?", (so_id,))
        so["payments"] = self.db.query("SELECT * FROM payments WHERE sales_order_id=? ORDER BY id", (so_id,))
        so["balance_cents"] = so["total_cents"] - so["paid_cents"]
        so["payment_status"] = "paid" if so["balance_cents"] == 0 else ("partly_paid" if so["paid_cents"] else "unpaid")
        return so

    def ship_sales_order(self, ctx, so_id):
        self.require(ctx, "staff", "write")
        with self.db.tx() as conn:
            so = conn.execute("SELECT * FROM sales_orders WHERE org_id=? AND id=?", (ctx["org_id"], so_id)).fetchone()
            if not so:
                raise ApiError(404, "sales order not found")
            if so["status"] != "reserved":
                raise ApiError(409, "only a reserved sales order can ship")
            reservations = conn.execute("""SELECT r.*, b.product_id, b.warehouse_id, b.cost_cents FROM reservations r JOIN batches b ON b.id=r.batch_id
                WHERE r.sales_order_id=? AND r.status='active'""", (so_id,)).fetchall()
            if not reservations:
                raise ApiError(409, "no active reservations")
            cogs = 0
            for r in reservations:
                self.move_stock(conn, ctx, r["product_id"], r["warehouse_id"], r["batch_id"], -r["qty"], "sale_shipment", "sales_order", so_id)
                cogs += r["qty"] * r["cost_cents"]
                conn.execute("UPDATE reservations SET status='consumed' WHERE id=?", (r["id"],))
            conn.execute("UPDATE sales_orders SET status='shipped',cogs_cents=?,shipped_at=?,version=version+1 WHERE id=?", (cogs, iso(now()), so_id))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "sales_order.shipped", "sales_order", so_id, {"cogs_cents": cogs})
        return self.sales_order_detail(ctx, so_id)

    def cancel_sales_order(self, ctx, so_id):
        self.require(ctx, "manager", "write")
        with self.db.tx() as conn:
            so = conn.execute("SELECT * FROM sales_orders WHERE org_id=? AND id=?", (ctx["org_id"], so_id)).fetchone()
            if not so:
                raise ApiError(404, "sales order not found")
            if so["status"] in ("shipped", "cancelled"):
                raise ApiError(409, "sales order cannot be cancelled now")
            if so["paid_cents"]:
                raise ApiError(409, "refund payments before cancelling")
            conn.execute("UPDATE reservations SET status='released' WHERE sales_order_id=? AND status='active'", (so_id,))
            conn.execute("UPDATE sales_orders SET status='cancelled',version=version+1 WHERE id=?", (so_id,))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "sales_order.cancelled", "sales_order", so_id, {})
        return self.sales_order_detail(ctx, so_id)

    def record_payment(self, ctx, so_id, body):
        self.require(ctx, "staff", "write")
        amount = clean_int(body.get("amount_cents"), "amount_cents", 1)
        method = clean_text(body.get("method"), "method", max_len=60)
        reference = clean_text(body.get("reference"), "reference", max_len=120)
        try:
            with self.db.tx() as conn:
                so = conn.execute("SELECT * FROM sales_orders WHERE org_id=? AND id=?", (ctx["org_id"], so_id)).fetchone()
                if not so:
                    raise ApiError(404, "sales order not found")
                if so["status"] == "cancelled":
                    raise ApiError(409, "cancelled order cannot take payment")
                if so["paid_cents"] + amount > so["total_cents"]:
                    raise ApiError(409, "payment exceeds order balance")
                payment_id = conn.execute("INSERT INTO payments(org_id,sales_order_id,amount_cents,method,reference,created_by) VALUES(?,?,?,?,?,?)",
                                          (ctx["org_id"], so_id, amount, method, reference, ctx["user_id"])).lastrowid
                conn.execute("UPDATE sales_orders SET paid_cents=paid_cents+?,version=version+1 WHERE id=?", (amount, so_id))
                self.audit(conn, ctx["org_id"], ctx["user_id"], "payment.recorded", "payment", payment_id, {"sales_order_id": so_id, "amount_cents": amount, "method": method})
        except sqlite3.IntegrityError:
            raise ApiError(409, "payment reference already used")
        return self.sales_order_detail(ctx, so_id)

    # ---------- stocktake, reports, admin ----------
    def create_stocktake(self, ctx, body):
        self.require(ctx, "staff", "write")
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        self.get_org_row("warehouses", ctx["org_id"], warehouse_id)
        counts = body.get("counts")
        if not isinstance(counts, list) or not counts:
            raise ApiError(422, "counts are required")
        with self.db.tx() as conn:
            stocktake_id = conn.execute("INSERT INTO stocktakes(org_id,warehouse_id,created_by) VALUES(?,?,?)", (ctx["org_id"], warehouse_id, ctx["user_id"])).lastrowid
            balances = {b["id"]: b for b in self.batch_balances(conn, ctx["org_id"], warehouse_id=warehouse_id)}
            for item in counts:
                batch_id = clean_int(item.get("batch_id"), "batch_id", 1)
                counted = clean_int(item.get("counted_qty"), "counted_qty", 0, 1_000_000)
                batch = balances.get(batch_id)
                if not batch:
                    raise ApiError(404, "batch not found in warehouse")
                conn.execute("INSERT INTO stocktake_lines(org_id,stocktake_id,product_id,batch_id,expected_qty,counted_qty) VALUES(?,?,?,?,?,?)",
                             (ctx["org_id"], stocktake_id, batch["product_id"], batch_id, batch["on_hand"], counted))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "stocktake.created", "stocktake", stocktake_id, {"lines": len(counts)})
        return self.stocktake_detail(ctx, stocktake_id)

    def stocktake_detail(self, ctx, stocktake_id):
        self.require(ctx, "viewer", "read")
        row = self.get_org_row("stocktakes", ctx["org_id"], stocktake_id)
        row["lines"] = self.db.query("SELECT l.*,p.sku,p.name,b.lot,(l.counted_qty-l.expected_qty) AS variance FROM stocktake_lines l JOIN products p ON p.id=l.product_id JOIN batches b ON b.id=l.batch_id WHERE l.stocktake_id=?", (stocktake_id,))
        return row

    def approve_stocktake(self, ctx, stocktake_id):
        self.require(ctx, "manager", "write")
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM stocktakes WHERE org_id=? AND id=?", (ctx["org_id"], stocktake_id)).fetchone()
            if not row:
                raise ApiError(404, "stocktake not found")
            if row["status"] != "open":
                raise ApiError(409, "stocktake already closed")
            lines = conn.execute("SELECT * FROM stocktake_lines WHERE stocktake_id=?", (stocktake_id,)).fetchall()
            balances = {b["id"]: b for b in self.batch_balances(conn, ctx["org_id"], warehouse_id=row["warehouse_id"])}
            for line in lines:
                batch = balances[line["batch_id"]]
                delta = line["counted_qty"] - batch["on_hand"]
                if batch["available"] + delta < 0:
                    raise ApiError(409, "count would break an active reservation")
                if delta:
                    self.move_stock(conn, ctx, line["product_id"], row["warehouse_id"], line["batch_id"], delta, "stocktake", "stocktake", stocktake_id)
            conn.execute("UPDATE stocktakes SET status='approved',approved_by=?,approved_at=? WHERE id=?", (ctx["user_id"], iso(now()), stocktake_id))
            self.audit(conn, ctx["org_id"], ctx["user_id"], "stocktake.approved", "stocktake", stocktake_id, {})
        return self.stocktake_detail(ctx, stocktake_id)

    def dashboard(self, ctx):
        self.require(ctx, "viewer", "read")
        org_id = ctx["org_id"]
        stock = self.stock_summary(ctx, {})
        sales = self.db.one("SELECT COALESCE(SUM(total_cents),0) AS revenue,COALESCE(SUM(paid_cents),0) AS collected,COALESCE(SUM(cogs_cents),0) AS cogs,COUNT(*) AS orders FROM sales_orders WHERE org_id=? AND status<>'cancelled'", (org_id,))
        purchases = self.db.one("SELECT COALESCE(SUM(total_cents),0) AS total,COUNT(*) AS orders FROM purchase_orders WHERE org_id=? AND status<>'cancelled'", (org_id,))
        low = [x for x in stock["items"] if x["available"] <= x.get("reorder_level", 0)]
        expiry_limit = (date.today() + timedelta(days=30)).isoformat()
        expiring = [b for item in stock["items"] for b in item["batches"] if b["expiry_date"] and b["expiry_date"] <= expiry_limit and b["on_hand"] > 0]
        return {"stock_value_cents": stock["total_value_cents"], "total_units": stock["total_units"], "products": len(stock["items"]),
                "sales": sales, "purchases": purchases, "gross_margin_cents": sales["revenue"] - sales["cogs"],
                "outstanding_cents": sales["revenue"] - sales["collected"], "low_stock": low[:20], "expiring_soon": expiring[:20]}

    def reports(self, ctx, kind):
        self.require(ctx, "viewer", "read")
        org_id = ctx["org_id"]
        if kind == "valuation":
            return self.stock_summary(ctx, {})
        if kind == "movements":
            return {"items": self.db.query("SELECT m.*,p.sku,p.name,b.lot FROM movements m JOIN products p ON p.id=m.product_id JOIN batches b ON b.id=m.batch_id WHERE m.org_id=? ORDER BY m.id DESC LIMIT 500", (org_id,))}
        if kind == "sales_by_day":
            return {"items": self.db.query("SELECT substr(created_at,1,10) AS day,COUNT(*) AS orders,SUM(total_cents) AS revenue_cents,SUM(paid_cents) AS collected_cents,SUM(cogs_cents) AS cogs_cents FROM sales_orders WHERE org_id=? AND status<>'cancelled' GROUP BY day ORDER BY day", (org_id,))}
        if kind == "receivables":
            return {"items": self.db.query("SELECT s.id,s.total_cents,s.paid_cents,(s.total_cents-s.paid_cents) AS balance_cents,s.status,c.name AS customer_name FROM sales_orders s LEFT JOIN customers c ON c.id=s.customer_id WHERE s.org_id=? AND s.status<>'cancelled' AND s.total_cents>s.paid_cents ORDER BY s.id", (org_id,))}
        raise ApiError(404, "report not found")

    def import_products_csv(self, ctx, text):
        self.require(ctx, "manager", "write")
        reader = csv.DictReader(io.StringIO(text))
        required = {"sku", "name"}
        if not reader.fieldnames or not required.issubset({f.strip().lower() for f in reader.fieldnames}):
            raise ApiError(422, "csv needs sku and name columns")
        created, updated, errors = 0, 0, []
        with self.db.tx() as conn:
            for index, raw in enumerate(reader, start=2):
                row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
                try:
                    sku = clean_text(row.get("sku"), "sku", max_len=80)
                    name = clean_text(row.get("name"), "name", max_len=200)
                    cost = int(row.get("cost_cents") or 0); price = int(row.get("price_cents") or 0); reorder = int(row.get("reorder_level") or 0)
                    if min(cost, price, reorder) < 0:
                        raise ValueError("negative value")
                    existing = conn.execute("SELECT id FROM products WHERE org_id=? AND sku=?", (ctx["org_id"], sku)).fetchone()
                    if existing:
                        conn.execute("UPDATE products SET name=?,barcode=?,category=?,unit=?,cost_cents=?,price_cents=?,reorder_level=?,version=version+1 WHERE id=?",
                                     (name, row.get("barcode", ""), row.get("category", ""), row.get("unit") or "unit", cost, price, reorder, existing[0])); updated += 1
                    else:
                        conn.execute("INSERT INTO products(org_id,sku,barcode,name,category,unit,cost_cents,price_cents,reorder_level,track_expiry) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                     (ctx["org_id"], sku, row.get("barcode", ""), name, row.get("category", ""), row.get("unit") or "unit", cost, price, reorder, 1 if row.get("track_expiry") in ("1", "true", "yes") else 0)); created += 1
                except Exception as exc:
                    errors.append({"line": index, "error": str(exc)})
            self.audit(conn, ctx["org_id"], ctx["user_id"], "products.imported", "products", None, {"created": created, "updated": updated, "errors": len(errors)})
        return {"created": created, "updated": updated, "errors": errors}

    def verify_audit(self, ctx):
        self.require(ctx, "admin", "read")
        rows = self.db.query("SELECT * FROM audit_log WHERE org_id=? ORDER BY id", (ctx["org_id"],))
        prev = "0" * 64
        for row in rows:
            if row["prev_hash"] != prev:
                return {"valid": False, "broken_at": row["id"], "entries": len(rows)}
            if row.get("payload") and hashlib.sha256(row["payload"].encode()).hexdigest() != row["entry_hash"]:
                return {"valid": False, "broken_at": row["id"], "entries": len(rows)}
            prev = row["entry_hash"]
        return {"valid": True, "entries": len(rows), "head": prev}

    def seed_demo(self, environ):
        existing = self.db.one("SELECT u.id FROM users u WHERE u.email='demo@stockvault.local'")
        if existing:
            self.db.connect().execute("UPDATE memberships SET role='viewer' WHERE user_id=?", (existing["id"],))
            return self.login({"email": "demo@stockvault.local", "password": "DemoPass123!"}, environ)
        status, data, token = self.register({"org_name": "Demo Pharmacy and Stores", "name": "Demo Owner", "email": "demo@stockvault.local", "password": "DemoPass123!", "currency": "NGN", "tax_bps": 750}, environ)
        ctx = {"user_id": data["user"]["id"], "org_id": data["org"]["id"], "role": "owner", "scopes": ["read", "write", "admin"]}
        warehouse = self.create_simple(ctx, "warehouses", {"name": "Main Store", "code": "MAIN", "address": "Lagos"}, [("name","text",True),("code","text",True),("address","text",False)])
        warehouse2 = self.create_simple(ctx, "warehouses", {"name": "Branch Store", "code": "BRANCH", "address": "Abuja"}, [("name","text",True),("code","text",True),("address","text",False)])
        supplier = self.create_simple(ctx, "suppliers", {"name": "Sahel Medical Supply", "email": "sales@example.com"}, [("name","text",True),("email","text",False),("phone","text",False),("address","text",False),("tax_id","text",False)])
        customer = self.create_simple(ctx, "customers", {"name": "City Clinic", "email": "orders@example.com"}, [("name","text",True),("email","text",False),("phone","text",False),("address","text",False),("tax_id","text",False)])
        specs = [
            ("PARA500", "Paracetamol 500mg", "Medicine", 45000, 70000, 50, True),
            ("AMOX250", "Amoxicillin 250mg", "Medicine", 120000, 180000, 30, True),
            ("RICE50", "Rice 50kg", "Food", 6200000, 7200000, 10, False),
            ("OIL5", "Vegetable Oil 5L", "Food", 850000, 1050000, 20, True),
            ("GLOVE100", "Exam Gloves Box", "Supplies", 350000, 500000, 25, False),
        ]
        products = []
        for sku, name, category, cost, price, reorder, expiry in specs:
            products.append(self.create_simple(ctx, "products", {"sku": sku, "name": name, "category": category, "cost_cents": cost, "price_cents": price, "reorder_level": reorder, "track_expiry": expiry},
                [("sku","text",True),("barcode","text",False),("name","text",True),("category","text",False),("unit","text",False),("cost_cents","int",False),("price_cents","int",False),("reorder_level","int",False),("track_expiry","bool",False)]))
        po = self.create_purchase_order(ctx, {"supplier_id": supplier["id"], "warehouse_id": warehouse["id"], "lines": [{"product_id": p["id"], "qty": 120} for p in products]})
        self.receive_purchase_order(ctx, po["id"], {"lines": [{"line_id": line["id"], "qty": 120, "lot": "DEMO" + str(line["id"]), "expiry_date": (date.today() + timedelta(days=180)).isoformat()} for line in po["lines"]]})
        so = self.create_sales_order(ctx, {"customer_id": customer["id"], "warehouse_id": warehouse["id"], "lines": [{"product_id": products[0]["id"], "qty": 20}, {"product_id": products[2]["id"], "qty": 5}]})
        self.ship_sales_order(ctx, so["id"])
        self.record_payment(ctx, so["id"], {"amount_cents": so["total_cents"] // 2, "method": "transfer", "reference": "DEMO PAY 1"})
        self.db.connect().execute("UPDATE memberships SET role='viewer' WHERE user_id=?", (data["user"]["id"],))
        data["user"]["role"] = "viewer"
        data["demo"] = {"email": "demo@stockvault.local", "password": "DemoPass123!", "note": "Invented demo data only. Demo access is read only."}
        return status, data, token

    def process_outbox(self, ctx):
        self.require(ctx, "admin", "write")
        rows = self.db.query("""SELECT o.*,w.url,w.secret_cipher FROM outbox o JOIN webhooks w ON w.id=o.webhook_id
            WHERE o.org_id=? AND o.status='pending' AND o.next_at<=? ORDER BY o.id LIMIT 20""", (ctx["org_id"], iso(now())))
        sent, failed = 0, 0
        for row in rows:
            payload = row["payload"].encode()
            try:
                secret = decrypt_secret(row["secret_cipher"])
                parsed = urlparse(row["url"])
                infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
                addresses = []
                for info in infos:
                    address = info[4][0]
                    ip = ipaddress.ip_address(address)
                    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                        raise RuntimeError("webhook host resolves to a blocked address")
                    addresses.append(address)
                if not addresses:
                    raise RuntimeError("webhook host did not resolve")
                context = ssl.create_default_context()
                raw_socket = socket.create_connection((addresses[0], parsed.port or 443), timeout=5)
                tls_socket = context.wrap_socket(raw_socket, server_hostname=parsed.hostname)
                connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=5, context=context)
                connection.sock = tls_socket
                target = parsed.path or "/"
                if parsed.query:
                    target += "?" + parsed.query
                connection.request("POST", target, body=payload, headers={"Content-Type": "application/json", "X-StockVault-Signature": sign_payload(secret, payload), "X-StockVault-Event": row["event"], "Host": parsed.hostname})
                response = connection.getresponse()
                response.read()
                connection.close()
                if response.status >= 300:
                    raise RuntimeError("receiver returned " + str(response.status))
                self.db.connect().execute("UPDATE outbox SET status='sent',attempts=attempts+1 WHERE id=?", (row["id"],)); sent += 1
            except Exception as exc:
                attempts = row["attempts"] + 1
                status = "failed" if attempts >= 5 else "pending"
                next_at = iso(now() + timedelta(minutes=min(60, 2 ** attempts)))
                self.db.connect().execute("UPDATE outbox SET status=?,attempts=?,next_at=?,last_error=? WHERE id=?", (status, attempts, next_at, str(exc)[:300], row["id"])); failed += 1
        return {"sent": sent, "failed": failed, "checked": len(rows)}

    def validate_webhook_url(self, url):
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ApiError(422, "webhook url must use https")
        host = parsed.hostname.lower()
        if host in ("localhost",) or host.endswith(".local"):
            raise ApiError(422, "webhook host is not allowed")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ApiError(422, "webhook host is not allowed")
        except ValueError:
            pass
        return url

    # ---------- HTTP ----------
    def handle(self, method, path, query, body, environ):
        if path == "/api/health":
            return 200, {"status": "ok", "service": "StockVault", "version": "2.0.0"}
        if path == "/api/openapi.json":
            from .openapi import build_openapi
            return 200, build_openapi()
        if path == "/api/ready":
            self.db.one("SELECT 1 AS ok")
            return 200, {"status": "ready", "database": "ok"}
        if path == "/api/metrics":
            return 200, {"requests": self.requests, "errors": self.errors, "uptime_seconds": int(time.time() - self.started)}
        if method == "POST" and path == "/api/register":
            status, data, token = self.register(body, environ); return status, data, token
        if method == "POST" and path == "/api/login":
            status, data, token = self.login(body, environ); return status, data, token
        if method == "POST" and path == "/api/demo":
            status, data, token = self.seed_demo(environ); return status, data, token
        if method == "POST" and path == "/api/invites/accept":
            token_value = clean_text(body.get("token"), "token", max_len=300)
            name = clean_text(body.get("name"), "name")
            password = clean_text(body.get("password"), "password", max_len=200)
            if len(password) < 10:
                raise ApiError(422, "password must be at least 10 characters")
            with self.db.tx() as conn:
                invite = conn.execute("SELECT * FROM invites WHERE token_hash=? AND accepted_at IS NULL AND expires_at>?", (token_hash(token_value), iso(now()))).fetchone()
                if not invite:
                    raise ApiError(404, "invite is invalid or expired")
                user = conn.execute("SELECT * FROM users WHERE email=?", (invite["email"],)).fetchone()
                if user:
                    user_id = user["id"]
                else:
                    user_id = conn.execute("INSERT INTO users(email,name,password_hash) VALUES(?,?,?)", (invite["email"], name, hash_password(password))).lastrowid
                conn.execute("INSERT OR REPLACE INTO memberships(org_id,user_id,role) VALUES(?,?,?)", (invite["org_id"], user_id, invite["role"]))
                conn.execute("UPDATE invites SET accepted_at=? WHERE id=?", (iso(now()), invite["id"]))
                self.audit(conn, invite["org_id"], user_id, "member.joined", "user", user_id, {"role": invite["role"]})
                session = self.create_session(conn, user_id, invite["org_id"], environ)
            return 201, {"joined": True, "org_id": invite["org_id"], "role": invite["role"]}, session

        ctx = self.authenticate(environ)
        for namespace, service in self.extensions.items():
            prefix = "/api/" + namespace
            if path == prefix or path.startswith(prefix + "/"):
                if namespace == "platformops":
                    result = service.handle(method, path, query, body, ctx=ctx, environ=environ)
                else:
                    route = path + "/dashboard" if namespace == "finance" and path == prefix and method == "GET" else path
                    result = service.handle(ctx, method, route, query, body)
                if result is None:
                    raise ApiError(404, "route not found")
                return result
        if method == "GET" and path == "/api/me":
            org = self.db.one("SELECT * FROM orgs WHERE id=?", (ctx["org_id"],))
            return 200, {"user": {"id": ctx["user_id"], "email": ctx["email"], "name": ctx["name"], "role": ctx["role"]}, "org": org}
        if method == "POST" and path == "/api/logout":
            if ctx.get("session_token"):
                self.db.connect().execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(ctx["session_token"]),))
            return 200, {"signed_out": True}, ""
        if method == "POST" and path == "/api/password":
            self.require(ctx, "viewer", "write")
            current = clean_text(body.get("current_password"), "current_password", max_len=200)
            new = clean_text(body.get("new_password"), "new_password", max_len=200)
            if len(new) < 10:
                raise ApiError(422, "password must be at least 10 characters")
            user = self.db.one("SELECT * FROM users WHERE id=?", (ctx["user_id"],))
            if not verify_password(current, user["password_hash"]):
                raise ApiError(401, "current password is wrong")
            with self.db.tx() as conn:
                conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), ctx["user_id"]))
                conn.execute("DELETE FROM sessions WHERE user_id=?", (ctx["user_id"],))
                self.audit(conn, ctx["org_id"], ctx["user_id"], "user.password_changed", "user", ctx["user_id"], {})
            return 200, {"changed": True, "sign_in_again": True}, ""

        simple = {
            "warehouses": ([("name","text",True),("code","text",True),("address","text",False),("active","bool",False)], ["name", "code"]),
            "products": ([("sku","text",True),("barcode","text",False),("name","text",True),("category","text",False),("unit","text",False),("cost_cents","int",False),("price_cents","int",False),("reorder_level","int",False),("track_expiry","bool",False),("active","bool",False)], ["sku", "barcode", "name", "category"]),
            "suppliers": ([("name","text",True),("email","text",False),("phone","text",False),("address","text",False),("tax_id","text",False),("active","bool",False)], ["name", "email"]),
            "customers": ([("name","text",True),("email","text",False),("phone","text",False),("address","text",False),("tax_id","text",False),("active","bool",False)], ["name", "email"]),
        }
        match = re.match(r"^/api/(warehouses|products|suppliers|customers)(?:/(\d+))?$", path)
        if match:
            table, row_id = match.group(1), match.group(2)
            fields, search = simple[table]
            if method == "GET" and not row_id:
                return 200, self.list_simple(ctx, table, query, search)
            if method == "POST" and not row_id:
                return 201, self.create_simple(ctx, table, body, fields)
            if method == "GET" and row_id:
                self.require(ctx, "viewer", "read"); return 200, self.get_org_row(table, ctx["org_id"], int(row_id))
            if method == "PATCH" and row_id:
                return 200, self.update_simple(ctx, table, int(row_id), body, fields)

        if method == "GET" and path == "/api/dashboard":
            return 200, self.dashboard(ctx)
        if method == "GET" and path == "/api/stock":
            return 200, self.stock_summary(ctx, query)
        if method == "POST" and path == "/api/stock/receive":
            return 201, self.receive_stock(ctx, body)
        if method == "POST" and path == "/api/stock/adjust":
            return 200, self.adjust_stock(ctx, body)
        if method == "POST" and path == "/api/stock/transfer":
            return 201, self.transfer_stock(ctx, body)
        if method == "GET" and path == "/api/purchase_orders":
            self.require(ctx, "viewer", "read"); limit, offset = self.pagination(query)
            return 200, {"items": self.db.query("SELECT p.*,s.name AS supplier_name,w.name AS warehouse_name FROM purchase_orders p JOIN suppliers s ON s.id=p.supplier_id JOIN warehouses w ON w.id=p.warehouse_id WHERE p.org_id=? ORDER BY p.id DESC LIMIT ? OFFSET ?", (ctx["org_id"], limit, offset))}
        if method == "POST" and path == "/api/purchase_orders":
            return 201, self.create_purchase_order(ctx, body)
        m = re.match(r"^/api/purchase_orders/(\d+)(?:/(receive|cancel))?$", path)
        if m:
            po_id, action = int(m.group(1)), m.group(2)
            if method == "GET" and not action: return 200, self.purchase_order_detail(ctx, po_id)
            if method == "POST" and action == "receive": return 200, self.receive_purchase_order(ctx, po_id, body)
            if method == "POST" and action == "cancel": return 200, self.cancel_purchase_order(ctx, po_id)
        if method == "GET" and path == "/api/sales_orders":
            self.require(ctx, "viewer", "read"); limit, offset = self.pagination(query)
            return 200, {"items": self.db.query("SELECT s.*,c.name AS customer_name,w.name AS warehouse_name FROM sales_orders s LEFT JOIN customers c ON c.id=s.customer_id JOIN warehouses w ON w.id=s.warehouse_id WHERE s.org_id=? ORDER BY s.id DESC LIMIT ? OFFSET ?", (ctx["org_id"], limit, offset))}
        if method == "POST" and path == "/api/sales_orders":
            return 201, self.create_sales_order(ctx, body)
        m = re.match(r"^/api/sales_orders/(\d+)(?:/(ship|cancel|payments))?$", path)
        if m:
            so_id, action = int(m.group(1)), m.group(2)
            if method == "GET" and not action: return 200, self.sales_order_detail(ctx, so_id)
            if method == "POST" and action == "ship": return 200, self.ship_sales_order(ctx, so_id)
            if method == "POST" and action == "cancel": return 200, self.cancel_sales_order(ctx, so_id)
            if method == "POST" and action == "payments": return 201, self.record_payment(ctx, so_id, body)
        if method == "POST" and path == "/api/stocktakes":
            return 201, self.create_stocktake(ctx, body)
        m = re.match(r"^/api/stocktakes/(\d+)(?:/(approve))?$", path)
        if m:
            if method == "GET" and not m.group(2): return 200, self.stocktake_detail(ctx, int(m.group(1)))
            if method == "POST" and m.group(2) == "approve": return 200, self.approve_stocktake(ctx, int(m.group(1)))
        m = re.match(r"^/api/reports/([a-z_]+)$", path)
        if method == "GET" and m:
            return 200, self.reports(ctx, m.group(1))
        if method == "POST" and path == "/api/import/products":
            return 200, self.import_products_csv(ctx, body.get("csv", "") if isinstance(body, dict) else "")
        if method == "GET" and path == "/api/audit/verify":
            return 200, self.verify_audit(ctx)
        if method == "GET" and path == "/api/audit":
            self.require(ctx, "admin", "read"); limit, offset = self.pagination(query)
            return 200, {"items": self.db.query("SELECT * FROM audit_log WHERE org_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (ctx["org_id"], limit, offset))}
        if method == "GET" and path == "/api/members":
            self.require(ctx, "admin", "read")
            return 200, {"items": self.db.query("SELECT m.role,u.id,u.email,u.name FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=? ORDER BY m.id", (ctx["org_id"],))}
        if method == "POST" and path == "/api/invites":
            self.require(ctx, "admin", "write")
            email = clean_email(body.get("email")); role = clean_text(body.get("role") or "staff", "role")
            if role not in ROLE_RANK or role == "owner":
                raise ApiError(422, "role is not allowed")
            token = new_token("inv_")
            with self.db.tx() as conn:
                invite_id = conn.execute("INSERT INTO invites(token_hash,org_id,email,role,expires_at,created_by) VALUES(?,?,?,?,?,?)",
                                         (token_hash(token), ctx["org_id"], email, role, iso(now() + timedelta(days=7)), ctx["user_id"])).lastrowid
                self.audit(conn, ctx["org_id"], ctx["user_id"], "member.invited", "invite", invite_id, {"email": email, "role": role})
            return 201, {"invite_id": invite_id, "email": email, "role": role, "token": token, "expires_in_days": 7}
        if method == "GET" and path == "/api/tokens":
            self.require(ctx, "admin", "read")
            return 200, {"items": self.db.query("SELECT id,name,scopes,expires_at,revoked_at,last_used_at,created_at FROM api_tokens WHERE org_id=? ORDER BY id DESC", (ctx["org_id"],))}
        if method == "POST" and path == "/api/tokens":
            self.require(ctx, "admin", "write")
            name = clean_text(body.get("name"), "name")
            scopes = body.get("scopes") or ["read"]
            if not isinstance(scopes, list) or not scopes or any(s not in ("read", "write", "admin") for s in scopes):
                raise ApiError(422, "scopes are not valid")
            token = new_token("svk_")
            with self.db.tx() as conn:
                token_id = conn.execute("INSERT INTO api_tokens(token_hash,org_id,user_id,name,scopes) VALUES(?,?,?,?,?)",
                                        (token_hash(token), ctx["org_id"], ctx["user_id"], name, ",".join(scopes))).lastrowid
                self.audit(conn, ctx["org_id"], ctx["user_id"], "token.created", "api_token", token_id, {"name": name, "scopes": scopes})
            return 201, {"token_id": token_id, "token": token, "scopes": scopes, "note": "Copy it now. It will not be shown again."}
        m = re.match(r"^/api/tokens/(\d+)/revoke$", path)
        if method == "POST" and m:
            self.require(ctx, "admin", "write")
            with self.db.tx() as conn:
                cur = conn.execute("UPDATE api_tokens SET revoked_at=? WHERE org_id=? AND id=? AND revoked_at IS NULL", (iso(now()), ctx["org_id"], int(m.group(1))))
                if not cur.rowcount: raise ApiError(404, "token not found")
                self.audit(conn, ctx["org_id"], ctx["user_id"], "token.revoked", "api_token", int(m.group(1)), {})
            return 200, {"revoked": True}
        if method == "GET" and path == "/api/webhooks":
            self.require(ctx, "admin", "read")
            return 200, {"items": self.db.query("SELECT id,url,events,active,created_at FROM webhooks WHERE org_id=? ORDER BY id DESC", (ctx["org_id"],))}
        if method == "POST" and path == "/api/webhooks":
            self.require(ctx, "admin", "write")
            url = self.validate_webhook_url(clean_text(body.get("url"), "url", max_len=500))
            events = clean_text(body.get("events") or "*", "events", max_len=500)
            secret = new_token("whsec_")
            with self.db.tx() as conn:
                hook_id = conn.execute("INSERT INTO webhooks(org_id,url,secret_cipher,events) VALUES(?,?,?,?)", (ctx["org_id"], url, encrypt_secret(secret), events)).lastrowid
                self.audit(conn, ctx["org_id"], ctx["user_id"], "webhook.created", "webhook", hook_id, {"url": url, "events": events})
            return 201, {"webhook_id": hook_id, "url": url, "events": events, "secret": secret}
        if method == "POST" and path == "/api/outbox/process":
            return 200, self.process_outbox(ctx)
        if method == "GET" and path == "/api/export/stock.csv":
            self.require(ctx, "viewer", "read")
            stock = self.stock_summary(ctx, {})
            out = io.StringIO(); writer = csv.writer(out)
            writer.writerow(["sku", "name", "on_hand", "reserved", "available", "value_cents"])
            for item in stock["items"]:
                writer.writerow([item["sku"], item["name"], item["on_hand"], item["reserved"], item["available"], item["value_cents"]])
            return 200, {"csv": out.getvalue(), "content_type": "text/csv"}
        raise ApiError(404, "route not found")

    def wsgi(self, environ, start_response):
        self.requests += 1
        request_id = secrets.token_hex(8)
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        query = parse_qs(environ.get("QUERY_STRING", ""))
        headers = [("X-Request-Id", request_id), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                   ("Referrer-Policy", "no-referrer"), ("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'")]
        idem_reserved = None
        try:
            if not path.startswith("/api/"):
                return self.serve_static(path, start_response, headers)
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if length > MAX_BODY:
                raise ApiError(413, "request body is too large")
            raw = environ["wsgi.input"].read(length) if length else b""
            body = {}
            if raw:
                try:
                    body = json.loads(raw.decode())
                except Exception:
                    raise ApiError(422, "body must be valid json")
                if not isinstance(body, dict):
                    raise ApiError(422, "body must be a json object")
            # idempotency for money and stock writes
            idem_key = environ.get("HTTP_IDEMPOTENCY_KEY", "").strip()
            ctx_for_idem = None
            if method == "POST" and idem_key and path not in ("/api/login", "/api/register", "/api/demo"):
                ctx_for_idem = self.authenticate(environ)
                request_hash = hashlib.sha256((method + path + raw.decode(errors="ignore")).encode()).hexdigest()
                existing = self.db.one("SELECT * FROM idempotency_keys WHERE org_id=? AND idem_key=? AND endpoint=?", (ctx_for_idem["org_id"], idem_key, path))
                if existing and existing["response_status"] == 0 and existing["created_at"] < iso(now() - timedelta(minutes=10)):
                    self.db.connect().execute("DELETE FROM idempotency_keys WHERE org_id=? AND idem_key=? AND endpoint=? AND response_status=0", (ctx_for_idem["org_id"], idem_key, path))
                    existing = None
                if existing:
                    if existing["request_hash"] != request_hash:
                        raise ApiError(409, "idempotency key was used with a different request")
                    if existing["response_status"] == 0:
                        raise ApiError(409, "request with this idempotency key is still running")
                    payload = existing["response_body"].encode()
                    start_response("%d OK" % existing["response_status"], headers + [("Content-Type", "application/json"), ("Content-Length", str(len(payload)))])
                    return [payload]
                try:
                    self.db.connect().execute("INSERT INTO idempotency_keys(org_id,idem_key,endpoint,request_hash,response_status,response_body) VALUES(?,?,?,?,0,'{}')",
                                              (ctx_for_idem["org_id"], idem_key, path, request_hash))
                    idem_reserved = (ctx_for_idem["org_id"], idem_key, path)
                except sqlite3.IntegrityError:
                    raise ApiError(409, "request with this idempotency key is still running")
            result = self.handle(method, path, query, body, environ)
            status, data = result[0], result[1]
            session_token = result[2] if len(result) > 2 else None
            if isinstance(data, dict) and data.get("content_type") == "text/csv":
                payload = data["csv"].encode(); content_type = "text/csv; charset=utf-8"
            else:
                payload = json.dumps(data).encode(); content_type = "application/json"
            if idem_reserved:
                if status < 300:
                    self.db.connect().execute("UPDATE idempotency_keys SET response_status=?,response_body=? WHERE org_id=? AND idem_key=? AND endpoint=?",
                                              (status, payload.decode(), idem_reserved[0], idem_reserved[1], idem_reserved[2]))
                else:
                    self.db.connect().execute("DELETE FROM idempotency_keys WHERE org_id=? AND idem_key=? AND endpoint=? AND response_status=0", idem_reserved)
                idem_reserved = None
            if session_token is not None:
                if session_token:
                    secure = "; Secure" if environ.get("HTTP_X_FORWARDED_PROTO") == "https" or environ.get("wsgi.url_scheme") == "https" else ""
                    headers.append(("Set-Cookie", "sv_session=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=1209600%s" % (session_token, secure)))
                else:
                    headers.append(("Set-Cookie", "sv_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"))
            start_response("%d %s" % (status, "OK" if status < 300 else "Error"), headers + [("Content-Type", content_type), ("Content-Length", str(len(payload)))])
            return [payload]
        except ApiError as exc:
            if idem_reserved:
                self.db.connect().execute("DELETE FROM idempotency_keys WHERE org_id=? AND idem_key=? AND endpoint=? AND response_status=0", idem_reserved)
            self.errors += 1
            payload = json.dumps({"error": exc.message, "code": exc.code, "request_id": request_id}).encode()
            start_response("%d Error" % exc.status, headers + [("Content-Type", "application/json"), ("Content-Length", str(len(payload)))])
            return [payload]
        except Exception as exc:
            if idem_reserved:
                self.db.connect().execute("DELETE FROM idempotency_keys WHERE org_id=? AND idem_key=? AND endpoint=? AND response_status=0", idem_reserved)
            self.errors += 1
            payload = json.dumps({"error": "internal error", "request_id": request_id}).encode()
            start_response("500 Error", headers + [("Content-Type", "application/json"), ("Content-Length", str(len(payload)))])
            return [payload]

    def serve_static(self, path, start_response, headers):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
        media = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "media")
        routes = {"/": (root, "index.html", "text/html; charset=utf-8"), "/app.js": (root, "app.js", "text/javascript"),
                  "/styles.css": (root, "styles.css", "text/css"),
                  "/platform.js": (root, "platform.js", "text/javascript"),
                  "/platform.css": (root, "platform.css", "text/css"), "/cover.webp": (media, "cover.webp", "image/webp"), "/cover.jpg": (media, "cover.jpg", "image/jpeg")}
        if path not in routes:
            payload = b"Not found"
            start_response("404 Error", headers + [("Content-Type", "text/plain"), ("Content-Length", str(len(payload)))])
            return [payload]
        folder, name, content_type = routes[path]
        with open(os.path.join(folder, name), "rb") as handle:
            payload = handle.read()
        start_response("200 OK", headers + [("Content-Type", content_type), ("Content-Length", str(len(payload))), ("Cache-Control", "public, max-age=300")])
        return [payload]

def create_app(db_path=None):
    return App(db_path).wsgi

application = None
def get_application():
    global application
    if application is None:
        application = create_app(os.environ.get("STOCKVAULT_DB") or ("/tmp/stockvault.db" if os.environ.get("VERCEL") else "stockvault.db"))
    return application

def app(environ, start_response):
    return get_application()(environ, start_response)

if __name__ == "__main__":
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer, make_server
    class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True
    port = int(os.environ.get("PORT", "8000"))
    print("StockVault listening on port", port)
    make_server("0.0.0.0", port, app, server_class=ThreadingWSGIServer).serve_forever()
