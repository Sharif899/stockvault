import io, json, os, sqlite3, sys, tempfile, threading, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stockvault.app import App

class Client:
    def __init__(self, app):
        self.app = app
        self.cookie = ""
    def call(self, method, path, body=None, headers=None):
        raw = json.dumps(body or {}).encode() if method in ("POST", "PATCH") else b""
        environ = {"REQUEST_METHOD": method, "PATH_INFO": path.split("?")[0], "QUERY_STRING": path.split("?", 1)[1] if "?" in path else "",
                   "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw), "REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "tests"}
        if self.cookie:
            environ["HTTP_COOKIE"] = self.cookie
        for k, v in (headers or {}).items():
            environ["HTTP_" + k.upper().replace("-", "_")] = v
        captured = {}
        def start(status, hdrs):
            captured["status"] = int(status.split()[0]); captured["headers"] = dict(hdrs)
        payload = b"".join(self.app.wsgi(environ, start))
        if "Set-Cookie" in captured["headers"]:
            self.cookie = captured["headers"]["Set-Cookie"].split(";")[0]
        try:
            data = json.loads(payload.decode())
        except Exception:
            data = {"raw": payload.decode(errors="ignore")}
        return captured["status"], data, captured["headers"]

class StockVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        self.c = Client(self.app)
        status, data, _ = self.c.call("POST", "/api/register", {"org_name": "Acme Stores", "name": "Owner", "email": "owner@example.com", "password": "StrongPass123", "tax_bps": 1000})
        self.assertEqual(status, 201, data)
        _, self.warehouse, _ = self.c.call("POST", "/api/warehouses", {"name": "Main", "code": "MAIN"})
        _, self.warehouse2, _ = self.c.call("POST", "/api/warehouses", {"name": "Branch", "code": "BR"})
        _, self.supplier, _ = self.c.call("POST", "/api/suppliers", {"name": "Supplier"})
        _, self.customer, _ = self.c.call("POST", "/api/customers", {"name": "Customer"})
        _, self.product, _ = self.c.call("POST", "/api/products", {"sku": "MED1", "name": "Medicine", "cost_cents": 500, "price_cents": 900, "reorder_level": 5, "track_expiry": True})
    def tearDown(self):
        self.app.db.connect().close()
        self.tmp.cleanup()
    def receive(self, qty=100, lot="L1", expiry="2030-01-01"):
        status, data, _ = self.c.call("POST", "/api/stock/receive", {"product_id": self.product["id"], "warehouse_id": self.warehouse["id"], "qty": qty, "lot": lot, "expiry_date": expiry})
        self.assertEqual(status, 201, data)
        return data
    def test_health_and_me(self):
        self.assertEqual(self.c.call("GET", "/api/health")[1]["status"], "ok")
        self.assertEqual(self.c.call("GET", "/api/me")[1]["user"]["role"], "owner")
    def test_password_not_stored_plain_and_login(self):
        row = self.app.db.one("SELECT password_hash FROM users WHERE email='owner@example.com'")
        self.assertNotIn("StrongPass123", row["password_hash"])
        other = Client(self.app)
        self.assertEqual(other.call("POST", "/api/login", {"email": "owner@example.com", "password": "wrong password"})[0], 401)
        self.assertEqual(other.call("POST", "/api/login", {"email": "owner@example.com", "password": "StrongPass123"})[0], 200)
    def test_tenant_isolation(self):
        other = Client(self.app)
        other.call("POST", "/api/register", {"org_name": "Other", "name": "Other", "email": "other@example.com", "password": "StrongPass123"})
        self.assertEqual(other.call("GET", "/api/products/" + str(self.product["id"]))[0], 404)
        self.assertEqual(other.call("GET", "/api/products")[1]["total"], 0)
    def test_duplicate_sku_rejected(self):
        self.assertEqual(self.c.call("POST", "/api/products", {"sku": "MED1", "name": "Copy"})[0], 409)
    def test_receive_and_stock_value(self):
        self.receive(40)
        status, stock, _ = self.c.call("GET", "/api/stock")
        item = stock["items"][0]
        self.assertEqual((item["on_hand"], item["available"], item["value_cents"]), (40, 40, 20000))
    def test_fefo_reservation_and_ship_cogs(self):
        self.receive(10, "LATE", "2031-01-01")
        self.receive(10, "EARLY", "2030-01-01")
        status, order, _ = self.c.call("POST", "/api/sales_orders", {"customer_id": self.customer["id"], "warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 12}]})
        self.assertEqual(status, 201, order)
        reservations = self.app.db.query("SELECT b.lot,r.qty FROM reservations r JOIN batches b ON b.id=r.batch_id ORDER BY r.id")
        self.assertEqual([(r["lot"], r["qty"]) for r in reservations], [("EARLY", 10), ("LATE", 2)])
        status, shipped, _ = self.c.call("POST", "/api/sales_orders/%d/ship" % order["id"], {})
        self.assertEqual(shipped["cogs_cents"], 6000)
        stock = self.c.call("GET", "/api/stock")[1]["items"][0]
        self.assertEqual((stock["on_hand"], stock["reserved"], stock["available"]), (8, 0, 8))
    def test_expired_stock_not_reserved(self):
        self.receive(10, "OLD", "2020-01-01")
        status, data, _ = self.c.call("POST", "/api/sales_orders", {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 1}]})
        self.assertEqual(status, 409)
    def test_oversell_rejected_and_rolled_back(self):
        self.receive(5)
        status, _, _ = self.c.call("POST", "/api/sales_orders", {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 6}]})
        self.assertEqual(status, 409)
        self.assertEqual(self.c.call("GET", "/api/sales_orders")[1]["items"], [])
    def test_order_money_tax_discount_payment_balance(self):
        self.receive(20)
        status, order, _ = self.c.call("POST", "/api/sales_orders", {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 10, "discount_bps": 1000}]})
        self.assertEqual((order["subtotal_cents"], order["discount_cents"], order["tax_cents"], order["total_cents"]), (9000, 900, 810, 8910))
        status, paid, _ = self.c.call("POST", "/api/sales_orders/%d/payments" % order["id"], {"amount_cents": 4000, "method": "card", "reference": "PAY1"})
        self.assertEqual((paid["balance_cents"], paid["payment_status"]), (4910, "partly_paid"))
        self.assertEqual(self.c.call("POST", "/api/sales_orders/%d/payments" % order["id"], {"amount_cents": 5000, "method": "card", "reference": "PAY2"})[0], 409)
        self.assertEqual(self.c.call("POST", "/api/sales_orders/%d/payments" % order["id"], {"amount_cents": 4910, "method": "card", "reference": "PAY1"})[0], 409)
    def test_purchase_order_partial_receive(self):
        status, po, _ = self.c.call("POST", "/api/purchase_orders", {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 30, "unit_cost_cents": 450}]})
        self.assertEqual((po["subtotal_cents"], po["tax_cents"], po["total_cents"]), (13500, 1350, 14850))
        line = po["lines"][0]
        status, partly, _ = self.c.call("POST", "/api/purchase_orders/%d/receive" % po["id"], {"lines": [{"line_id": line["id"], "qty": 10, "lot": "POA", "expiry_date": "2030-06-01"}]})
        self.assertEqual(partly["status"], "partly_received")
        self.assertEqual(self.c.call("POST", "/api/purchase_orders/%d/receive" % po["id"], {"lines": [{"line_id": line["id"], "qty": 21}]})[0], 409)
        status, done, _ = self.c.call("POST", "/api/purchase_orders/%d/receive" % po["id"], {"lines": [{"line_id": line["id"], "qty": 20, "lot": "POB", "expiry_date": "2030-07-01"}]})
        self.assertEqual(done["status"], "received")
    def test_transfer_atomic(self):
        batch = self.receive(20)
        status, data, _ = self.c.call("POST", "/api/stock/transfer", {"from_warehouse_id": self.warehouse["id"], "to_warehouse_id": self.warehouse2["id"], "lines": [{"batch_id": batch["batch_id"], "qty": 7}]})
        self.assertEqual(status, 201, data)
        main = self.c.call("GET", "/api/stock?warehouse_id=" + str(self.warehouse["id"]))[1]["items"][0]
        branch = self.c.call("GET", "/api/stock?warehouse_id=" + str(self.warehouse2["id"]))[1]["items"][0]
        self.assertEqual((main["on_hand"], branch["on_hand"]), (13, 7))
    def test_adjustment_and_ledger_immutable(self):
        batch = self.receive(10)
        self.assertEqual(self.c.call("POST", "/api/stock/adjust", {"batch_id": batch["batch_id"], "delta": -3, "reason": "damaged"})[0], 200)
        with self.assertRaises(sqlite3.IntegrityError):
            self.app.db.connect().execute("UPDATE movements SET delta=99 WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.app.db.connect().execute("DELETE FROM movements WHERE id=1")
    def test_stocktake_approve(self):
        batch = self.receive(10)
        status, take, _ = self.c.call("POST", "/api/stocktakes", {"warehouse_id": self.warehouse["id"], "counts": [{"batch_id": batch["batch_id"], "counted_qty": 8}]})
        self.assertEqual(take["lines"][0]["variance"], -2)
        self.assertEqual(self.c.call("POST", "/api/stocktakes/%d/approve" % take["id"], {})[1]["status"], "approved")
        self.assertEqual(self.c.call("GET", "/api/stock")[1]["items"][0]["on_hand"], 8)
    def test_cancel_releases_reservation(self):
        self.receive(10)
        order = self.c.call("POST", "/api/sales_orders", {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 4}]})[1]
        self.assertEqual(self.c.call("GET", "/api/stock")[1]["items"][0]["available"], 6)
        self.c.call("POST", "/api/sales_orders/%d/cancel" % order["id"], {})
        self.assertEqual(self.c.call("GET", "/api/stock")[1]["items"][0]["available"], 10)
    def test_invite_rbac_and_token_scopes(self):
        invite = self.c.call("POST", "/api/invites", {"email": "viewer@example.com", "role": "viewer"})[1]
        viewer = Client(self.app)
        self.assertEqual(viewer.call("POST", "/api/invites/accept", {"token": invite["token"], "name": "Viewer", "password": "StrongPass123"})[0], 201)
        self.assertEqual(viewer.call("GET", "/api/products")[0], 200)
        self.assertEqual(viewer.call("POST", "/api/products", {"sku": "X1", "name": "No"})[0], 403)
        token = self.c.call("POST", "/api/tokens", {"name": "read only", "scopes": ["read"]})[1]["token"]
        api = Client(self.app)
        self.assertEqual(api.call("GET", "/api/products", headers={"Authorization": "Bearer " + token})[0], 200)
        self.assertEqual(api.call("POST", "/api/products", {"sku": "X2", "name": "No"}, headers={"Authorization": "Bearer " + token})[0], 403)
    def test_idempotency(self):
        self.receive(10)
        body = {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 2}]}
        first = self.c.call("POST", "/api/sales_orders", body, headers={"Idempotency-Key": "order123"})
        second = self.c.call("POST", "/api/sales_orders", body, headers={"Idempotency-Key": "order123"})
        self.assertEqual(first[1]["id"], second[1]["id"])
        self.assertEqual(len(self.c.call("GET", "/api/sales_orders")[1]["items"]), 1)
        changed = {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 3}]}
        self.assertEqual(self.c.call("POST", "/api/sales_orders", changed, headers={"Idempotency-Key": "order123"})[0], 409)
    def test_audit_chain_and_webhook_outbox(self):
        hook = self.c.call("POST", "/api/webhooks", {"url": "https://example.com/hook", "events": "stock.received"})
        self.assertEqual(hook[0], 201, hook)
        self.receive(3)
        self.assertEqual(self.c.call("GET", "/api/audit/verify")[1]["valid"], True)
        outbox = self.app.db.query("SELECT * FROM outbox WHERE event='stock.received'")
        self.assertEqual(len(outbox), 1)
        self.assertEqual(self.c.call("POST", "/api/webhooks", {"url": "https://127.0.0.1/hook"})[0], 422)
    def test_invented_supplier_csv(self):
        path = os.path.join(os.path.dirname(__file__), "fixtures", "invented_supplier.csv")
        with open(path, encoding="utf-8", newline="") as fixture:
            payload = {"csv": fixture.read()}

        status, result, _ = self.c.call("POST", "/api/import/products", payload)
        self.assertEqual(status, 200)
        self.assertEqual(result, {"created": 2, "updated": 0, "errors": []})

        products = {p["sku"]: p for p in self.c.call("GET", "/api/products")[1]["items"]}
        notebook = products["DEMO101"]
        self.assertEqual(notebook["name"], "Practice Notebook, Blue")
        self.assertEqual(notebook["barcode"], "00001234")
        self.assertEqual((notebook["cost_cents"], notebook["price_cents"]), (325, 599))
        self.assertEqual(products["DEMO102"]["unit"], "box")
        self.assertEqual(products["DEMO102"]["reorder_level"], 3)

    def test_csv_import_reports(self):
        result = self.c.call("POST", "/api/import/products", {"csv": "sku,name,cost_cents,price_cents,reorder_level\nA1,Apple,100,150,2\nMED1,Medicine Updated,550,950,6\n"})[1]
        self.assertEqual((result["created"], result["updated"]), (1, 1))
        self.receive(10)
        self.assertIn("MED1", [x["sku"] for x in self.c.call("GET", "/api/reports/valuation")[1]["items"]])
        self.assertTrue(self.c.call("GET", "/api/reports/movements")[1]["items"])
    def test_optimistic_concurrency(self):
        status, updated, _ = self.c.call("PATCH", "/api/products/" + str(self.product["id"]), {"name": "Medicine Plus", "version": self.product["version"]})
        self.assertEqual(status, 200)
        self.assertEqual(self.c.call("PATCH", "/api/products/" + str(self.product["id"]), {"name": "Stale", "version": self.product["version"]})[0], 409)
    def test_concurrent_reservations_do_not_oversell(self):
        self.receive(10)
        results = []
        def buy():
            client = Client(self.app); client.cookie = self.c.cookie
            results.append(client.call("POST", "/api/sales_orders", {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 6}]})[0])
        threads = [threading.Thread(target=buy) for _ in range(4)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(sorted(results), [201, 409, 409, 409])
        self.assertEqual(self.c.call("GET", "/api/stock")[1]["items"][0]["available"], 4)
    def test_demo_seed(self):
        fresh = App(os.path.join(self.tmp.name, "demo.db"))
        client = Client(fresh)
        status, data, _ = client.call("POST", "/api/demo", {})
        self.assertEqual(status, 201, data)
        dash = client.call("GET", "/api/dashboard")[1]
        self.assertGreater(dash["stock_value_cents"], 0)
        self.assertGreater(dash["sales"]["revenue"], 0)
        self.assertEqual(client.call("POST", "/api/products", {"sku": "HACK1", "name": "No"})[0], 403)
    def test_security_headers_and_static(self):
        status, data, headers = self.c.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("StockVault", data["raw"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])

if __name__ == "__main__":
    unittest.main()
