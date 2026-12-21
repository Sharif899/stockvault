import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stockvault.app import App, ApiError
from stockvault.procurement import ProcurementService, SCHEMA, allocate_cents


WAREHOUSE_FIELDS = [("name", "text", True), ("code", "text", True), ("address", "text", False)]
SUPPLIER_FIELDS = [("name", "text", True), ("email", "text", False), ("phone", "text", False), ("address", "text", False), ("tax_id", "text", False),]
PRODUCT_FIELDS = [("sku", "text", True), ("barcode", "text", False), ("name", "text", True), ("category", "text", False), ("unit", "text", False), ("cost_cents", "int", False),
    ("price_cents", "int", False), ("reorder_level", "int", False), ("track_expiry", "bool", False),]


def day(offset):
    return (date.today() + timedelta(days=offset)).isoformat()


class ProcurementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        self.app.db.connect().executescript(SCHEMA)
        with self.app.db.tx() as conn:
            self.org_id = conn.execute("INSERT INTO orgs(name,slug,currency,tax_bps) VALUES(?,?,?,?)", ("Acme Stores", "acmestores", "NGN", 1000),).lastrowid
            owner_id = conn.execute("INSERT INTO users(email,name,password_hash) VALUES(?,?,?)", ("owner@example.com", "Owner", "test hash"),).lastrowid
            conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES(?,?,'owner')", (self.org_id, owner_id),)
        self.owner = self.ctx(owner_id, "owner")
        self.staff = self.make_user("staff@example.com", "Staff", "staff")
        self.buyer = self.make_user("buyer@example.com", "Buyer", "staff")
        self.receiver = self.make_user("receiver@example.com", "Receiver", "staff")
        self.inspector = self.make_user("inspector@example.com", "Inspector", "staff")
        self.manager = self.make_user("manager@example.com", "Manager", "manager")
        self.manager2 = self.make_user("manager2@example.com", "Manager Two", "manager")
        self.admin = self.make_user("admin@example.com", "Admin", "admin")
        self.viewer = self.make_user("viewer@example.com", "Viewer", "viewer")
        self.service = ProcurementService(self.app)
        self.warehouse = self.app.create_simple(self.owner, "warehouses", {"name": "Main", "code": "MAIN"}, WAREHOUSE_FIELDS)
        self.warehouse2 = self.app.create_simple(self.owner, "warehouses", {"name": "Branch", "code": "BR"}, WAREHOUSE_FIELDS)
        self.supplier = self.make_supplier("Supplier One")
        self.supplier2 = self.make_supplier("Supplier Two")
        self.supplier3 = self.make_supplier("Supplier Three")
        self.product = self.make_product("P1", "Medicine", 500, 900, 10, True)
        self.product2 = self.make_product("P2", "Gloves", 1000, 1500, 5, False)
        with self.app.db.tx() as conn:
            other_org_id = conn.execute("INSERT INTO orgs(name,slug,currency,tax_bps) VALUES(?,?,?,?)", ("Other Stores", "otherstores", "NGN", 0),).lastrowid
            other_user_id = conn.execute("INSERT INTO users(email,name,password_hash) VALUES(?,?,?)", ("other@example.com", "Other Owner", "test hash"),).lastrowid
            conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES(?,?,'owner')", (other_org_id, other_user_id),)
        self.other = {"user_id": other_user_id, "org_id": other_org_id, "role": "owner", "scopes": ["read", "write", "admin"],}
        self.other_warehouse = self.app.create_simple(self.other, "warehouses", {"name": "Other Main", "code": "MAIN"}, WAREHOUSE_FIELDS)
        self.other_product = self.app.create_simple(self.other, "products", {"sku": "P1", "name": "Other Medicine", "cost_cents": 100}, PRODUCT_FIELDS,)

    def tearDown(self):
        self.tmp.cleanup()

    def ctx(self, user_id, role, org_id=None, scopes=None):
        return {"user_id": user_id, "org_id": org_id or self.org_id, "role": role, "scopes": scopes or ["read", "write", "admin"],}

    def make_user(self, email, name, role):
        with self.app.db.tx() as conn:
            user_id = conn.execute("INSERT INTO users(email,name,password_hash) VALUES(?,?,?)", (email, name, "test hash"),).lastrowid
            conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES(?,?,?)", (self.org_id, user_id, role),)
        return self.ctx(user_id, role)

    def make_supplier(self, name):
        return self.app.create_simple(self.owner, "suppliers", {"name": name}, SUPPLIER_FIELDS)

    def make_product(self, sku, name, cost, price, reorder, track_expiry):
        return self.app.create_simple(self.owner, "products", {"sku": sku, "name": name, "unit": "unit", "cost_cents": cost, "price_cents": price, "reorder_level": reorder,
                "track_expiry": track_expiry,}, PRODUCT_FIELDS,)

    def call(self, ctx, method, path, body=None, query=None):
        result = self.service.handle(ctx, method, path, query or {}, body or {})
        self.assertIsNotNone(result, path)
        return result

    def ok(self, ctx, method, path, body=None, expected=200, query=None):
        status, data = self.call(ctx, method, path, body, query)
        self.assertEqual(status, expected, data)
        return data

    def err(self, ctx, method, path, body, expected):
        with self.assertRaises(ApiError) as caught:
            self.service.handle(ctx, method, path, {}, body or {})
        self.assertEqual(caught.exception.status, expected, caught.exception.message)
        return caught.exception

    def make_requisition(self, qty=10, cost=500, requester=None, product=None, title="Need stock"):
        product = product or self.product
        return self.ok(requester or self.staff, "POST", "/api/procurement/requisitions", {"warehouse_id": self.warehouse["id"], "title": title, "needed_date": day(14), "lines": [{
                        "product_id": product["id"], "qty": qty, "estimated_unit_cost_cents": cost,}],}, 201,)

    def submit_requisition(self, requisition, requester=None):
        return self.ok(requester or self.staff, "POST", "/api/procurement/requisitions/%d/submit" % requisition["id"],)

    def approved_requisition(self, qty=10, cost=500, requester=None, product=None):
        requisition = self.make_requisition(qty, cost, requester, product)
        self.submit_requisition(requisition, requester)
        return self.ok(self.manager, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {"comment": "Approved"},)

    def make_rfq(self, creator=None, supplier_ids=None, lines=None, issue=True):
        lines = lines or [{"product_id": self.product["id"], "qty": 100, "target_unit_cost_cents": 500}]
        rfq = self.ok(creator or self.staff, "POST", "/api/procurement/rfqs", {"warehouse_id": self.warehouse["id"], "title": "Quote request", "due_date": day(7),
                "supplier_ids": supplier_ids or [self.supplier["id"], self.supplier2["id"]], "lines": lines,}, 201,)
        if issue:
            rfq = self.ok(creator or self.staff, "POST", "/api/procurement/rfqs/%d/issue" % rfq["id"],)
        return rfq

    def add_quote(self, rfq, supplier, unit_cost, lead=5, freight=0, tax_bps=0, valid_offset=30, lines=None, quoted_offset=0):
        if lines is None:
            lines = [{"rfq_line_id": line["id"], "qty": line["qty"], "unit_cost_cents": unit_cost} for line in rfq["lines"]]
        return self.ok(self.buyer, "POST", "/api/procurement/rfqs/%d/quotes" % rfq["id"], {"supplier_id": supplier["id"], "quoted_date": day(quoted_offset), "valid_until": day(valid_offset),
                "lead_time_days": lead, "freight_cents": freight, "tax_bps": tax_bps, "lines": lines,}, 201,)

    def make_po(self, supplier=None, qty=20, cost=500, product=None, expected_offset=7):
        supplier = supplier or self.supplier
        product = product or self.product
        return self.app.create_purchase_order(self.buyer, {"supplier_id": supplier["id"], "warehouse_id": self.warehouse["id"], "expected_date": day(expected_offset), "lines": [
                    {"product_id": product["id"], "qty": qty, "unit_cost_cents": cost}],},)

    def make_receipt(self, order, qty=20, creator=None, received_offset=0, lot="LOT1", expiry_offset=365, weight=0):
        line = order["lines"][0]
        return self.ok(creator or self.receiver, "POST", "/api/procurement/goods_receipts", {"purchase_order_id": order["id"], "received_date": day(received_offset), "delivery_note": "DN1", "lines": [
                    {"purchase_line_id": line["id"], "qty_received": qty, "lot": lot, "expiry_date": day(expiry_offset), "weight_grams_per_unit": weight,}],}, 201,)

    def inspect(self, receipt, accept=0, reject=0, quarantine=0, inspector=None, **extra):
        line = receipt["lines"][0]
        body_line = {"receipt_line_id": line["id"], "accept_qty": accept, "reject_qty": reject, "quarantine_qty": quarantine,}
        body_line.update(extra)
        return self.ok(inspector or self.inspector, "POST", "/api/procurement/goods_receipts/%d/inspect" % receipt["id"], {"lines": [body_line]},)

    def stock_item(self, product=None, warehouse=None):
        product = product or self.product
        warehouse = warehouse or self.warehouse
        summary = self.app.stock_summary(self.owner, {"warehouse_id": [str(warehouse["id"])]})
        return next(item for item in summary["items"] if item["product_id"] == product["id"])

    def receive_stock(self, qty=20, product=None, lot="STOCK1", cost=500):
        product = product or self.product
        return self.app.receive_stock(self.owner, {"product_id": product["id"], "warehouse_id": self.warehouse["id"], "qty": qty, "lot": lot, "expiry_date": day(365), "cost_cents": cost,},)

    def make_contract(self, supplier=None, starts=-10, ends=60, reference="CON1", activate=True):
        supplier = supplier or self.supplier
        contract = self.ok(self.staff, "POST", "/api/procurement/contracts", {"supplier_id": supplier["id"], "title": "Supply contract", "reference": reference, "starts_on": day(starts),
                "ends_on": day(ends), "notice_days": 14,}, 201,)
        if activate:
            contract = self.ok(self.manager, "POST", "/api/procurement/contracts/%d/activate" % contract["id"], {"activation_date": day(starts)},)
        return contract

    def make_price_list(self, supplier=None, contract=None, unit_cost=400, starts=-5, ends=30, product=None, minimum_qty=1, activate=True, name="Prices"):
        supplier = supplier or self.supplier
        product = product or self.product
        body = {"supplier_id": supplier["id"], "name": name, "effective_from": day(starts), "effective_to": day(ends) if ends is not None else None, "lines": [{"product_id": product["id"],
                    "unit_cost_cents": unit_cost, "minimum_qty": minimum_qty,}],}
        if contract:
            body["contract_id"] = contract["id"]
        price_list = self.ok(self.staff, "POST", "/api/procurement/price_lists", body, 201)
        if activate:
            price_list = self.ok(self.manager, "POST", "/api/procurement/price_lists/%d/activate" % price_list["id"],)
        return price_list

    def test_schema_is_org_scoped_and_routing_contract(self):
        tables = [row["name"] for row in self.app.db.query("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'procurement_%'")]
        self.assertGreaterEqual(len(tables), 25)
        for table in tables:
            columns = [row["name"] for row in self.app.db.query("PRAGMA table_info(%s)" % table)]
            self.assertIn("org_id", columns, table)
        self.assertIsNone(self.service.handle(self.owner, "GET", "/api/products", {}, {}))
        self.err(self.owner, "GET", "/api/procurement/unknown", {}, 404)
        dashboard = self.ok(self.viewer, "GET", "/api/procurement/dashboard")
        self.assertEqual(dashboard["open_rfqs"], 0)

    def test_requisition_low_value_segregation_and_approval(self):
        requisition = self.make_requisition(qty=10, cost=500)
        self.assertEqual(requisition["estimated_total_cents"], 5000)
        submitted = self.submit_requisition(requisition)
        self.assertEqual(submitted["required_approvals"], 1)
        self.assertEqual(submitted["minimum_approval_role"], "manager")
        self.err(self.staff, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {}, 403,)
        self.err(self.buyer, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {}, 403,)
        approved = self.ok(self.manager, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {"comment": "Within budget"},)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["approval_progress"]["approvals"], 1)
        self.err(self.manager2, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {}, 409,)

    def test_requisition_medium_threshold_needs_admin(self):
        requisition = self.make_requisition(qty=300, cost=500)
        submitted = self.submit_requisition(requisition)
        self.assertEqual(submitted["estimated_total_cents"], 150000)
        self.assertEqual(submitted["required_approvals"], 2)
        self.assertTrue(submitted["approval_progress"]["requires_admin"])
        first = self.ok(self.manager, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(first["status"], "submitted")
        self.err(self.manager, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {}, 409,)
        second = self.ok(self.manager2, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(second["status"], "submitted")
        self.assertFalse(second["approval_progress"]["admin_approved"])
        third = self.ok(self.admin, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(third["status"], "approved")

    def test_requisition_high_threshold_needs_owner(self):
        requisition = self.make_requisition(qty=3000, cost=500)
        submitted = self.submit_requisition(requisition)
        self.assertEqual(submitted["required_approvals"], 3)
        self.assertTrue(submitted["approval_progress"]["requires_owner"])
        for approver in (self.manager, self.manager2, self.admin):
            result = self.ok(approver, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
            self.assertEqual(result["status"], "submitted")
        approved = self.ok(self.owner, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(approved["status"], "approved")
        self.assertTrue(approved["approval_progress"]["owner_approved"])

    def test_custom_approval_policy_overrides_default(self):
        self.err(self.viewer, "POST", "/api/procurement/approval_policies", {"name": "Strict", "threshold_cents": 10000, "required_approvals": 2}, 403,)
        policy = self.ok(self.admin, "POST", "/api/procurement/approval_policies", {"name": "Strict small spend", "threshold_cents": 10000, "required_approvals": 2, "minimum_role": "admin",
                "requires_admin": True,}, 201,)
        requisition = self.make_requisition(qty=10, cost=500)
        submitted = self.submit_requisition(requisition)
        self.assertEqual(submitted["approval_policy_id"], policy["id"])
        self.assertEqual(submitted["minimum_approval_role"], "admin")
        self.err(self.manager, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"], {}, 403,)
        first = self.ok(self.admin, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(first["status"], "submitted")
        approved = self.ok(self.owner, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(approved["status"], "approved")
        deactivated = self.ok(self.admin, "POST", "/api/procurement/approval_policies/%d/deactivate" % policy["id"],)
        self.assertEqual(deactivated["active"], 0)

    def test_requisition_reject_edit_and_resubmit_new_round(self):
        requisition = self.make_requisition(qty=10, cost=500)
        self.submit_requisition(requisition)
        self.err(self.manager, "POST", "/api/procurement/requisitions/%d/reject" % requisition["id"], {}, 422,)
        rejected = self.ok(self.manager, "POST", "/api/procurement/requisitions/%d/reject" % requisition["id"], {"reason": "Quantity too high"},)
        self.assertEqual(rejected["status"], "rejected")
        edited = self.ok(self.staff, "PATCH", "/api/procurement/requisitions/%d" % requisition["id"], {"lines": [{"product_id": self.product["id"], "qty": 5, "estimated_unit_cost_cents": 500,}]},)
        self.assertEqual(edited["status"], "draft")
        self.assertEqual(edited["estimated_total_cents"], 2500)
        resubmitted = self.submit_requisition(edited)
        self.assertEqual(resubmitted["approval_round"], 2)
        approved = self.ok(self.manager, "POST", "/api/procurement/requisitions/%d/approve" % requisition["id"],)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(len(approved["approvals"]), 2)
        self.assertEqual(approved["approval_progress"]["approvals"], 1)

    def test_requisition_atomic_and_tenant_isolation(self):
        self.err(self.staff, "POST", "/api/procurement/requisitions", {"warehouse_id": self.warehouse["id"], "title": "Broken", "lines": [{"product_id": self.product["id"], "qty": 1},
                    {"product_id": self.other_product["id"], "qty": 1},],}, 404,)
        listed = self.ok(self.owner, "GET", "/api/procurement/requisitions")
        self.assertEqual(listed["total"], 0)
        requisition = self.make_requisition()
        self.err(self.other, "GET", "/api/procurement/requisitions/%d" % requisition["id"], {}, 404,)
        other_list = self.ok(self.other, "GET", "/api/procurement/requisitions")
        self.assertEqual(other_list["total"], 0)

    def test_convert_requisition_to_purchase_order_uses_contract_price(self):
        contract = self.make_contract()
        self.make_price_list(contract=contract, unit_cost=400)
        requisition = self.approved_requisition(qty=10, cost=500)
        self.err(self.staff, "POST", "/api/procurement/requisitions/%d/convert_to_purchase_order" % requisition["id"], {"supplier_id": self.supplier["id"], "contract_id": contract["id"]}, 403,)
        order = self.ok(self.buyer, "POST", "/api/procurement/requisitions/%d/convert_to_purchase_order" % requisition["id"], {"supplier_id": self.supplier["id"], "contract_id": contract["id"]}, 201,)
        self.assertEqual(order["subtotal_cents"], 4000)
        self.assertEqual(order["tax_cents"], 400)
        self.assertEqual(order["total_cents"], 4400)
        self.assertEqual(order["price_sources"][0]["source"], "price_list")
        detail = self.ok(self.owner, "GET", "/api/procurement/requisitions/%d" % requisition["id"],)
        self.assertEqual(detail["status"], "converted")

    def test_convert_requisition_to_issued_rfq(self):
        requisition = self.approved_requisition(qty=25, cost=500)
        rfq = self.ok(self.buyer, "POST", "/api/procurement/requisitions/%d/convert_to_rfq" % requisition["id"], {"supplier_ids": [self.supplier["id"], self.supplier2["id"]], "due_date": day(5),
                "issue": True,}, 201,)
        self.assertEqual(rfq["status"], "open")
        self.assertEqual(rfq["requisition_id"], requisition["id"])
        self.assertEqual(rfq["lines"][0]["qty"], 25)
        self.assertEqual(rfq["target_total_cents"], 12500)
        detail = self.ok(self.owner, "GET", "/api/procurement/requisitions/%d" % requisition["id"],)
        self.assertEqual(detail["status"], "sourcing")

    def test_rfq_comparison_scores_price_lead_validity_and_completeness(self):
        rfq = self.make_rfq(supplier_ids=[self.supplier["id"], self.supplier2["id"], self.supplier3["id"]], lines=[{"product_id": self.product["id"], "qty": 100, "target_unit_cost_cents": 500},
                {"product_id": self.product2["id"], "qty": 10, "target_unit_cost_cents": 1000},],)
        slow = self.add_quote(rfq, self.supplier, 500, lead=10, lines=[{"rfq_line_id": rfq["lines"][0]["id"], "unit_cost_cents": 500}, {"rfq_line_id": rfq["lines"][1]["id"], "unit_cost_cents": 1000},
            ],)
        fast = self.add_quote(rfq, self.supplier2, 480, lead=2, freight=1000, lines=[{"rfq_line_id": rfq["lines"][0]["id"], "unit_cost_cents": 480},
                {"rfq_line_id": rfq["lines"][1]["id"], "unit_cost_cents": 900},],)
        partial = self.add_quote(rfq, self.supplier3, 100, lead=1, lines=[{"rfq_line_id": rfq["lines"][0]["id"], "unit_cost_cents": 100}],)
        comparison = self.ok(self.owner, "GET", "/api/procurement/rfqs/%d/comparison" % rfq["id"],)
        self.assertEqual(comparison["target_total_cents"], 60000)
        self.assertEqual(comparison["recommended_quote_id"], fast["id"])
        by_id = {quote["id"]: quote for quote in comparison["quotes"]}
        self.assertEqual(by_id[fast["id"]]["rank"], 1)
        self.assertEqual(by_id[fast["id"]]["total_cents"], 58000)
        self.assertGreater(by_id[fast["id"]]["score"], by_id[slow["id"]]["score"])
        self.assertFalse(by_id[partial["id"]]["eligible"])
        self.assertFalse(by_id[partial["id"]]["complete"])

    def test_rfq_award_creates_purchase_order_and_enforces_segregation(self):
        rfq = self.make_rfq(creator=self.manager)
        first = self.add_quote(rfq, self.supplier, 500, lead=5, freight=500, tax_bps=1000)
        second = self.add_quote(rfq, self.supplier2, 600, lead=5)
        self.err(self.manager, "POST", "/api/procurement/rfqs/%d/award" % rfq["id"], {"quote_id": first["id"]}, 403,)
        awarded = self.ok(self.admin, "POST", "/api/procurement/rfqs/%d/award" % rfq["id"], {"quote_id": first["id"]},)
        self.assertEqual(awarded["status"], "awarded")
        order = awarded["purchase_order"]
        self.assertEqual(order["subtotal_cents"], 50500)
        self.assertEqual(order["tax_cents"], 5050)
        self.assertEqual(order["total_cents"], 55550)
        self.assertEqual(order["procurement_link"]["source_type"], "rfq")
        statuses = {quote["id"]: quote["status"] for quote in awarded["quotes"]}
        self.assertEqual(statuses[first["id"]], "accepted")
        self.assertEqual(statuses[second["id"]], "rejected")

    def test_rfq_award_nonrecommended_quote_needs_reason(self):
        rfq = self.make_rfq()
        best = self.add_quote(rfq, self.supplier, 400, lead=1)
        weak = self.add_quote(rfq, self.supplier2, 900, lead=20, valid_offset=2)
        self.err(self.manager, "POST", "/api/procurement/rfqs/%d/award" % rfq["id"], {"quote_id": weak["id"]}, 422,)
        awarded = self.ok(self.manager, "POST", "/api/procurement/rfqs/%d/award" % rfq["id"], {"quote_id": weak["id"], "reason": "Only supplier with local service cover"},)
        self.assertEqual(awarded["awarded_quote_id"], weak["id"])
        self.assertNotEqual(awarded["awarded_quote_id"], best["id"])

    def test_quote_invitation_duplicate_late_and_withdraw_rules(self):
        rfq = self.make_rfq(supplier_ids=[self.supplier["id"]])
        self.err(self.buyer, "POST", "/api/procurement/rfqs/%d/quotes" % rfq["id"], {"supplier_id": self.supplier2["id"], "valid_until": day(10),
                "lines": [{"rfq_line_id": rfq["lines"][0]["id"], "unit_cost_cents": 400}],}, 403,)
        quote = self.add_quote(rfq, self.supplier, 500)
        with self.assertRaises(ApiError) as caught:
            self.add_quote(rfq, self.supplier, 490)
        self.assertEqual(caught.exception.status, 409)
        withdrawn = self.ok(self.buyer, "POST", "/api/procurement/quotes/%d/withdraw" % quote["id"], {"reason": "Supplier withdrew"},)
        self.assertEqual(withdrawn["status"], "withdrawn")
        comparison = self.ok(self.owner, "GET", "/api/procurement/rfqs/%d/comparison" % rfq["id"])
        self.assertEqual(comparison["quotes"], [])
        late_rfq = self.make_rfq(supplier_ids=[self.supplier["id"]])
        self.err(self.buyer, "POST", "/api/procurement/rfqs/%d/quotes" % late_rfq["id"], {"supplier_id": self.supplier["id"], "quoted_date": day(8), "valid_until": day(20),
                "lines": [{"rfq_line_id": late_rfq["lines"][0]["id"], "unit_cost_cents": 400}],}, 409,)
        late = self.ok(self.manager, "POST", "/api/procurement/rfqs/%d/quotes" % late_rfq["id"], {"supplier_id": self.supplier["id"], "quoted_date": day(8), "valid_until": day(20), "allow_late": True,
                "lines": [{"rfq_line_id": late_rfq["lines"][0]["id"], "unit_cost_cents": 400}],}, 201,)
        self.assertEqual(late["status"], "submitted")

    def test_contract_price_tiers_effective_dates_and_overlap(self):
        contract = self.make_contract()
        price_list = self.ok(self.staff, "POST", "/api/procurement/contracts/%d/price_lists" % contract["id"], {"name": "Contract prices", "effective_from": day(-5), "effective_to": day(5), "lines": [
                    {"product_id": self.product["id"], "unit_cost_cents": 450, "minimum_qty": 1}, {"product_id": self.product["id"], "unit_cost_cents": 400, "minimum_qty": 50},],}, 201,)
        self.ok(self.manager, "POST", "/api/procurement/price_lists/%d/activate" % price_list["id"],)
        small = self.ok(self.owner, "GET", "/api/procurement/price_lookup", query={"product_id": [str(self.product["id"])], "qty": ["10"], "supplier_id": [str(self.supplier["id"])]},)
        bulk = self.ok(self.owner, "GET", "/api/procurement/price_lookup", query={"product_id": [str(self.product["id"])], "qty": ["60"], "supplier_id": [str(self.supplier["id"])]},)
        expired = self.ok(self.owner, "GET", "/api/procurement/price_lookup", query={"product_id": [str(self.product["id"])], "qty": ["10"],
                   "supplier_id": [str(self.supplier["id"])], "as_of": [day(6)]},)
        self.assertEqual(small["price"]["unit_cost_cents"], 450)
        self.assertEqual(bulk["price"]["unit_cost_cents"], 400)
        self.assertFalse(expired["found"])
        overlap = self.make_price_list(contract=contract, unit_cost=430, starts=-1, ends=10, activate=False, name="Overlap",)
        self.err(self.manager, "POST", "/api/procurement/price_lists/%d/activate" % overlap["id"], {}, 409,)

    def test_contract_activation_gate_and_termination_suspends_prices(self):
        contract = self.make_contract(activate=False, reference="CON2")
        price_list = self.make_price_list(contract=contract, activate=False)
        self.err(self.manager, "POST", "/api/procurement/price_lists/%d/activate" % price_list["id"], {}, 409,)
        self.ok(self.manager, "POST", "/api/procurement/contracts/%d/activate" % contract["id"],)
        self.ok(self.manager, "POST", "/api/procurement/price_lists/%d/activate" % price_list["id"],)
        terminated = self.ok(self.manager, "POST", "/api/procurement/contracts/%d/terminate" % contract["id"], {"reason": "Supplier failed service levels"},)
        self.assertEqual(terminated["status"], "terminated")
        detail = self.ok(self.owner, "GET", "/api/procurement/price_lists/%d" % price_list["id"],)
        self.assertEqual(detail["status"], "suspended")
        lookup = self.ok(self.owner, "GET", "/api/procurement/price_lookup", query={"product_id": [str(self.product["id"])]},)
        self.assertFalse(lookup["found"])

    def test_contract_expiry_alerts_are_idempotent_and_acknowledged(self):
        self.make_contract(ends=5, reference="SOON")
        self.make_contract(supplier=self.supplier2, ends=20, reference="LATER")
        self.make_contract(supplier=self.supplier3, ends=80, reference="FAR")
        generated = self.ok(self.manager, "POST", "/api/procurement/contract_alerts/generate", {"within_days": 90}, 201,)
        self.assertEqual(generated["created"], 3)
        severities = {item["contract_reference"]: item["severity"] for item in generated["items"]}
        self.assertEqual(severities["SOON"], "critical")
        self.assertEqual(severities["LATER"], "high")
        self.assertEqual(severities["FAR"], "low")
        again = self.ok(self.manager, "POST", "/api/procurement/contract_alerts/generate", {"within_days": 90}, 201,)
        self.assertEqual(again["created"], 0)
        self.assertEqual(again["existing"], 3)
        alert = generated["items"][0]
        acknowledged = self.ok(self.manager, "POST", "/api/procurement/contract_alerts/%d/acknowledge" % alert["id"],)
        self.assertEqual(acknowledged["status"], "acknowledged")
        open_alerts = self.ok(self.owner, "GET", "/api/procurement/contract_alerts", query={"status": ["open"]},)
        self.assertEqual(open_alerts["total"], 2)

    def test_expire_due_contracts_and_price_lists(self):
        contract = self.make_contract(starts=-30, ends=-1, reference="OLD")
        price_list = self.make_price_list(contract=contract, starts=-30, ends=-1, name="Old prices")
        result = self.ok(self.manager, "POST", "/api/procurement/contracts/expire_due", {"as_of": day(0)},)
        self.assertEqual(result["expired_contract_ids"], [contract["id"]])
        detail = self.ok(self.owner, "GET", "/api/procurement/contracts/%d" % contract["id"])
        self.assertEqual(detail["status"], "expired")
        price_detail = self.ok(self.owner, "GET", "/api/procurement/price_lists/%d" % price_list["id"])
        self.assertEqual(price_detail["status"], "expired")

    def test_renew_contract_copies_price_lines_as_draft(self):
        contract = self.make_contract(reference="RENEW")
        self.make_price_list(contract=contract, unit_cost=410)
        renewed = self.ok(self.staff, "POST", "/api/procurement/contracts/%d/renew" % contract["id"], {"starts_on": day(61), "ends_on": day(425), "reference": "RENEW2"}, 201,)
        self.assertEqual(renewed["status"], "draft")
        self.assertEqual(renewed["renewed_from_id"], contract["id"])
        self.assertEqual(len(renewed["price_lists"]), 1)
        self.assertEqual(renewed["price_lists"][0]["status"], "draft")
        self.assertEqual(renewed["price_lists"][0]["lines"][0]["unit_cost_cents"], 410)

    def test_planning_uses_reorder_demand_and_available_stock(self):
        self.receive_stock(qty=20)
        self.app.create_sales_order(self.buyer, {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 15}],},)
        preview = self.ok(self.owner, "POST", "/api/procurement/plans/preview", {"warehouse_id": self.warehouse["id"], "horizon_days": 30, "lead_time_days": 7, "demand_window_days": 30,
                "product_ids": [self.product["id"]],},)
        self.assertEqual(len(preview["lines"]), 1)
        line = preview["lines"][0]
        self.assertEqual(line["on_hand"], 20)
        self.assertEqual(line["reserved"], 15)
        self.assertEqual(line["available"], 5)
        self.assertEqual(line["demand_qty"], 15)
        self.assertEqual(line["forecast_qty"], 19)
        self.assertEqual(line["target_stock"], 19)
        self.assertEqual(line["suggested_qty"], 14)
        self.assertIn("forecast_demand", line["reasons"])
        self.assertIn("reserved_stock_excluded", line["reasons"])

    def test_planning_counts_incoming_and_prefers_effective_price(self):
        self.receive_stock(qty=20)
        self.app.create_sales_order(self.buyer, {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 15}],},)
        self.make_po(qty=10, cost=500)
        self.make_price_list(supplier=self.supplier2, unit_cost=400)
        preview = self.ok(self.owner, "POST", "/api/procurement/plans/preview", {"warehouse_id": self.warehouse["id"], "horizon_days": 30, "lead_time_days": 7, "demand_window_days": 30,
                "product_ids": [self.product["id"]],},)
        line = preview["lines"][0]
        self.assertEqual(line["incoming_qty"], 10)
        self.assertEqual(line["projected_stock"], 15)
        self.assertEqual(line["suggested_qty"], 4)
        self.assertEqual(line["supplier_id"], self.supplier2["id"])
        self.assertEqual(line["estimated_unit_cost_cents"], 400)
        self.assertEqual(line["price_source"], "price_list")

    def test_plan_generate_approve_and_convert_grouped_purchase_orders(self):
        self.make_price_list(supplier=self.supplier, product=self.product, unit_cost=450)
        self.make_price_list(supplier=self.supplier2, product=self.product2, unit_cost=900, name="Glove prices")
        plan = self.ok(self.staff, "POST", "/api/procurement/plans/generate", {"warehouse_id": self.warehouse["id"], "title": "Weekly plan"}, 201,)
        self.assertEqual(len(plan["lines"]), 2)
        self.err(self.staff, "POST", "/api/procurement/plans/%d/approve" % plan["id"], {}, 403,)
        approved = self.ok(self.manager, "POST", "/api/procurement/plans/%d/approve" % plan["id"],)
        self.assertEqual(approved["status"], "approved")
        converted = self.ok(self.buyer, "POST", "/api/procurement/plans/%d/convert" % plan["id"], {"mode": "purchase_orders", "expected_date": day(10)}, 201,)
        self.assertEqual(converted["status"], "converted")
        self.assertEqual(len(converted["created_purchase_order_ids"]), 2)
        self.assertTrue(all(line["converted_purchase_order_id"] for line in converted["lines"]))
        self.assertEqual(len(converted["purchase_orders"]), 2)

    def test_plan_convert_to_requisition(self):
        plan = self.ok(self.staff, "POST", "/api/procurement/plans/generate", {"warehouse_id": self.warehouse["id"], "product_ids": [self.product["id"]],}, 201,)
        self.ok(self.manager, "POST", "/api/procurement/plans/%d/approve" % plan["id"])
        self.err(self.buyer, "POST", "/api/procurement/plans/%d/convert" % plan["id"], {"mode": "purchase_orders"}, 409,)
        converted = self.ok(self.buyer, "POST", "/api/procurement/plans/%d/convert" % plan["id"], {"mode": "requisition"}, 201,)
        self.assertEqual(converted["status"], "converted")
        requisition = self.ok(self.owner, "GET", "/api/procurement/requisitions/%d" % converted["created_requisition_id"],)
        self.assertEqual(requisition["status"], "draft")
        self.assertEqual(requisition["lines"][0]["qty"], 10)
        self.assertEqual(requisition["estimated_total_cents"], 5000)

    def test_plan_partly_converted_then_supplier_assignment_completes(self):
        plan = self.ok(self.staff, "POST", "/api/procurement/plans/generate", {"warehouse_id": self.warehouse["id"]}, 201,)
        by_product = {line["product_id"]: line for line in plan["lines"]}
        self.ok(self.buyer, "POST", "/api/procurement/plans/%d/lines/%d/supplier" % (plan["id"], by_product[self.product["id"]]["id"]), {"supplier_id": self.supplier["id"]},)
        self.ok(self.manager, "POST", "/api/procurement/plans/%d/approve" % plan["id"])
        partly = self.ok(self.buyer, "POST", "/api/procurement/plans/%d/convert" % plan["id"], {"mode": "purchase_orders"}, 201,)
        self.assertEqual(partly["status"], "partly_converted")
        self.assertEqual(len(partly["skipped_line_ids"]), 1)
        self.ok(self.buyer, "POST", "/api/procurement/plans/%d/lines/%d/supplier" % (plan["id"], by_product[self.product2["id"]]["id"]), {"supplier_id": self.supplier2["id"]},)
        converted = self.ok(self.buyer, "POST", "/api/procurement/plans/%d/convert" % plan["id"], {"mode": "purchase_orders"}, 201,)
        self.assertEqual(converted["status"], "converted")
        self.assertEqual(len(converted["purchase_orders"]), 2)

    def test_plan_preview_include_all_shows_adequate_cover(self):
        self.receive_stock(qty=100)
        preview = self.ok(self.owner, "POST", "/api/procurement/plans/preview", {"warehouse_id": self.warehouse["id"], "product_ids": [self.product["id"]], "include_all": True,},)
        self.assertEqual(preview["lines"][0]["suggested_qty"], 0)
        self.assertIn("stock_cover_adequate", preview["lines"][0]["reasons"])

    def test_goods_receipt_inspection_quarantine_and_purchase_order_sync(self):
        order = self.make_po(qty=20, cost=500)
        receipt = self.make_receipt(order, qty=20)
        self.err(self.receiver, "POST", "/api/procurement/goods_receipts/%d/inspect" % receipt["id"], {"lines": [{"receipt_line_id": receipt["lines"][0]["id"], "accept_qty": 20,}]}, 403,)
        inspected = self.inspect(receipt, accept=12, reject=3, quarantine=5, sampled_qty=10, defect_qty=2, defect_code="DAMAGED",)
        self.assertEqual(inspected["status"], "quarantined")
        self.assertEqual(inspected["totals"]["qty_accepted"], 12)
        self.assertEqual(inspected["totals"]["qty_rejected"], 3)
        self.assertEqual(inspected["totals"]["qty_quarantined"], 5)
        self.assertEqual(inspected["totals"]["qty_pending"], 0)
        self.assertEqual(self.stock_item()["on_hand"], 12)
        purchase_order = self.app.purchase_order_detail(self.owner, order["id"])
        self.assertEqual(purchase_order["status"], "partly_received")
        self.assertEqual(purchase_order["lines"][0]["qty_received"], 12)
        self.assertEqual(inspected["inspections"][0]["defect_qty"], 2)

    def test_quarantine_release_accept_then_reject(self):
        order = self.make_po(qty=20, cost=500)
        receipt = self.make_receipt(order, qty=20)
        quarantined = self.inspect(receipt, quarantine=20)
        self.assertEqual(self.stock_item()["on_hand"], 0)
        line_id = quarantined["lines"][0]["id"]
        released = self.ok(self.manager, "POST", "/api/procurement/goods_receipts/%d/release_quarantine" % receipt["id"], {"lines": [{"receipt_line_id": line_id, "decision": "accept", "qty": 8}]},)
        self.assertEqual(released["status"], "quarantined")
        self.assertEqual(released["totals"]["qty_accepted"], 8)
        self.assertEqual(self.stock_item()["on_hand"], 8)
        finished = self.ok(self.manager, "POST", "/api/procurement/goods_receipts/%d/release_quarantine" % receipt["id"], {"lines": [{"receipt_line_id": line_id, "decision": "reject", "qty": 12}]},)
        self.assertEqual(finished["status"], "partly_accepted")
        self.assertEqual(finished["totals"]["qty_rejected"], 12)
        purchase_order = self.app.purchase_order_detail(self.owner, order["id"])
        self.assertEqual(purchase_order["lines"][0]["qty_received"], 8)

    def test_receipt_overreceive_and_expired_acceptance_rolls_back(self):
        order = self.make_po(qty=10, cost=500)
        self.err(self.receiver, "POST", "/api/procurement/goods_receipts", {"purchase_order_id": order["id"], "lines": [{"purchase_line_id": order["lines"][0]["id"], "qty_received": 11}],}, 409,)
        receipt = self.make_receipt(order, qty=10, expiry_offset=-1)
        self.err(self.inspector, "POST", "/api/procurement/goods_receipts/%d/inspect" % receipt["id"], {"lines": [{"receipt_line_id": receipt["lines"][0]["id"], "accept_qty": 1, "reject_qty": 9,}]},
            422,)
        detail = self.ok(self.owner, "GET", "/api/procurement/goods_receipts/%d" % receipt["id"],)
        self.assertEqual(detail["status"], "awaiting_inspection")
        self.assertEqual(detail["totals"]["qty_pending"], 10)
        self.assertEqual(self.stock_item()["on_hand"], 0)
        rejected = self.inspect(receipt, reject=10)
        self.assertEqual(rejected["status"], "rejected")

    def test_cancelled_receipt_releases_purchase_order_capacity(self):
        order = self.make_po(qty=10, cost=500)
        receipt = self.make_receipt(order, qty=10)
        cancelled = self.ok(self.manager, "POST", "/api/procurement/goods_receipts/%d/cancel" % receipt["id"], {"reason": "Wrong delivery note"},)
        self.assertEqual(cancelled["status"], "cancelled")
        replacement = self.make_receipt(order, qty=10, lot="LOT2")
        self.assertEqual(replacement["status"], "awaiting_inspection")
        standalone = self.ok(self.receiver, "POST", "/api/procurement/goods_receipts", {"supplier_id": self.supplier2["id"], "warehouse_id": self.warehouse["id"], "lines": [{
                        "product_id": self.product2["id"], "qty_received": 3, "unit_cost_cents": 900,}],}, 201,)
        self.assertIsNone(standalone["purchase_order_id"])

    def test_landed_cost_value_allocation_exact_and_applies_to_batches(self):
        order = self.app.create_purchase_order(self.buyer, {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "lines": [
                    {"product_id": self.product["id"], "qty": 10, "unit_cost_cents": 500}, {"product_id": self.product2["id"], "qty": 10, "unit_cost_cents": 1000},],},)
        receipt = self.ok(self.receiver, "POST", "/api/procurement/goods_receipts", {"purchase_order_id": order["id"], "lines": [{"purchase_line_id": order["lines"][0]["id"], "qty_received": 10,
                        "lot": "VALUE1", "expiry_date": day(365),}, {"purchase_line_id": order["lines"][1]["id"], "qty_received": 10, "lot": "VALUE2",},],}, 201,)
        inspected = self.ok(self.inspector, "POST", "/api/procurement/goods_receipts/%d/inspect" % receipt["id"], {"lines": [{"receipt_line_id": receipt["lines"][0]["id"], "accept_qty": 10},
                    {"receipt_line_id": receipt["lines"][1]["id"], "accept_qty": 10},]},)
        landed = self.ok(self.buyer, "POST", "/api/procurement/landed_costs", {"goods_receipt_id": receipt["id"], "title": "Freight", "category": "freight", "allocation_basis": "value",
                "total_cents": 1001, "lines": [{"receipt_line_id": inspected["lines"][0]["id"]}, {"receipt_line_id": inspected["lines"][1]["id"]},],}, 201,)
        allocations = [line["allocated_cents"] for line in landed["lines"]]
        self.assertEqual(allocations, [334, 667])
        self.assertEqual(sum(allocations), 1001)
        applied = self.ok(self.manager, "POST", "/api/procurement/landed_costs/%d/apply" % landed["id"],)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(applied["updated_batches"]), 2)
        self.assertEqual(self.stock_item(self.product)["value_cents"], 5330)
        self.assertEqual(self.stock_item(self.product2)["value_cents"], 10670)

    def test_landed_cost_weight_and_quantity_allocation(self):
        self.assertEqual(allocate_cents(401, [10, 30]), [100, 301])
        order = self.app.create_purchase_order(self.buyer, {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "lines": [
                    {"product_id": self.product["id"], "qty": 10, "unit_cost_cents": 500}, {"product_id": self.product2["id"], "qty": 10, "unit_cost_cents": 500},],},)
        receipt = self.ok(self.receiver, "POST", "/api/procurement/goods_receipts", {"purchase_order_id": order["id"], "lines": [{"purchase_line_id": order["lines"][0]["id"], "qty_received": 10,
                        "lot": "WEIGHT1", "expiry_date": day(365), "weight_grams_per_unit": 100,}, {"purchase_line_id": order["lines"][1]["id"], "qty_received": 10, "lot": "WEIGHT2",
                        "weight_grams_per_unit": 300,},],}, 201,)
        inspected = self.ok(self.inspector, "POST", "/api/procurement/goods_receipts/%d/inspect" % receipt["id"], {"lines": [{"receipt_line_id": receipt["lines"][0]["id"], "accept_qty": 10},
                    {"receipt_line_id": receipt["lines"][1]["id"], "accept_qty": 10},]},)
        landed = self.ok(self.buyer, "POST", "/api/procurement/landed_costs", {"goods_receipt_id": receipt["id"], "title": "Duty by weight", "category": "duty", "allocation_basis": "weight",
                "total_cents": 800, "lines": [{"receipt_line_id": inspected["lines"][0]["id"]}, {"receipt_line_id": inspected["lines"][1]["id"]},],}, 201,)
        self.assertEqual([line["allocated_cents"] for line in landed["lines"]], [200, 600])

    def test_landed_cost_invalid_weight_rolls_back_and_void(self):
        order = self.make_po(qty=10, cost=500)
        receipt = self.make_receipt(order, qty=10, weight=0)
        inspected = self.inspect(receipt, accept=10)
        self.err(self.buyer, "POST", "/api/procurement/landed_costs", {"goods_receipt_id": receipt["id"], "title": "Freight", "allocation_basis": "weight", "total_cents": 100,
                "lines": [{"receipt_line_id": inspected["lines"][0]["id"]}],}, 422,)
        listed = self.ok(self.owner, "GET", "/api/procurement/landed_costs")
        self.assertEqual(listed["total"], 0)
        landed = self.ok(self.buyer, "POST", "/api/procurement/landed_costs", {"goods_receipt_id": receipt["id"], "title": "Handling", "allocation_basis": "quantity", "total_cents": 100,
                "lines": [{"receipt_line_id": inspected["lines"][0]["id"]}],}, 201,)
        voided = self.ok(self.manager, "POST", "/api/procurement/landed_costs/%d/void" % landed["id"], {"reason": "Charged twice"},)
        self.assertEqual(voided["status"], "void")
        self.err(self.manager, "POST", "/api/procurement/landed_costs/%d/apply" % landed["id"], {}, 409,)

    def test_supplier_return_stock_debit_note_and_settlement(self):
        batch = self.receive_stock(qty=20)
        supplier_return = self.ok(self.staff, "POST", "/api/procurement/supplier_returns", {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "reason": "Damaged packaging",
                "lines": [{"batch_id": batch["batch_id"], "qty": 5}],}, 201,)
        self.assertEqual(supplier_return["goods_total_cents"], 2500)
        self.assertEqual(supplier_return["tax_cents"], 250)
        self.assertEqual(supplier_return["total_cents"], 2750)
        self.err(self.staff, "POST", "/api/procurement/supplier_returns/%d/approve" % supplier_return["id"], {}, 403,)
        self.ok(self.manager, "POST", "/api/procurement/supplier_returns/%d/approve" % supplier_return["id"],)
        shipped = self.ok(self.buyer, "POST", "/api/procurement/supplier_returns/%d/ship" % supplier_return["id"], {"reference": "DNTEST1", "due_date": day(14)},)
        self.assertEqual(shipped["status"], "shipped")
        self.assertEqual(shipped["debit_note"]["reference"], "DNTEST1")
        self.assertEqual(shipped["debit_note"]["total_cents"], 2750)
        self.assertEqual(self.stock_item()["on_hand"], 15)
        settled = self.ok(self.buyer, "POST", "/api/procurement/debit_notes/%d/settle" % shipped["debit_note"]["id"], {"settlement_reference": "CREDIT42"},)
        self.assertEqual(settled["status"], "settled")
        self.assertEqual(settled["settlement_reference"], "CREDIT42")

    def test_quarantine_return_creates_debit_without_stock_movement(self):
        order = self.make_po(qty=10, cost=500)
        receipt = self.make_receipt(order, qty=10)
        quarantined = self.inspect(receipt, quarantine=10)
        supplier_return = self.ok(self.staff, "POST", "/api/procurement/supplier_returns", {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "purchase_order_id": order["id"],
                "goods_receipt_id": receipt["id"], "reason": "Failed quality checks", "lines": [{"source_type": "quarantine", "receipt_line_id": quarantined["lines"][0]["id"], "qty": 4,}],}, 201,)
        self.ok(self.manager, "POST", "/api/procurement/supplier_returns/%d/approve" % supplier_return["id"],)
        shipped = self.ok(self.buyer, "POST", "/api/procurement/supplier_returns/%d/ship" % supplier_return["id"],)
        self.assertEqual(shipped["debit_note"]["total_cents"], 2200)
        detail = self.ok(self.owner, "GET", "/api/procurement/goods_receipts/%d" % receipt["id"],)
        self.assertEqual(detail["totals"]["qty_quarantined"], 6)
        self.assertEqual(detail["totals"]["qty_returned"], 4)
        self.assertEqual(self.stock_item()["on_hand"], 0)

    def test_supplier_return_cannot_take_reserved_stock(self):
        batch = self.receive_stock(qty=10)
        self.app.create_sales_order(self.buyer, {"warehouse_id": self.warehouse["id"], "lines": [{"product_id": self.product["id"], "qty": 8}],},)
        self.err(self.staff, "POST", "/api/procurement/supplier_returns", {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "reason": "Too many",
                "lines": [{"batch_id": batch["batch_id"], "qty": 3}],}, 409,)
        supplier_return = self.ok(self.staff, "POST", "/api/procurement/supplier_returns", {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "reason": "Available units only",
                "lines": [{"batch_id": batch["batch_id"], "qty": 2}],}, 201,)
        self.ok(self.manager, "POST", "/api/procurement/supplier_returns/%d/approve" % supplier_return["id"],)
        self.ok(self.buyer, "POST", "/api/procurement/supplier_returns/%d/ship" % supplier_return["id"], {"issue_debit_note": False},)
        item = self.stock_item()
        self.assertEqual((item["on_hand"], item["reserved"], item["available"]), (8, 8, 0))
        debit = self.ok(self.buyer, "POST", "/api/procurement/supplier_returns/%d/debit_note" % supplier_return["id"], {"reference": "DNRESERVED"}, 201,)
        self.assertEqual(debit["status"], "issued")

    def make_bill(self, order, qty=20, unit_cost=500, tax=1000, reference="BILL1", freight=0, creator=None):
        return self.ok(creator or self.buyer, "POST", "/api/procurement/supplier_bills", {"supplier_id": order["supplier_id"], "purchase_order_id": order["id"], "reference": reference,
                "bill_date": day(0), "due_date": day(30), "freight_cents": freight, "tax_cents": tax, "lines": [{"purchase_line_id": order["lines"][0]["id"], "qty": qty, "unit_cost_cents": unit_cost,}
                ],}, 201,)

    def test_three_way_match_exact_amounts(self):
        order = self.make_po(qty=20, cost=500)
        receipt = self.make_receipt(order, qty=20)
        self.inspect(receipt, accept=20)
        bill = self.make_bill(order)
        self.assertEqual(bill["total_cents"], 11000)
        match = self.ok(self.staff, "POST", "/api/procurement/supplier_bills/%d/match" % bill["id"], {}, 201,)
        self.assertEqual(match["status"], "matched")
        self.assertEqual(match["purchase_order_total_cents"], 11000)
        self.assertEqual(match["receipt_value_cents"], 10000)
        self.assertEqual(match["bill_total_cents"], 11000)
        self.assertEqual(match["expected_total_cents"], 11000)
        self.assertEqual(match["variance_cents"], 0)
        self.assertEqual(match["lines"][0]["status"], "matched")
        detail = self.ok(self.owner, "GET", "/api/procurement/supplier_bills/%d" % bill["id"])
        self.assertEqual(detail["status"], "matched")

    def test_three_way_match_nets_issued_debit_notes(self):
        order = self.make_po(qty=20, cost=500)
        receipt = self.make_receipt(order, qty=20)
        inspected = self.inspect(receipt, accept=20)
        batch_id = inspected["lines"][0]["batch_id"]
        supplier_return = self.ok(self.staff, "POST", "/api/procurement/supplier_returns", {"supplier_id": self.supplier["id"], "warehouse_id": self.warehouse["id"], "purchase_order_id": order["id"],
                "goods_receipt_id": receipt["id"], "reason": "Two damaged units", "lines": [{"batch_id": batch_id, "qty": 2}],}, 201,)
        self.ok(self.manager, "POST", "/api/procurement/supplier_returns/%d/approve" % supplier_return["id"],)
        self.ok(self.buyer, "POST", "/api/procurement/supplier_returns/%d/ship" % supplier_return["id"],)
        bill = self.make_bill(order)
        match = self.ok(self.staff, "POST", "/api/procurement/supplier_bills/%d/match" % bill["id"], {}, 201,)
        self.assertEqual(match["debit_notes_cents"], 1100)
        self.assertEqual(match["net_payable_cents"], 9900)

    def test_three_way_price_variance_and_override_segregation(self):
        order = self.make_po(qty=20, cost=500)
        receipt = self.make_receipt(order, qty=20)
        self.inspect(receipt, accept=20)
        bill = self.make_bill(order, unit_cost=550, tax=1100)
        match = self.ok(self.manager, "POST", "/api/procurement/supplier_bills/%d/match" % bill["id"], {}, 201,)
        self.assertEqual(match["status"], "exception")
        self.assertEqual(match["variance_cents"], 1100)
        self.assertEqual(match["lines"][0]["price_variance_cents"], 1000)
        self.err(self.manager, "POST", "/api/procurement/three_way_matches/%d/approve_override" % match["id"], {"reason": "Price rise agreed"}, 403,)
        approved = self.ok(self.admin, "POST", "/api/procurement/three_way_matches/%d/approve_override" % match["id"], {"reason": "Price rise agreed in writing"},)
        self.assertEqual(approved["status"], "approved_override")
        self.assertEqual(approved["bill_status"], "approved_for_payment")

    def test_three_way_billed_more_than_accepted_is_exception(self):
        order = self.make_po(qty=20, cost=500)
        receipt = self.make_receipt(order, qty=20)
        self.inspect(receipt, accept=12, reject=8)
        bill = self.make_bill(order, qty=20, tax=1000)
        match = self.ok(self.staff, "POST", "/api/procurement/supplier_bills/%d/match" % bill["id"], {"tolerance_cents": 100000}, 201,)
        self.assertEqual(match["status"], "exception")
        self.assertEqual(match["expected_total_cents"], 6600)
        self.assertEqual(match["variance_cents"], 4400)
        self.assertEqual(match["lines"][0]["status"], "billed_more_than_accepted")
        self.assertEqual(match["lines"][0]["quantity_variance"], 8)

    def test_supplier_bill_duplicate_and_total_mismatch_roll_back(self):
        order = self.make_po(qty=20, cost=500)
        self.err(self.buyer, "POST", "/api/procurement/supplier_bills", {"supplier_id": self.supplier["id"], "purchase_order_id": order["id"], "reference": "BADTOTAL", "tax_cents": 1000,
                "total_cents": 9999, "lines": [{"purchase_line_id": order["lines"][0]["id"], "qty": 20, "unit_cost_cents": 500,}],}, 422,)
        bill = self.make_bill(order, reference="ONLYONCE")
        self.assertEqual(bill["reference"], "ONLYONCE")
        with self.assertRaises(ApiError) as caught:
            self.make_bill(order, reference="ONLYONCE")
        self.assertEqual(caught.exception.status, 409)
        listed = self.ok(self.owner, "GET", "/api/procurement/supplier_bills")
        self.assertEqual(listed["total"], 1)

    def test_supplier_scorecard_quality_lead_price_and_compliance(self):
        rfq = self.make_rfq()
        self.add_quote(rfq, self.supplier, 550, lead=5)
        self.add_quote(rfq, self.supplier2, 500, lead=5)
        order = self.make_po(qty=20, cost=500, expected_offset=0)
        receipt = self.make_receipt(order, qty=20, received_offset=0)
        self.inspect(receipt, accept=18, reject=2, sampled_qty=20, defect_qty=1)
        bill = self.make_bill(order, qty=18, tax=900)
        match = self.ok(self.staff, "POST", "/api/procurement/supplier_bills/%d/match" % bill["id"], {}, 201,)
        self.assertEqual(match["status"], "matched")
        scorecard = self.ok(self.owner, "GET", "/api/procurement/suppliers/%d/scorecard" % self.supplier["id"],)
        self.assertEqual(scorecard["quality_rate_bps"], 9000)
        self.assertEqual(scorecard["defect_rate_bps"], 500)
        self.assertEqual(scorecard["average_lead_time_days"], 0)
        self.assertEqual(scorecard["on_time_rate_bps"], 10000)
        self.assertEqual(scorecard["price_premium_bps"], 1000)
        self.assertEqual(scorecard["bill_accuracy_bps"], 10000)
        self.assertGreater(scorecard["overall_score"], 80)
        self.assertEqual(set(scorecard["components"]), {"quality", "delivery", "price", "compliance"})
        snapshot = self.ok(self.manager, "POST", "/api/procurement/scorecards/snapshot", {"supplier_id": self.supplier["id"]}, 201,)
        self.assertIn("snapshot_id", snapshot)
        row = self.app.db.one("SELECT * FROM procurement_supplier_scorecards WHERE id=?", (snapshot["snapshot_id"],),)
        self.assertEqual(row["supplier_id"], self.supplier["id"])

    def test_scorecard_list_ranks_suppliers_without_data_last(self):
        order = self.make_po(qty=10, cost=500, expected_offset=0)
        receipt = self.make_receipt(order, qty=10)
        self.inspect(receipt, accept=10)
        result = self.ok(self.owner, "GET", "/api/procurement/scorecards")
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["items"][0]["supplier_id"], self.supplier["id"])
        self.assertIsNotNone(result["items"][0]["overall_score"])
        self.assertIsNone(result["items"][-1]["overall_score"])
        self.assertEqual(result["items"][-1]["data_completeness_bps"], 0)

    def test_dashboard_counts_and_audit_chain(self):
        requisition = self.make_requisition()
        self.submit_requisition(requisition)
        self.make_rfq()
        order = self.make_po(qty=10, cost=500)
        receipt = self.make_receipt(order, qty=10)
        self.inspect(receipt, quarantine=4, accept=6)
        self.make_contract(ends=10, reference="DASH")
        dashboard = self.ok(self.owner, "GET", "/api/procurement/dashboard")
        self.assertEqual(dashboard["requisitions_awaiting_approval"], 1)
        self.assertEqual(dashboard["open_rfqs"], 1)
        self.assertEqual(dashboard["quarantined_qty"], 4)
        self.assertEqual(dashboard["quarantine_value_cents"], 2000)
        self.assertEqual(dashboard["contracts_expiring_30_days"], 1)
        actions = {row["action"] for row in self.app.db.query("SELECT action FROM audit_log WHERE org_id=?", (self.org_id,))}
        self.assertIn("procurement.requisition.submitted", actions)
        self.assertIn("procurement.goods_receipt.inspected", actions)
        self.assertTrue(self.app.verify_audit(self.owner)["valid"])

    def test_rbac_and_token_scope_are_enforced(self):
        self.err(self.viewer, "POST", "/api/procurement/requisitions", {"warehouse_id": self.warehouse["id"], "title": "No", "lines": [{"product_id": self.product["id"], "qty": 1}],}, 403,)
        read_only_staff = self.ctx(self.staff["user_id"], "staff", scopes=["read"])
        self.err(read_only_staff, "POST", "/api/procurement/requisitions", {"warehouse_id": self.warehouse["id"], "title": "No write scope", "lines": [{"product_id": self.product["id"], "qty": 1}],},
            403,)
        listed = self.ok(read_only_staff, "GET", "/api/procurement/requisitions")
        self.assertEqual(listed["total"], 0)
        self.err(self.staff, "POST", "/api/procurement/contracts/expire_due", {}, 403,)


if __name__ == "__main__":
    unittest.main()
