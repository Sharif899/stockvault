import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stockvault.app import App, ApiError
from stockvault.salesops import SCHEMA, SalesOpsService


class SalesOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        self.app.db.connect().executescript(SCHEMA)
        self.svc = SalesOpsService(self.app)
        _, data, _ = self.app.register(
            {"org_name": "Acme Stores", "name": "Owner",
             "email": "owner@example.com", "password": "StrongPass123",
             "tax_bps": 1000}, {})
        self.org_id = data["org"]["id"]
        self.user_id = data["user"]["id"]
        self.ctx = {"org_id": self.org_id, "user_id": self.user_id,
                    "role": "owner", "scopes": ["read", "write", "admin"]}
        conn = self.app.db.connect()
        self.warehouse_id = conn.execute(
            "INSERT INTO warehouses(org_id,name,code) VALUES(?,?,?)",
            (self.org_id, "Main", "MAIN")).lastrowid
        self.customer_id = conn.execute(
            "INSERT INTO customers(org_id,name,email,address) VALUES(?,?,?,?)",
            (self.org_id, "Customer One", "one@example.com", "1 Market Street")).lastrowid
        self.customer2_id = conn.execute(
            "INSERT INTO customers(org_id,name,email) VALUES(?,?,?)",
            (self.org_id, "Customer Two", "two@example.com")).lastrowid
        self.product_id = conn.execute(
            """INSERT INTO products(org_id,sku,name,category,cost_cents,price_cents)
               VALUES(?,?,?,?,?,?)""",
            (self.org_id, "DRINK1", "Cola", "drinks", 400, 1000)).lastrowid
        self.product2_id = conn.execute(
            """INSERT INTO products(org_id,sku,name,category,cost_cents,price_cents)
               VALUES(?,?,?,?,?,?)""",
            (self.org_id, "SNACK1", "Biscuits", "food", 200, 500)).lastrowid
        self.receive(100)

    def tearDown(self):
        self.tmp.cleanup()

    def receive(self, qty, product_id=None, lot=None):
        return self.app.receive_stock(self.ctx, {
            "product_id": product_id or self.product_id,
            "warehouse_id": self.warehouse_id, "qty": qty,
            "lot": lot or ("LOT%d" % qty), "expiry_date": "2030-01-01"})

    def call(self, method, path, body=None, query=None, ctx=None):
        return self.svc.handle(ctx or self.ctx, method, path, query or {}, body or {})

    def quote(self, qty=10, customer_id=None, **extra):
        body = {"customer_id": customer_id or self.customer_id,
                "warehouse_id": self.warehouse_id,
                "lines": [{"product_id": self.product_id, "qty": qty}]}
        body.update(extra)
        status, data = self.call("POST", "/api/salesops/quotes", body)
        self.assertEqual(status, 201, data)
        return data

    def shipped_order(self, qty=10, pay=False):
        quote = self.quote(qty)
        self.call("POST", "/api/salesops/quotes/%d/send" % quote["id"])
        self.call("POST", "/api/salesops/quotes/%d/accept" % quote["id"])
        status, order = self.call(
            "POST", "/api/salesops/quotes/%d/convert" % quote["id"])
        self.assertEqual(status, 201, order)
        self.app.ship_sales_order(self.ctx, order["id"])
        if pay:
            self.app.record_payment(self.ctx, order["id"], {
                "amount_cents": order["total_cents"], "method": "card",
                "reference": "PAY%d" % order["id"]})
        return self.app.sales_order_detail(self.ctx, order["id"])

    def stock_on_hand(self, product_id=None):
        rows = self.app.batch_balances(self.app.db.connect(), self.org_id,
                                       product_id=product_id or self.product_id)
        return sum(row["on_hand"] for row in rows)

    def test_schema_is_idempotent_and_unknown_routes(self):
        self.app.db.connect().executescript(SCHEMA)
        self.assertIsNone(self.call("GET", "/api/products"))
        with self.assertRaises(ApiError) as caught:
            self.call("GET", "/api/salesops/nope")
        self.assertEqual(caught.exception.status, 404)

    def test_price_list_quantity_breaks_and_customer_assignment(self):
        status, price_list = self.call("POST", "/api/salesops/price_lists", {
            "name": "Wholesale", "items": [
                {"product_id": self.product_id, "min_qty": 1, "unit_price_cents": 900},
                {"product_id": self.product_id, "min_qty": 10, "unit_price_cents": 800}]})
        self.assertEqual(status, 201, price_list)
        self.call("POST", "/api/salesops/pricing/customers/%d" % self.customer_id,
                  {"tier": "gold", "price_list_id": price_list["id"]})
        _, preview = self.call("POST", "/api/salesops/pricing/resolve", {
            "customer_id": self.customer_id,
            "lines": [{"product_id": self.product_id, "qty": 9},
                      {"product_id": self.product_id, "qty": 10}]})
        self.assertEqual([line["unit_price_cents"] for line in preview["lines"]],
                         [900, 800])
        self.assertEqual(preview["lines"][1]["price_source"], "customer_list")

    def test_tier_list_default_list_and_effective_dates(self):
        self.call("POST", "/api/salesops/price_lists", {
            "name": "Gold tier", "tier": "gold", "discount_bps": 3000,
            "starts_on": "2027-01-01", "ends_on": "2027-12-31"})
        self.call("POST", "/api/salesops/price_lists", {
            "name": "Standard", "is_default": True, "discount_bps": 1000})
        self.call("POST", "/api/salesops/pricing/customers/%d" % self.customer_id,
                  {"tier": "gold"})
        _, before = self.call("POST", "/api/salesops/pricing/resolve", {
            "customer_id": self.customer_id, "on_date": "2026-12-01",
            "lines": [{"product_id": self.product_id, "qty": 1}]})
        _, during = self.call("POST", "/api/salesops/pricing/resolve", {
            "customer_id": self.customer_id, "on_date": "2027-06-01",
            "lines": [{"product_id": self.product_id, "qty": 1}]})
        self.assertEqual(before["lines"][0]["unit_price_cents"], 900)
        self.assertEqual(before["lines"][0]["price_source"], "default_list")
        self.assertEqual(during["lines"][0]["unit_price_cents"], 700)
        self.assertEqual(during["lines"][0]["price_source"], "tier_list")

    def test_explicit_future_price_list_is_rejected(self):
        _, price_list = self.call("POST", "/api/salesops/price_lists", {
            "name": "Future", "starts_on": "2030-01-01", "discount_bps": 5000})
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/salesops/pricing/resolve", {
                "price_list_id": price_list["id"], "on_date": "2027-01-01",
                "lines": [{"product_id": self.product_id, "qty": 1}]})
        self.assertEqual(caught.exception.status, 409)

    def test_promotion_stacking_cap_and_best_non_stackable(self):
        self.call("POST", "/api/salesops/promotions", {
            "name": "Ten percent", "kind": "percent", "value_bps": 1000,
            "priority": 10})
        self.call("POST", "/api/salesops/promotions", {
            "name": "Five hundred off", "kind": "fixed", "value_cents": 500,
            "priority": 20})
        body = {"customer_id": self.customer_id,
                "lines": [{"product_id": self.product_id, "qty": 10}]}
        _, preview = self.call("POST", "/api/salesops/promotions/preview", body)
        self.assertEqual(preview["discount_cents"], 1500)
        _, capped = self.call("POST", "/api/salesops/promotions/preview",
                              dict(body, max_promotion_cents=1200))
        self.assertEqual(capped["discount_cents"], 1200)
        self.call("POST", "/api/salesops/promotions", {
            "name": "Twenty percent alone", "kind": "percent", "value_bps": 2000,
            "stackable": False, "priority": 5})
        _, best = self.call("POST", "/api/salesops/promotions/preview", body)
        self.assertEqual(best["discount_cents"], 2000)
        self.assertEqual(len(best["applied"]), 1)

    def test_bogo_and_category_scope_and_minimum(self):
        self.call("POST", "/api/salesops/promotions", {
            "name": "Drink deal", "kind": "bogo", "buy_qty": 2, "get_qty": 1,
            "category": "drinks", "min_subtotal_cents": 5000})
        _, preview = self.call("POST", "/api/salesops/promotions/preview", {
            "lines": [{"product_id": self.product_id, "qty": 6},
                      {"product_id": self.product2_id, "qty": 2}]})
        self.assertEqual(preview["discount_cents"], 2000)
        _, small = self.call("POST", "/api/salesops/promotions/preview", {
            "lines": [{"product_id": self.product_id, "qty": 3}]})
        self.assertEqual(small["discount_cents"], 0)

    def test_coupon_limits_are_enforced_at_redemption(self):
        _, promo = self.call("POST", "/api/salesops/promotions", {
            "name": "Coupon ten", "kind": "percent", "value_bps": 1000,
            "coupon_required": True})
        self.call("POST", "/api/salesops/promotions/%d/coupons" % promo["id"],
                  {"code": "save10", "usage_limit": 1})
        quote = self.quote(10, coupon_codes=["SAVE10"])
        self.assertEqual(quote["promotion_cents"], 1000)
        self.assertEqual(quote["total_cents"], 9900)
        self.call("POST", "/api/salesops/quotes/%d/accept" % quote["id"])
        self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"])
        with self.assertRaises(ApiError) as caught:
            self.quote(10, coupon_codes=["SAVE10"])
        self.assertEqual(caught.exception.status, 409)
        _, detail = self.call("GET", "/api/salesops/promotions/%d" % promo["id"])
        self.assertEqual(detail["redemptions"], 1)

    def test_quote_lifecycle_conversion_reserves_stock(self):
        quote = self.quote(10, valid_until="2030-01-01")
        self.assertEqual((quote["subtotal_cents"], quote["tax_cents"],
                          quote["total_cents"]), (10000, 1000, 11000))
        self.assertTrue(quote["number"].startswith("Q"))
        _, sent = self.call("POST", "/api/salesops/quotes/%d/send" % quote["id"])
        self.assertEqual(sent["status"], "sent")
        _, accepted = self.call("POST", "/api/salesops/quotes/%d/accept" % quote["id"])
        self.assertEqual(accepted["status"], "accepted")
        _, order = self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"])
        self.assertEqual(order["status"], "reserved")
        self.assertEqual(order["total_cents"], 11000)
        _, after = self.call("GET", "/api/salesops/quotes/%d" % quote["id"])
        self.assertEqual(after["status"], "converted")
        self.assertEqual(after["converted_order_id"], order["id"])
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"])

    def test_quote_reject_expire_sweep_and_clone(self):
        first = self.quote(2, valid_until="2027-01-10")
        _, rejected = self.call("POST", "/api/salesops/quotes/%d/reject" % first["id"])
        self.assertEqual(rejected["status"], "rejected")
        second = self.quote(3, valid_until="2027-01-10")
        _, swept = self.call("POST", "/api/salesops/quotes/expire",
                             {"on_date": "2027-01-11"})
        self.assertEqual(swept["expired"], 1)
        _, clone = self.call("POST", "/api/salesops/quotes/%d/clone" % second["id"],
                             {"valid_until": "2027-02-01", "on_date": "2027-01-11"})
        self.assertEqual(clone["status"], "draft")
        self.assertEqual(clone["lines"][0]["qty"], 3)
        self.assertNotEqual(clone["id"], second["id"])

    def test_quote_creation_is_atomic_on_bad_line(self):
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/quotes", {
                "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
                "lines": [{"product_id": self.product_id, "qty": 1},
                          {"product_id": 99999, "qty": 1}]})
        self.assertEqual(self.app.db.one("SELECT COUNT(*) AS n FROM so_quotes")["n"], 0)

    def test_credit_limit_exposure_and_blocking_hold(self):
        self.call("PUT", "/api/salesops/credit/customers/%d" % self.customer_id,
                  {"limit_cents": 20000, "terms_days": 30, "tier": "gold"})
        quote = self.quote(10)
        self.call("POST", "/api/salesops/quotes/%d/accept" % quote["id"])
        _, status = self.call("GET", "/api/salesops/credit/customers/%d"
                              % self.customer_id)
        self.assertEqual(status["check"]["exposure"]["accepted_quotes_cents"], 11000)
        self.assertEqual(status["check"]["available_cents"], 9000)
        _, check = self.call(
            "POST", "/api/salesops/credit/customers/%d/check" % self.customer_id,
            {"additional_cents": 9001})
        self.assertFalse(check["allowed"])
        self.call("POST", "/api/salesops/credit/customers/%d/holds" % self.customer_id,
                  {"amount_cents": 0, "block_orders": True, "reason": "Late payment"})
        _, blocked = self.call(
            "POST", "/api/salesops/credit/customers/%d/check" % self.customer_id,
            {"additional_cents": 1})
        self.assertFalse(blocked["allowed"])
        self.assertIn("hold", blocked["reason"])

    def test_credit_blocks_conversion_and_hold_release_and_expiry(self):
        self.call("PUT", "/api/salesops/credit/customers/%d" % self.customer_id,
                  {"limit_cents": 5000, "terms_days": 14})
        quote = self.quote(10)
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/salesops/quotes/%d/accept" % quote["id"])
        self.assertEqual(caught.exception.status, 409)
        _, held = self.call(
            "POST", "/api/salesops/credit/customers/%d/holds" % self.customer2_id,
            {"amount_cents": 1000, "reason": "Review", "expires_on": "2027-01-01"})
        hold_id = held["holds"][0]["id"]
        _, swept = self.call("POST", "/api/salesops/credit/expire_holds",
                             {"on_date": "2027-01-02"})
        self.assertEqual(swept["expired"], 1)
        self.call("POST", "/api/salesops/credit/customers/%d/holds" % self.customer2_id,
                  {"amount_cents": 500, "reason": "Review"})
        _, status = self.call("GET", "/api/salesops/credit/customers/%d"
                              % self.customer2_id)
        active = [h for h in status["holds"] if h["status"] == "active"][0]
        self.assertNotEqual(active["id"], hold_id)
        _, released = self.call(
            "POST", "/api/salesops/credit/holds/%d/release" % active["id"])
        self.assertEqual(released["check"]["exposure"]["holds_cents"], 0)

    def test_return_inspection_restock_quarantine_and_credit_note(self):
        order = self.shipped_order(10, pay=True)
        self.assertEqual(self.stock_on_hand(), 90)
        _, ret = self.call("POST", "/api/salesops/returns", {
            "sales_order_id": order["id"], "reason": "Damaged cases",
            "resolution": "credit",
            "lines": [{"sales_line_id": order["lines"][0]["id"], "qty": 4}]})
        line_id = ret["lines"][0]["id"]
        self.call("POST", "/api/salesops/returns/%d/approve" % ret["id"])
        self.call("POST", "/api/salesops/returns/%d/receive" % ret["id"],
                  {"lines": [{"return_line_id": line_id, "qty": 4,
                              "condition": "mixed"}]})
        self.call("POST", "/api/salesops/returns/%d/inspect" % ret["id"], {
            "lines": [{"return_line_id": line_id, "qty_restock": 2,
                       "qty_quarantine": 1, "qty_scrap": 1,
                       "lot": "RET1", "expiry_date": "2030-06-01"}]})
        _, done = self.call("POST", "/api/salesops/returns/%d/complete" % ret["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["credit_cents"], 4400)
        self.assertEqual(done["credit_notes"][0]["amount_cents"], 4400)
        self.assertEqual(self.stock_on_hand(), 92)
        _, held = self.call("GET", "/api/salesops/quarantine",
                            query={"status": ["held"]})
        self.assertEqual(held["items"][0]["qty"], 1)
        self.call("POST", "/api/salesops/quarantine/%d/release" % held["items"][0]["id"],
                  {"lot": "QREL1", "expiry_date": "2030-06-01"})
        self.assertEqual(self.stock_on_hand(), 93)

    def test_return_quantity_guard_and_refund(self):
        order = self.shipped_order(5, pay=True)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/returns", {
                "sales_order_id": order["id"],
                "lines": [{"sales_line_id": order["lines"][0]["id"], "qty": 6}]})
        _, ret = self.call("POST", "/api/salesops/returns", {
            "sales_order_id": order["id"], "resolution": "refund",
            "lines": [{"sales_line_id": order["lines"][0]["id"], "qty": 2}]})
        line_id = ret["lines"][0]["id"]
        self.call("POST", "/api/salesops/returns/%d/approve" % ret["id"])
        self.call("POST", "/api/salesops/returns/%d/receive" % ret["id"],
                  {"lines": [{"return_line_id": line_id, "qty": 2}]})
        self.call("POST", "/api/salesops/returns/%d/inspect" % ret["id"], {
            "lines": [{"return_line_id": line_id, "qty_restock": 2}]})
        _, done = self.call("POST", "/api/salesops/returns/%d/complete" % ret["id"],
                            {"method": "bank", "reference": "RF1"})
        self.assertEqual(done["refund_cents"], 2200)
        self.assertEqual(done["refunds"][0]["reference"], "RF1")
        self.assertEqual(self.stock_on_hand(), 97)

    def test_credit_note_application_and_void_guard(self):
        order = self.shipped_order(10, pay=True)
        _, ret = self.call("POST", "/api/salesops/returns", {
            "sales_order_id": order["id"],
            "lines": [{"sales_line_id": order["lines"][0]["id"], "qty": 2}]})
        line_id = ret["lines"][0]["id"]
        self.call("POST", "/api/salesops/returns/%d/approve" % ret["id"])
        self.call("POST", "/api/salesops/returns/%d/receive" % ret["id"],
                  {"lines": [{"return_line_id": line_id, "qty": 2}]})
        self.call("POST", "/api/salesops/returns/%d/inspect" % ret["id"], {
            "lines": [{"return_line_id": line_id, "qty_scrap": 2}]})
        _, done = self.call("POST", "/api/salesops/returns/%d/complete" % ret["id"])
        note = done["credit_notes"][0]
        quote = self.quote(3)
        _, next_order = self.call("POST", "/api/salesops/quotes/%d/convert"
                                  % quote["id"])
        _, applied = self.call(
            "POST", "/api/salesops/credit_notes/%d/apply" % note["id"],
            {"sales_order_id": next_order["id"], "amount_cents": 1000})
        self.assertEqual(applied["paid_cents"], 1000)
        self.assertEqual(applied["credit_note"]["status"], "partly_applied")
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/credit_notes/%d/void" % note["id"])
        _, settled = self.call(
            "POST", "/api/salesops/credit_notes/%d/apply" % note["id"],
            {"sales_order_id": next_order["id"]})
        self.assertEqual(settled["credit_note"]["status"], "applied")

    def test_quarantine_dispose_does_not_add_stock(self):
        order = self.shipped_order(2, pay=True)
        _, ret = self.call("POST", "/api/salesops/returns", {
            "sales_order_id": order["id"], "resolution": "none",
            "lines": [{"sales_line_id": order["lines"][0]["id"], "qty": 1}]})
        line_id = ret["lines"][0]["id"]
        self.call("POST", "/api/salesops/returns/%d/approve" % ret["id"])
        self.call("POST", "/api/salesops/returns/%d/receive" % ret["id"],
                  {"lines": [{"return_line_id": line_id, "qty": 1}]})
        self.call("POST", "/api/salesops/returns/%d/inspect" % ret["id"], {
            "lines": [{"return_line_id": line_id, "qty_quarantine": 1}]})
        self.call("POST", "/api/salesops/returns/%d/complete" % ret["id"])
        _, held = self.call("GET", "/api/salesops/quarantine",
                            query={"status": ["held"]})
        self.call("POST", "/api/salesops/quarantine/%d/dispose" % held["items"][0]["id"])
        self.assertEqual(self.stock_on_hand(), 98)

    def test_recurring_monthly_anchor_and_catch_up(self):
        _, schedule = self.call("POST", "/api/salesops/recurring", {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "name": "Monthly cola", "frequency": "monthly",
            "next_run_on": "2027-01-31",
            "lines": [{"product_id": self.product_id, "qty": 1}]})
        _, result = self.call("POST", "/api/salesops/recurring/generate",
                              {"as_of": "2027-03-31", "catch_up": True})
        self.assertEqual(result["created"], 3)
        self.assertEqual([item["scheduled_for"] for item in result["results"]],
                         ["2027-01-31", "2027-02-28", "2027-03-31"])
        _, detail = self.call("GET", "/api/salesops/recurring/%d" % schedule["id"])
        self.assertEqual(detail["next_run_on"], "2027-04-30")
        self.assertEqual(detail["runs_done"], 3)
        _, again = self.call("POST", "/api/salesops/recurring/generate",
                             {"as_of": "2027-03-31", "catch_up": True})
        self.assertEqual(again["created"], 0)

    def test_recurring_quote_mode_pause_resume_and_max_runs(self):
        _, schedule = self.call("POST", "/api/salesops/recurring", {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "name": "Weekly quote", "frequency": "weekly", "mode": "quote",
            "next_run_on": "2027-01-04", "max_runs": 1,
            "lines": [{"product_id": self.product_id, "qty": 2}]})
        self.call("POST", "/api/salesops/recurring/%d/pause" % schedule["id"])
        _, paused = self.call("POST", "/api/salesops/recurring/generate",
                              {"as_of": "2027-01-04"})
        self.assertEqual(paused["created"], 0)
        self.call("POST", "/api/salesops/recurring/%d/resume" % schedule["id"])
        _, result = self.call("POST", "/api/salesops/recurring/generate",
                              {"as_of": "2027-01-04"})
        self.assertEqual(result["created"], 1)
        self.assertIsNotNone(result["results"][0]["quote_id"])
        _, detail = self.call("GET", "/api/salesops/recurring/%d" % schedule["id"])
        self.assertEqual(detail["status"], "completed")

    def test_recurring_failure_is_recorded_and_can_retry(self):
        self.call("PUT", "/api/salesops/credit/customers/%d" % self.customer_id,
                  {"limit_cents": 100, "terms_days": 0})
        self.call("POST", "/api/salesops/recurring", {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "name": "Blocked", "frequency": "weekly", "next_run_on": "2027-01-04",
            "lines": [{"product_id": self.product_id, "qty": 1}]})
        _, failed = self.call("POST", "/api/salesops/recurring/generate",
                              {"as_of": "2027-01-04"})
        self.assertEqual(failed["failed"], 1)
        self.call("PUT", "/api/salesops/credit/customers/%d" % self.customer_id,
                  {"limit_cents": 100000, "terms_days": 0})
        _, retried = self.call("POST", "/api/salesops/recurring/generate",
                               {"as_of": "2027-01-04"})
        self.assertEqual(retried["created"], 1)

    def test_delivery_note_pod_partial_and_exception(self):
        quote = self.quote(10)
        _, order = self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"])
        _, delivery = self.call("POST", "/api/salesops/deliveries", {
            "sales_order_id": order["id"], "carrier": "Swift",
            "tracking": "TRK1", "scheduled_on": "2027-01-05"})
        self.assertEqual(delivery["qty_planned"], 10)
        self.assertEqual(delivery["address"], "1 Market Street")
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/deliveries/%d/pod" % delivery["id"],
                      {"received_by": "Ada"})
        self.call("POST", "/api/salesops/deliveries/%d/dispatch" % delivery["id"])
        line_id = delivery["lines"][0]["id"]
        _, pod = self.call("POST", "/api/salesops/deliveries/%d/pod" % delivery["id"], {
            "received_by": "Ada", "signature_ref": "sig1",
            "lines": [{"delivery_line_id": line_id, "qty_delivered": 8,
                       "condition": "two short"}]})
        self.assertEqual(pod["status"], "partly_delivered")
        self.assertEqual(pod["qty_outstanding"], 2)
        _, with_exception = self.call(
            "POST", "/api/salesops/deliveries/%d/exceptions" % delivery["id"],
            {"kind": "shortage", "qty": 2, "delivery_line_id": line_id,
             "description": "Two cases missing"})
        exception_id = with_exception["exceptions"][0]["id"]
        _, resolved = self.call(
            "POST", "/api/salesops/delivery_exceptions/%d/resolve" % exception_id,
            {"resolution": "Replacement sent"})
        self.assertEqual(resolved["exceptions"][0]["status"], "resolved")
        _, final = self.call("POST", "/api/salesops/deliveries/%d/pod" % delivery["id"], {
            "received_by": "Ada",
            "lines": [{"delivery_line_id": line_id, "qty_delivered": 2}]})
        self.assertEqual(final["status"], "delivered")

    def test_delivery_quantity_cannot_exceed_order(self):
        quote = self.quote(4)
        _, order = self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"])
        self.call("POST", "/api/salesops/deliveries",
                  {"sales_order_id": order["id"]})
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/salesops/deliveries",
                      {"sales_order_id": order["id"]})
        self.assertEqual(caught.exception.status, 409)

    def test_commission_tiers_are_marginal_on_period_basis(self):
        _, plan = self.call("POST", "/api/salesops/commissions/plans", {
            "name": "Sales plan", "basis": "revenue", "tiers": [
                {"threshold_cents": 0, "rate_bps": 500},
                {"threshold_cents": 10000, "rate_bps": 1000}]})
        first = self.shipped_order(10)
        _, one = self.call("POST", "/api/salesops/commissions", {
            "plan_id": plan["id"], "sales_order_id": first["id"],
            "user_id": self.user_id, "period": "202701"})
        self.assertEqual((one["basis_cents"], one["amount_cents"]), (10000, 500))
        second = self.shipped_order(10)
        _, two = self.call("POST", "/api/salesops/commissions", {
            "plan_id": plan["id"], "sales_order_id": second["id"],
            "user_id": self.user_id, "period": "202701"})
        self.assertEqual(two["amount_cents"], 1000)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/commissions", {
                "plan_id": plan["id"], "sales_order_id": second["id"],
                "user_id": self.user_id, "period": "202701"})

    def test_margin_commission_and_payout_flow(self):
        _, plan = self.call("POST", "/api/salesops/commissions/plans", {
            "name": "Margin plan", "basis": "margin", "rate_bps": 1000})
        order = self.shipped_order(10)
        _, commission = self.call("POST", "/api/salesops/commissions", {
            "plan_id": plan["id"], "sales_order_id": order["id"],
            "period": "202701"})
        self.assertEqual(commission["basis_cents"], 6000)
        self.assertEqual(commission["amount_cents"], 600)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/commissions/payouts", {
                "user_id": self.user_id, "period_start": "2027-01-01",
                "period_end": "2027-01-31"})
        self.call("POST", "/api/salesops/commissions/%d/approve" % commission["id"])
        _, payout = self.call("POST", "/api/salesops/commissions/payouts", {
            "user_id": self.user_id, "period_start": "2027-01-01",
            "period_end": "2027-01-31"})
        self.assertEqual(payout["total_cents"], 600)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/commissions/payouts/%d/pay" % payout["id"],
                      {"reference": "BANK1"})
        self.call("POST", "/api/salesops/commissions/payouts/%d/approve" % payout["id"])
        _, paid = self.call(
            "POST", "/api/salesops/commissions/payouts/%d/pay" % payout["id"],
            {"reference": "BANK1"})
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["commissions"][0]["status"], "paid")
        _, summary = self.call("GET", "/api/salesops/commissions/summary",
                               query={"period": ["202701"]})
        self.assertEqual(summary["items"][0]["paid_cents"], 600)

    def test_paid_commission_clawback_on_return(self):
        _, plan = self.call("POST", "/api/salesops/commissions/plans", {
            "name": "Claw plan", "rate_bps": 1000})
        order = self.shipped_order(10, pay=True)
        _, commission = self.call("POST", "/api/salesops/commissions", {
            "plan_id": plan["id"], "sales_order_id": order["id"], "period": "202701"})
        self.call("POST", "/api/salesops/commissions/%d/approve" % commission["id"])
        _, payout = self.call("POST", "/api/salesops/commissions/payouts", {
            "user_id": self.user_id, "period_start": "2027-01-01",
            "period_end": "2027-01-31"})
        self.call("POST", "/api/salesops/commissions/payouts/%d/approve" % payout["id"])
        self.call("POST", "/api/salesops/commissions/payouts/%d/pay" % payout["id"],
                  {"reference": "BANK2"})
        _, ret = self.call("POST", "/api/salesops/returns", {
            "sales_order_id": order["id"], "resolution": "refund",
            "lines": [{"sales_line_id": order["lines"][0]["id"], "qty": 5}]})
        line_id = ret["lines"][0]["id"]
        self.call("POST", "/api/salesops/returns/%d/approve" % ret["id"])
        self.call("POST", "/api/salesops/returns/%d/receive" % ret["id"],
                  {"lines": [{"return_line_id": line_id, "qty": 5}]})
        self.call("POST", "/api/salesops/returns/%d/inspect" % ret["id"], {
            "lines": [{"return_line_id": line_id, "qty_restock": 5}]})
        self.call("POST", "/api/salesops/returns/%d/complete" % ret["id"],
                  {"reference": "RF9"})
        _, commissions = self.call("GET", "/api/salesops/commissions")
        clawbacks = [item for item in commissions["items"]
                     if item["kind"] == "clawback"]
        self.assertEqual(len(clawbacks), 1)
        self.assertEqual(clawbacks[0]["amount_cents"], -500)

    def test_segment_rules_refresh_and_manual_members(self):
        self.shipped_order(10, pay=True)
        _, segment = self.call("POST", "/api/salesops/segments", {
            "name": "Big buyers", "mode": "rules",
            "rules": {"min_total_spent_cents": 10000, "min_orders": 1,
                      "category": "drinks"}})
        self.assertEqual([m["customer_id"] for m in segment["members"]],
                         [self.customer_id])
        _, manual = self.call("POST", "/api/salesops/segments",
                              {"name": "Manual", "customer_ids": [self.customer2_id]})
        self.assertEqual(manual["member_count"], 1)
        _, removed = self.call(
            "DELETE", "/api/salesops/segments/%d/members/%d"
            % (manual["id"], self.customer2_id))
        self.assertEqual(removed["member_count"], 0)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/segments", {
                "name": "Bad rules", "mode": "rules", "rules": {"unknown": 1}})

    def test_segment_promotion_only_for_members(self):
        _, segment = self.call("POST", "/api/salesops/segments", {
            "name": "Members", "customer_ids": [self.customer_id]})
        self.call("POST", "/api/salesops/promotions", {
            "name": "Member ten", "kind": "percent", "value_bps": 1000,
            "segment_id": segment["id"]})
        body = {"lines": [{"product_id": self.product_id, "qty": 10}]}
        _, member = self.call("POST", "/api/salesops/promotions/preview",
                              dict(body, customer_id=self.customer_id))
        _, other = self.call("POST", "/api/salesops/promotions/preview",
                             dict(body, customer_id=self.customer2_id))
        self.assertEqual(member["discount_cents"], 1000)
        self.assertEqual(other["discount_cents"], 0)

    def test_followups_overdue_complete_and_segment_generation(self):
        _, segment = self.call("POST", "/api/salesops/segments", {
            "name": "Call list",
            "customer_ids": [self.customer_id, self.customer2_id]})
        _, generated = self.call("POST", "/api/salesops/followups/generate", {
            "kind": "segment", "segment_id": segment["id"],
            "title": "Call about new stock", "due_on": "2020-01-01"})
        self.assertEqual(generated["created"], 2)
        _, again = self.call("POST", "/api/salesops/followups/generate", {
            "kind": "segment", "segment_id": segment["id"],
            "title": "Call about new stock", "due_on": "2020-01-01"})
        self.assertEqual(again["created"], 0)
        _, overdue = self.call("GET", "/api/salesops/followups",
                               query={"overdue": ["true"], "on_date": ["2020-01-02"]})
        self.assertEqual(overdue["total"], 2)
        followup_id = overdue["items"][0]["id"]
        _, done = self.call("POST", "/api/salesops/followups/%d/complete" % followup_id)
        self.assertEqual(done["status"], "done")
        _, reopened = self.call("POST", "/api/salesops/followups/%d/reopen" % followup_id,
                                {"due_on": "2030-01-01"})
        self.assertEqual(reopened["status"], "open")
        self.assertFalse(reopened["overdue"])

    def test_followup_generation_for_expiring_quotes(self):
        self.quote(2, valid_until="2027-01-08")
        _, generated = self.call("POST", "/api/salesops/followups/generate", {
            "kind": "expiring_quotes", "on_date": "2027-01-04", "within_days": 7})
        self.assertEqual(generated["created"], 1)

    def test_backorder_partial_allocation_then_fulfilment(self):
        _, backorder = self.call("POST", "/api/salesops/backorders", {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "product_id": self.product2_id, "qty": 5, "priority": 10})
        _, none = self.call("POST", "/api/salesops/backorders/allocate", {})
        self.assertEqual(none["allocated_units"], 0)
        self.receive(3, product_id=self.product2_id, lot="SNACKA")
        _, partial = self.call("POST", "/api/salesops/backorders/allocate", {})
        self.assertEqual(partial["allocated_units"], 3)
        _, detail = self.call("GET", "/api/salesops/backorders/%d" % backorder["id"])
        self.assertEqual(detail["status"], "partly_allocated")
        order_id = detail["allocated_order_id"]
        self.assertEqual(self.app.sales_order_detail(self.ctx, order_id)["status"],
                         "draft")
        self.receive(2, product_id=self.product2_id, lot="SNACKB")
        _, full = self.call("POST", "/api/salesops/backorders/allocate", {})
        self.assertEqual(full["allocated_units"], 2)
        _, detail = self.call("GET", "/api/salesops/backorders/%d" % backorder["id"])
        self.assertEqual(detail["status"], "allocated")
        self.assertEqual(self.app.sales_order_detail(self.ctx, order_id)["status"],
                         "reserved")
        self.app.ship_sales_order(self.ctx, order_id)
        _, fulfilled = self.call(
            "POST", "/api/salesops/backorders/%d/fulfil" % backorder["id"])
        self.assertEqual(fulfilled["status"], "fulfilled")

    def test_backorder_priority_order(self):
        _, low = self.call("POST", "/api/salesops/backorders", {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "product_id": self.product2_id, "qty": 2, "priority": 50})
        _, high = self.call("POST", "/api/salesops/backorders", {
            "customer_id": self.customer2_id, "warehouse_id": self.warehouse_id,
            "product_id": self.product2_id, "qty": 2, "priority": 5})
        self.receive(2, product_id=self.product2_id, lot="SNACKP")
        self.call("POST", "/api/salesops/backorders/allocate",
                  {"allow_partial": False})
        _, high_detail = self.call("GET", "/api/salesops/backorders/%d" % high["id"])
        _, low_detail = self.call("GET", "/api/salesops/backorders/%d" % low["id"])
        self.assertEqual(high_detail["status"], "allocated")
        self.assertEqual(low_detail["status"], "open")

    def test_quote_conversion_with_backorder_then_allocation(self):
        quote = self.quote(150)
        _, order = self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"],
                             {"allow_backorder": True})
        self.assertEqual(order["status"], "draft")
        self.assertEqual(len(order["backorder_ids"]), 1)
        _, backorder = self.call(
            "GET", "/api/salesops/backorders/%d" % order["backorder_ids"][0])
        self.assertEqual(backorder["qty_outstanding"], 50)
        self.receive(50, lot="MORE1")
        self.call("POST", "/api/salesops/backorders/allocate", {})
        self.assertEqual(self.app.sales_order_detail(self.ctx, order["id"])["status"],
                         "reserved")

    def test_quote_conversion_without_stock_or_backorder_rolls_back(self):
        quote = self.quote(150)
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/salesops/quotes/%d/convert" % quote["id"])
        self.assertEqual(caught.exception.status, 409)
        _, after = self.call("GET", "/api/salesops/quotes/%d" % quote["id"])
        self.assertEqual(after["status"], "draft")
        self.assertEqual(
            self.app.db.one("SELECT COUNT(*) AS n FROM sales_orders")["n"], 0)

    def test_invoice_document_terms_overdue_and_void_guard(self):
        self.call("PUT", "/api/salesops/credit/customers/%d" % self.customer_id,
                  {"limit_cents": 100000, "terms_days": 30})
        order = self.shipped_order(10)
        _, invoice = self.call("POST", "/api/salesops/invoices", {
            "sales_order_id": order["id"], "issued_on": "2027-01-01",
            "payment_instructions": "Pay by bank transfer"})
        self.assertEqual(invoice["due_on"], "2027-01-31")
        self.assertEqual(invoice["buyer"]["name"], "Customer One")
        self.assertEqual(invoice["lines"][0]["sku"], "DRINK1")
        self.assertEqual(invoice["balance_cents"], 11000)
        _, overdue = self.call("GET", "/api/salesops/invoices/%d" % invoice["id"],
                               query={"on_date": ["2027-02-15"]})
        self.assertEqual(overdue["status"], "overdue")
        self.assertEqual(overdue["days_overdue"], 15)
        _, again = self.call("POST", "/api/salesops/invoices",
                             {"sales_order_id": order["id"]})
        self.assertEqual(again["id"], invoice["id"])
        self.app.record_payment(self.ctx, order["id"], {
            "amount_cents": 1000, "method": "bank", "reference": "PART1"})
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/invoices/%d/void" % invoice["id"])

    def test_statement_entries_aging_and_saved_snapshot(self):
        order = self.shipped_order(10)
        _, invoice = self.call("POST", "/api/salesops/invoices", {
            "sales_order_id": order["id"], "issued_on": "2027-01-01",
            "due_on": "2027-01-31"})
        self.app.record_payment(self.ctx, order["id"], {
            "amount_cents": 4000, "method": "bank", "reference": "STMT1"})
        today = self.app.db.one("SELECT date('now') AS d")["d"]
        _, statement = self.call(
            "GET", "/api/salesops/statements/customers/%d" % self.customer_id,
            query={"period_start": ["2000-01-01"], "period_end": [today]})
        self.assertEqual(statement["opening_cents"], 0)
        self.assertEqual(statement["closing_cents"], 7000)
        self.assertEqual(statement["totals"]["debit_cents"], 11000)
        self.assertEqual(statement["totals"]["credit_cents"], 4000)
        self.assertEqual(statement["aging"]["total_cents"], 7000)
        _, saved = self.call(
            "POST", "/api/salesops/statements/customers/%d" % self.customer_id,
            {"period_start": "2000-01-01", "period_end": today})
        self.assertIn("id", saved)
        _, listed = self.call("GET", "/api/salesops/statements",
                              query={"customer_id": [str(self.customer_id)]})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(invoice["number"][:3], "INV")

    def test_promotion_applied_to_existing_draft_order(self):
        order = self.app.create_sales_order(self.ctx, {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "reserve": False,
            "lines": [{"product_id": self.product_id, "qty": 10}]})
        self.call("POST", "/api/salesops/promotions", {
            "name": "Order ten", "kind": "percent", "value_bps": 1000})
        _, updated = self.call(
            "POST", "/api/salesops/orders/%d/promotions" % order["id"], {})
        self.assertEqual(updated["discount_cents"], 1000)
        self.assertEqual(updated["total_cents"], 9900)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/salesops/orders/%d/promotions" % order["id"], {})

    def test_rbac_and_tenant_isolation(self):
        quote = self.quote(2)
        viewer = dict(self.ctx, role="viewer", scopes=["read"])
        _, listed = self.call("GET", "/api/salesops/quotes", ctx=viewer)
        self.assertEqual(listed["total"], 1)
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/salesops/quotes", {
                "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
                "lines": [{"product_id": self.product_id, "qty": 1}]}, ctx=viewer)
        self.assertEqual(caught.exception.status, 403)
        staff = dict(self.ctx, role="staff", scopes=["read", "write"])
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/salesops/price_lists",
                      {"name": "Staff list"}, ctx=staff)
        self.assertEqual(caught.exception.status, 403)
        _, other, _ = self.app.register(
            {"org_name": "Other Stores", "name": "Other",
             "email": "other@example.com", "password": "StrongPass123"}, {})
        other_ctx = {"org_id": other["org"]["id"], "user_id": other["user"]["id"],
                     "role": "owner", "scopes": ["read", "write", "admin"]}
        with self.assertRaises(ApiError) as caught:
            self.call("GET", "/api/salesops/quotes/%d" % quote["id"], ctx=other_ctx)
        self.assertEqual(caught.exception.status, 404)
        _, other_quotes = self.call("GET", "/api/salesops/quotes", ctx=other_ctx)
        self.assertEqual(other_quotes["total"], 0)

    def test_dashboard_counts(self):
        self.quote(5, valid_until="2027-01-08")
        self.call("POST", "/api/salesops/backorders", {
            "customer_id": self.customer_id, "warehouse_id": self.warehouse_id,
            "product_id": self.product2_id, "qty": 3})
        self.call("POST", "/api/salesops/followups", {
            "customer_id": self.customer_id, "title": "Call", "due_on": "2027-01-01"})
        _, dashboard = self.call("GET", "/api/salesops/dashboard",
                                 query={"on_date": ["2027-01-04"]})
        self.assertEqual(dashboard["quotes"]["open_count"], 1)
        self.assertEqual(dashboard["quotes"]["expiring_count"], 1)
        self.assertEqual(dashboard["backorders"]["open_units"], 3)
        self.assertEqual(dashboard["followups"]["overdue_count"], 1)

    def test_audit_entries_are_written(self):
        quote = self.quote(2)
        rows = self.app.db.query(
            "SELECT action FROM audit_log WHERE org_id=? AND entity='quote'",
            (self.org_id,))
        self.assertIn("salesops.quote.created", [row["action"] for row in rows])
        self.assertEqual(quote["status"], "draft")


if __name__ == "__main__":
    unittest.main()
