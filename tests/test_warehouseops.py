import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stockvault.app import App, ApiError
from stockvault.warehouseops import SCHEMA, WarehouseOpsService


class WarehouseOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        status, data, _ = self.app.register({"org_name": "Acme Stores", "name": "Owner", "email": "owner@example.com", "password": "StrongPass123"}, {})
        self.assertEqual(status, 201, data)
        self.ctx = {"user_id": data["user"]["id"], "org_id": data["org"]["id"], "role": "owner", "scopes": ["read", "write", "admin"]}
        self.service = WarehouseOpsService(self.app)
        self.warehouse = self.app.create_simple(self.ctx, "warehouses", {"name": "Main", "code": "MAIN"}, [("name", "text", True), ("code", "text", True), ("address", "text", False)])
        self.customer = self.app.create_simple(self.ctx, "customers", {"name": "City Clinic", "email": "clinic@example.com"},
            [("name", "text", True), ("email", "text", False), ("phone", "text", False), ("address", "text", False), ("tax_id", "text", False)])
        self.product = self.make_product("MED1", "Medicine", 500, 900, "Medicine")
        self.product2 = self.make_product("SUP1", "Supplies", 200, 400, "Supplies")
        self.zone = self.call("POST", "/api/warehouseops/zones", {"warehouse_id": self.warehouse["id"], "code": "STORE", "name": "Main storage", "zone_type": "storage"})[1]
        self.pick_zone = self.call("POST", "/api/warehouseops/zones", {"warehouse_id": self.warehouse["id"], "code": "PICK", "name": "Pick face", "zone_type": "pick"})[1]
        self.reserve_zone = self.call("POST", "/api/warehouseops/zones", {"warehouse_id": self.warehouse["id"], "code": "RESERVE", "name": "Reserve", "zone_type": "reserve"})[1]
        self.bin_a = self.make_bin(self.zone["id"], "A01", aisle="1", bay="1", capacity_units=100)
        self.bin_b = self.make_bin(self.zone["id"], "A02", aisle="1", bay="2", capacity_units=100)
        self.pick_bin = self.make_bin(self.pick_zone["id"], "P01", aisle="2", bay="1", bin_type="pick_face", capacity_units=50)
        self.reserve_bin = self.make_bin(self.reserve_zone["id"], "R01", aisle="9", bay="1", bin_type="reserve", capacity_units=200)

    def tearDown(self):
        self.tmp.cleanup()

    def make_product(self, sku, name, cost, price, category):
        return self.app.create_simple(self.ctx, "products", {"sku": sku, "name": name, "category": category, "cost_cents": cost, "price_cents": price, "track_expiry": True},
            [("sku", "text", True), ("barcode", "text", False), ("name", "text", True), ("category", "text", False), ("unit", "text", False), ("cost_cents", "int", False),
             ("price_cents", "int", False), ("reorder_level", "int", False), ("track_expiry", "bool", False)])

    def make_bin(self, zone_id, code, **extra):
        body = {"zone_id": zone_id, "code": code, "level": "1", "position": "1"}
        body.update(extra)
        status, data = self.call("POST", "/api/warehouseops/bins", body)
        self.assertEqual(status, 201, data)
        return data

    def call(self, method, path, body=None, query=None, ctx=None):
        return self.service.handle(method, path, query or {}, body or {}, ctx or self.ctx)

    def receive(self, qty=100, lot="L1", expiry="2030-01-01", product=None):
        result = self.app.receive_stock(self.ctx, {"product_id": (product or self.product)["id"], "warehouse_id": self.warehouse["id"], "qty": qty, "lot": lot, "expiry_date": expiry})
        return result["batch_id"]

    def putaway(self, batch_id, qty, bin_id):
        status, task = self.call("POST", "/api/warehouseops/putaway/tasks", {"batch_id": batch_id, "qty": qty, "bin_id": bin_id})
        self.assertEqual(status, 201, task)
        status, done = self.call("POST", "/api/warehouseops/putaway/tasks/%d/complete" % task["id"], {"qty": qty, "bin_id": bin_id})
        self.assertEqual(status, 200, done)
        return done

    def sales_order(self, qty=10, reserve=True, product=None):
        return self.app.create_sales_order(self.ctx, {"customer_id": self.customer["id"], "warehouse_id": self.warehouse["id"], "reserve": reserve,
            "lines": [{"product_id": (product or self.product)["id"], "qty": qty}]})

    def wave_for(self, order, release=True):
        status, wave = self.call("POST", "/api/warehouseops/waves", {"warehouse_id": self.warehouse["id"], "sales_order_ids": [order["id"]]})
        self.assertEqual(status, 201, wave)
        if release:
            status, wave = self.call("POST", "/api/warehouseops/waves/%d/release" % wave["id"], {})
            self.assertEqual(status, 200, wave)
        return wave

    def pick_all(self, wave):
        for task in wave["pick_tasks"]:
            status, result = self.call("POST", "/api/warehouseops/picking/tasks/%d/confirm" % task["id"], {"qty_picked": task["qty_planned"]})
            self.assertEqual(status, 200, result)

    def packed_carton(self, order, qty, batch_id=None):
        status, carton = self.call("POST", "/api/warehouseops/packing/cartons", {"warehouse_id": self.warehouse["id"], "sales_order_id": order["id"],
            "tare_weight_grams": 200, "max_weight_grams": 20000, "length_mm": 400, "width_mm": 300, "height_mm": 200})
        self.assertEqual(status, 201, carton)
        status, carton = self.call("POST", "/api/warehouseops/packing/cartons/%d/items" % carton["id"], {"product_id": self.product["id"], "batch_id": batch_id, "qty": qty,
             "unit_weight_grams": 100, "unit_volume_cm3": 500})
        self.assertEqual(status, 201, carton)
        status, carton = self.call("POST", "/api/warehouseops/packing/cartons/%d/close" % carton["id"], {})
        self.assertEqual(status, 200, carton)
        return carton

    def test_schema_is_idempotent(self):
        self.app.db.connect().executescript(SCHEMA)
        WarehouseOpsService(self.app)
        tables = {row["name"] for row in self.app.db.query("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("wo_bins", tables)
        self.assertIn("wo_recalls", tables)

    def test_zone_bin_capacity_and_route_sequence(self):
        self.assertLess(self.bin_a["pick_sequence"], self.bin_b["pick_sequence"])
        batch_id = self.receive(40)
        self.putaway(batch_id, 25, self.bin_a["id"])
        status, detail = self.call("GET", "/api/warehouseops/bins/%d" % self.bin_a["id"])
        self.assertEqual(status, 200)
        self.assertEqual(detail["used_units"], 25)
        self.assertEqual(detail["free_units"], 75)
        self.assertEqual(detail["stock"][0]["lot"], "L1")
        status, capacity = self.call("GET", "/api/warehouseops/zones/%d/capacity" % self.zone["id"])
        self.assertEqual(capacity["used_units"], 25)

    def test_duplicate_codes_and_tenant_isolation(self):
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/warehouseops/zones", {"warehouse_id": self.warehouse["id"], "code": "STORE", "name": "Copy"})
        self.assertEqual(caught.exception.status, 409)
        _, other, _ = self.app.register({"org_name": "Other", "name": "Other", "email": "other@example.com", "password": "StrongPass123"}, {})
        other_ctx = {"user_id": other["user"]["id"], "org_id": other["org"]["id"], "role": "owner", "scopes": ["read", "write", "admin"]}
        self.assertEqual(self.call("GET", "/api/warehouseops/bins", ctx=other_ctx)[1]["total"], 0)
        with self.assertRaises(ApiError) as caught:
            self.call("GET", "/api/warehouseops/bins/%d" % self.bin_a["id"], ctx=other_ctx)
        self.assertEqual(caught.exception.status, 404)

    def test_bin_capacity_and_blocked_bin(self):
        small = self.make_bin(self.zone["id"], "SMALL", capacity_units=5)
        batch_id = self.receive(20)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/putaway/tasks", {"batch_id": batch_id, "qty": 6, "bin_id": small["id"]})
        self.call("PATCH", "/api/warehouseops/bins/%d" % small["id"], {"status": "blocked"})
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/putaway/tasks", {"batch_id": batch_id, "qty": 1, "bin_id": small["id"]})
        self.putaway(batch_id, 5, self.bin_a["id"])
        with self.assertRaises(ApiError):
            self.call("PATCH", "/api/warehouseops/bins/%d" % self.bin_a["id"], {"capacity_units": 4})

    def test_putaway_rule_suggestion(self):
        status, rule = self.call("POST", "/api/warehouseops/putaway/rules", {"warehouse_id": self.warehouse["id"], "product_id": self.product["id"],
            "zone_id": self.reserve_zone["id"], "bin_type": "reserve", "priority": 10})
        self.assertEqual(status, 201, rule)
        batch_id = self.receive(30)
        status, result = self.call("POST", "/api/warehouseops/putaway/suggest", {"batch_id": batch_id, "qty": 10})
        self.assertEqual(status, 200)
        self.assertEqual(result["suggestions"][0]["id"], self.reserve_bin["id"])
        self.assertIn("product rule", result["suggestions"][0]["reasons"])

    def test_putaway_task_locations_and_labour(self):
        batch_id = self.receive(50)
        task = self.putaway(batch_id, 35, self.bin_b["id"])
        self.assertEqual(task["status"], "completed")
        status, locations = self.call("GET", "/api/warehouseops/locations")
        item = next(row for row in locations["items"] if row["batch_id"] == batch_id)
        self.assertEqual((item["located"], item["unlocated"]), (35, 15))
        labour = self.call("GET", "/api/warehouseops/labour/tasks", query={"task_type": "putaway"})[1]["items"]
        self.assertEqual(labour[0]["status"], "completed")
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/putaway/tasks", {"batch_id": batch_id, "qty": 16, "bin_id": self.bin_a["id"]})

    def test_wave_draft_order_fefo_and_route(self):
        late = self.receive(10, "LATE", "2031-01-01")
        early = self.receive(10, "EARLY", "2030-01-01")
        self.putaway(late, 10, self.bin_a["id"])
        self.putaway(early, 10, self.bin_b["id"])
        order = self.sales_order(12, reserve=False)
        wave = self.wave_for(order)
        allocations = wave["allocations"]
        self.assertEqual([(row["lot"], row["qty_allocated"]) for row in allocations], [("LATE", 2), ("EARLY", 10)])
        self.assertEqual([row["route_sequence"] for row in wave["pick_tasks"]], sorted(row["route_sequence"] for row in wave["pick_tasks"]))
        detail = self.app.sales_order_detail(self.ctx, order["id"])
        self.assertEqual(detail["status"], "reserved")

    def test_wave_reserved_order_and_pick_completion(self):
        batch_id = self.receive(20)
        self.putaway(batch_id, 20, self.bin_a["id"])
        order = self.sales_order(8, reserve=True)
        wave = self.wave_for(order)
        self.pick_all(wave)
        status, detail = self.call("GET", "/api/warehouseops/waves/%d" % wave["id"])
        self.assertEqual(detail["status"], "picked")
        self.assertEqual(detail["qty_picked"], 8)
        bin_detail = self.call("GET", "/api/warehouseops/bins/%d" % self.bin_a["id"])[1]
        self.assertEqual(bin_detail["used_units"], 12)

    def test_wave_insufficient_stock_rolls_back(self):
        self.receive(5)
        order = self.sales_order(6, reserve=False)
        wave = self.wave_for(order, release=False)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/waves/%d/release" % wave["id"], {})
        self.assertEqual(self.app.sales_order_detail(self.ctx, order["id"])["status"], "draft")
        self.assertEqual(self.app.db.query("SELECT * FROM reservations"), [])

    def test_short_pick_blocks_dispatch(self):
        batch_id = self.receive(10)
        order = self.sales_order(10)
        wave = self.wave_for(order)
        task = wave["pick_tasks"][0]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/picking/tasks/%d/confirm" % task["id"], {"qty_picked": 7, "close": True})
        result = self.call("POST", "/api/warehouseops/picking/tasks/%d/confirm" % task["id"], {"qty_picked": 7, "close": True, "short_reason": "damaged units"})[1]
        self.assertEqual(result["status"], "short")
        carton = self.packed_carton(order, 7, batch_id)
        shipment = self.call("POST", "/api/warehouseops/shipments", {"sales_order_id": order["id"], "carton_ids": [carton["id"]]})[1]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/shipments/%d/dispatch" % shipment["id"], {})

    def test_packing_carton_weight_volume_and_billable(self):
        batch_id = self.receive(20)
        order = self.sales_order(10)
        wave = self.wave_for(order)
        self.pick_all(wave)
        carton = self.packed_carton(order, 10, batch_id)
        self.assertEqual(carton["status"], "closed")
        self.assertEqual(carton["units"], 10)
        self.assertEqual(carton["gross_weight_grams"], 1200)
        self.assertEqual(carton["internal_volume_cm3"], 24000)
        self.assertEqual(carton["dimensional_weight_grams"], 4800)
        self.assertEqual(carton["billable_weight_grams"], 4800)

    def test_carton_cannot_exceed_picked_or_capacity(self):
        self.receive(20)
        order = self.sales_order(5)
        wave = self.wave_for(order)
        self.pick_all(wave)
        carton = self.call("POST", "/api/warehouseops/packing/cartons", {"warehouse_id": self.warehouse["id"], "sales_order_id": order["id"], "max_weight_grams": 250})[1]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/packing/cartons/%d/items" % carton["id"], {"product_id": self.product["id"], "qty": 6, "unit_weight_grams": 10})
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/packing/cartons/%d/items" % carton["id"], {"product_id": self.product["id"], "qty": 5, "unit_weight_grams": 100})

    def test_carrier_shipment_dispatch_consumes_stock_and_serial(self):
        batch_id = self.receive(20)
        self.putaway(batch_id, 20, self.bin_a["id"])
        order = self.sales_order(6)
        serial = self.call("POST", "/api/warehouseops/serials", {"product_id": self.product["id"], "batch_id": batch_id,
            "warehouse_id": self.warehouse["id"], "serial_number": "SN100", "status": "reserved", "sales_order_id": order["id"]})[1]
        wave = self.wave_for(order)
        self.pick_all(wave)
        carton = self.packed_carton(order, 6, batch_id)
        carrier = self.call("POST", "/api/warehouseops/carriers", {"code": "FAST", "name": "Fast Courier", "tracking_url_template": "https://example.com/track/{tracking}"})[1]
        shipment = self.call("POST", "/api/warehouseops/shipments", {"sales_order_id": order["id"], "carrier_id": carrier["id"], "tracking_number": "TRK100", "carton_ids": [carton["id"]]})[1]
        self.assertIn("TRK100", shipment["tracking_url"])
        dispatched = self.call("POST", "/api/warehouseops/shipments/%d/dispatch" % shipment["id"], {})[1]
        self.assertEqual(dispatched["status"], "dispatched")
        detail = self.app.sales_order_detail(self.ctx, order["id"])
        self.assertEqual((detail["status"], detail["cogs_cents"]), ("shipped", 3000))
        stock = self.app.stock_summary(self.ctx, {})["items"][0]
        self.assertEqual((stock["on_hand"], stock["reserved"]), (14, 0))
        serial_detail = self.call("GET", "/api/warehouseops/serials/%d" % serial["id"])[1]
        self.assertEqual(serial_detail["status"], "shipped")

    def test_tracking_lifecycle_and_invalid_transition(self):
        self.receive(5)
        order = self.sales_order(2)
        shipment = self.call("POST", "/api/warehouseops/shipments", {"sales_order_id": order["id"]})[1]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/shipments/%d/events" % shipment["id"], {"status": "delivered"})
        self.call("POST", "/api/warehouseops/shipments/%d/dispatch" % shipment["id"], {})
        for status in ("in_transit", "out_for_delivery", "delivered"):
            shipment = self.call("POST", "/api/warehouseops/shipments/%d/events" % shipment["id"], {"status": status, "location": "Lagos"})[1]
        self.assertEqual(shipment["status"], "delivered")
        self.assertTrue(shipment["delivered_at"])
        self.assertEqual(len(shipment["events"]), 5)

    def test_delivery_exception_and_resolution(self):
        self.receive(5)
        order = self.sales_order(2)
        shipment = self.call("POST", "/api/warehouseops/shipments", {"sales_order_id": order["id"]})[1]
        self.call("POST", "/api/warehouseops/shipments/%d/dispatch" % shipment["id"], {})
        shipment = self.call("POST", "/api/warehouseops/shipments/%d/exceptions" % shipment["id"], {"exception_type": "address", "severity": "high", "description": "Gate locked"})[1]
        self.assertEqual(shipment["status"], "exception")
        exception_id = shipment["exceptions"][0]["id"]
        shipment = self.call("POST", "/api/warehouseops/exceptions/%d/resolve" % exception_id, {"resolution": "Customer met rider", "next_status": "delivered"})[1]
        self.assertEqual(shipment["status"], "delivered")
        self.assertEqual(shipment["exceptions"][0]["status"], "resolved")

    def test_serial_lifecycle(self):
        batch_id = self.receive(5)
        serial = self.call("POST", "/api/warehouseops/serials", {"product_id": self.product["id"], "batch_id": batch_id,
            "warehouse_id": self.warehouse["id"], "bin_id": self.bin_a["id"], "serial_number": "SN200"})[1]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/serials/%d/transition" % serial["id"], {"status": "delivered"})
        for status in ("reserved", "picked", "packed", "shipped", "delivered", "returned", "in_stock"):
            serial = self.call("POST", "/api/warehouseops/serials/%d/transition" % serial["id"], {"status": status})[1]
        self.assertEqual(serial["status"], "in_stock")
        self.assertEqual(len(serial["events"]), 8)

    def test_serial_bulk_and_duplicate_rollback(self):
        result = self.call("POST", "/api/warehouseops/serials/bulk", {"product_id": self.product["id"], "prefix": "SN", "start": 300, "count": 3, "width": 5})[1]
        self.assertEqual(result["serial_numbers"], ["SN00300", "SN00301", "SN00302"])
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/serials/bulk", {"product_id": self.product["id"], "serial_numbers": ["NEW1", "SN00300"]})
        self.assertEqual(self.call("GET", "/api/warehouseops/serials", query={"q": "NEW1"})[1]["total"], 0)

    def make_kit(self):
        finished = self.make_product("KIT1", "Care Kit", 0, 2000, "Kits")
        status, kit = self.call("POST", "/api/warehouseops/kits", {"finished_product_id": finished["id"], "code": "CAREKIT", "name": "Care kit", "yield_qty": 1,
            "components": [{"product_id": self.product["id"], "qty": 2}, {"product_id": self.product2["id"], "qty": 3}]})
        self.assertEqual(status, 201, kit)
        return finished, kit

    def test_kit_assembly_consumes_and_produces(self):
        finished, kit = self.make_kit()
        self.receive(20, "MEDLOT")
        self.receive(30, "SUPLOT", product=self.product2)
        order = self.call("POST", "/api/warehouseops/kitorders", {"kit_id": kit["id"], "warehouse_id": self.warehouse["id"], "direction": "assembly", "qty": 5, "output_lot": "KITLOT"})[1]
        done = self.call("POST", "/api/warehouseops/kitorders/%d/complete" % order["id"], {})[1]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["total_cost_cents"], 5 * (2 * 500 + 3 * 200))
        stock = {item["sku"]: item for item in self.app.stock_summary(self.ctx, {})["items"]}
        self.assertEqual(stock["MED1"]["on_hand"], 10)
        self.assertEqual(stock["SUP1"]["on_hand"], 15)
        self.assertEqual(stock["KIT1"]["on_hand"], 5)
        self.assertEqual(stock["KIT1"]["batches"][0]["lot"], "KITLOT")

    def test_kit_disassembly_produces_components(self):
        finished, kit = self.make_kit()
        self.receive(10, "MEDLOT")
        self.receive(15, "SUPLOT", product=self.product2)
        assembly = self.call("POST", "/api/warehouseops/kitorders", {"kit_id": kit["id"], "warehouse_id": self.warehouse["id"], "direction": "assembly", "qty": 5, "output_lot": "KITLOT"})[1]
        self.call("POST", "/api/warehouseops/kitorders/%d/complete" % assembly["id"], {})
        disassembly = self.call("POST", "/api/warehouseops/kitorders", {"kit_id": kit["id"], "warehouse_id": self.warehouse["id"], "direction": "disassembly", "qty": 2, "output_lot": "BACK"})[1]
        done = self.call("POST", "/api/warehouseops/kitorders/%d/complete" % disassembly["id"], {})[1]
        self.assertEqual(done["status"], "completed")
        stock = {item["sku"]: item for item in self.app.stock_summary(self.ctx, {})["items"]}
        self.assertEqual(stock["KIT1"]["on_hand"], 3)
        self.assertEqual(stock["MED1"]["on_hand"], 4)
        self.assertEqual(stock["SUP1"]["on_hand"], 6)

    def test_kit_insufficient_stock_rolls_back(self):
        finished, kit = self.make_kit()
        self.receive(3, "MEDLOT")
        self.receive(30, "SUPLOT", product=self.product2)
        order = self.call("POST", "/api/warehouseops/kitorders", {"kit_id": kit["id"], "warehouse_id": self.warehouse["id"], "direction": "assembly", "qty": 2})[1]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/kitorders/%d/complete" % order["id"], {})
        stock = {item["sku"]: item for item in self.app.stock_summary(self.ctx, {})["items"]}
        self.assertEqual(stock["MED1"]["on_hand"], 3)
        self.assertEqual(stock["KIT1"]["on_hand"], 0)

    def test_quality_hold_blocks_wave_and_partial_release(self):
        batch_id = self.receive(20)
        hold = self.call("POST", "/api/warehouseops/quality/holds", {"batch_id": batch_id, "qty": 15, "reason": "Temperature excursion", "category": "quality"})[1]
        self.assertEqual(hold["qty_remaining"], 15)
        order = self.sales_order(10, reserve=False)
        wave = self.wave_for(order, release=False)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/waves/%d/release" % wave["id"], {})
        hold = self.call("POST", "/api/warehouseops/quality/holds/%d/release" % hold["id"], {"qty": 10})[1]
        self.assertEqual((hold["status"], hold["qty_remaining"]), ("partly_released", 5))
        wave = self.call("POST", "/api/warehouseops/waves/%d/release" % wave["id"], {})[1]
        self.assertEqual(wave["status"], "released")

    def test_quality_scrap_writes_movement(self):
        batch_id = self.receive(12)
        hold = self.call("POST", "/api/warehouseops/quality/holds", {"batch_id": batch_id, "qty": 4, "reason": "Broken seals", "category": "damage"})[1]
        done = self.call("POST", "/api/warehouseops/quality/holds/%d/scrap" % hold["id"], {"qty": 4, "reason": "Destroyed"})[1]
        self.assertEqual(done["status"], "scrapped")
        stock = self.app.stock_summary(self.ctx, {})["items"][0]
        self.assertEqual(stock["on_hand"], 8)
        reasons = [row["reason"] for row in self.app.db.query("SELECT reason FROM movements")]
        self.assertIn("quality_scrap", reasons)

    def test_recall_shipped_customer_impact(self):
        batch_id = self.receive(30, "BADLOT")
        order = self.sales_order(8)
        shipment = self.call("POST", "/api/warehouseops/shipments", {"sales_order_id": order["id"]})[1]
        self.call("POST", "/api/warehouseops/shipments/%d/dispatch" % shipment["id"], {})
        recall = self.call("POST", "/api/warehouseops/recalls", {"product_id": self.product["id"], "lot": "BADLOT", "reason": "Label error", "severity": "critical"})[1]
        self.assertEqual((recall["qty_on_hand"], recall["qty_shipped"]), (22, 8))
        self.assertEqual(recall["customers_affected"], 1)
        self.assertEqual(recall["holds"][0]["qty_held"], 22)
        impact = recall["impacts"][0]
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/recalls/%d/close" % recall["id"], {})
        recall = self.call("POST", "/api/warehouseops/recalls/%d/impacts/%d/ack" % (recall["id"], impact["id"]), {})[1]
        recall = self.call("POST", "/api/warehouseops/recalls/%d/impacts/%d/recover" % (recall["id"], impact["id"]), {"qty_recovered": 8})[1]
        self.assertEqual(recall["qty_recovered"], 8)
        recall = self.call("POST", "/api/warehouseops/recalls/%d/close" % recall["id"], {})[1]
        self.assertEqual(recall["status"], "closed")

    def test_recall_warehouse_only_and_missing_lot(self):
        self.receive(9, "ONLYLOT")
        recall = self.call("POST", "/api/warehouseops/recalls", {"lot": "ONLYLOT", "reason": "Supplier notice"})[1]
        self.assertEqual(recall["qty_shipped"], 0)
        self.assertEqual(recall["holds"][0]["qty_held"], 9)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/recalls", {"lot": "MISSING", "reason": "No stock"})

    def test_abc_classification(self):
        self.receive(100, "FAST")
        self.receive(100, "SLOW", product=self.product2)
        order = self.sales_order(80)
        shipment = self.call("POST", "/api/warehouseops/shipments", {"sales_order_id": order["id"]})[1]
        self.call("POST", "/api/warehouseops/shipments/%d/dispatch" % shipment["id"], {})
        result = self.call("GET", "/api/warehouseops/cycle/classify")[1]
        classes = {item["sku"]: item["abc_class"] for item in result["items"]}
        self.assertEqual(classes["MED1"], "A")
        self.assertEqual(sum(result["summary"].values()), 2)

    def test_cycle_plan_blind_count_variance_approval(self):
        batch_id = self.receive(20)
        self.putaway(batch_id, 20, self.bin_a["id"])
        plan = self.call("POST", "/api/warehouseops/cycle/plans", {"warehouse_id": self.warehouse["id"], "name": "Weekly A count", "abc_class": "all", "blind": True})[1]
        count = self.call("POST", "/api/warehouseops/cycle/plans/%d/generate" % plan["id"], {})[1]
        self.assertTrue(count["lines"])
        staff_ctx = dict(self.ctx, role="staff")
        blind_view = self.call("GET", "/api/warehouseops/cycle/counts/%d" % count["id"], ctx=staff_ctx)[1]
        self.assertIsNone(blind_view["lines"][0]["expected_qty"])
        counts = [{"line_id": line["id"], "counted_qty": line["expected_qty"] - 2} for line in count["lines"]]
        submitted = self.call("POST", "/api/warehouseops/cycle/counts/%d/submit" % count["id"], {"counts": counts})[1]
        self.assertEqual(submitted["status"], "counted")
        self.assertEqual(submitted["variance_units"], -2 * len(count["lines"]))
        approved = self.call("POST", "/api/warehouseops/cycle/counts/%d/approve" % count["id"], {})[1]
        self.assertEqual(approved["status"], "approved")
        stock = self.app.stock_summary(self.ctx, {})["items"][0]
        self.assertEqual(stock["on_hand"], 20 - 2 * len(count["lines"]))

    def test_cycle_recount(self):
        batch_id = self.receive(10)
        count = self.call("POST", "/api/warehouseops/cycle/counts", {"warehouse_id": self.warehouse["id"], "blind": False, "lines": [{"batch_id": batch_id}]})[1]
        line = count["lines"][0]
        self.call("POST", "/api/warehouseops/cycle/counts/%d/submit" % count["id"], {"counts": [{"line_id": line["id"], "counted_qty": 3}]})
        recount = self.call("POST", "/api/warehouseops/cycle/counts/%d/recount" % count["id"], {"line_ids": [line["id"]], "reason": "Large variance"})[1]
        self.assertEqual(recount["status"], "open")
        self.assertEqual(recount["recounts"], 1)
        self.assertIsNone(recount["lines"][0]["counted_qty"])

    def test_replenishment_evaluate_and_complete(self):
        batch_id = self.receive(60)
        self.putaway(batch_id, 50, self.reserve_bin["id"])
        self.putaway(batch_id, 5, self.pick_bin["id"])
        rule = self.call("POST", "/api/warehouseops/replenishment/rules", {"warehouse_id": self.warehouse["id"], "product_id": self.product["id"],
            "pick_bin_id": self.pick_bin["id"], "reserve_zone_id": self.reserve_zone["id"], "min_qty": 10, "max_qty": 40})[1]
        result = self.call("POST", "/api/warehouseops/replenishment/evaluate", {"warehouse_id": self.warehouse["id"]})[1]
        self.assertEqual(result["created_count"], 1)
        self.assertEqual(result["created"][0]["qty"], 35)
        again = self.call("POST", "/api/warehouseops/replenishment/evaluate", {"warehouse_id": self.warehouse["id"]})[1]
        self.assertEqual(again["created_count"], 0)
        task_id = result["created"][0]["task_id"]
        done = self.call("POST", "/api/warehouseops/replenishment/tasks/%d/complete" % task_id, {"qty": 35})[1]
        self.assertEqual(done["status"], "completed")
        pick_detail = self.call("GET", "/api/warehouseops/bins/%d" % self.pick_bin["id"])[1]
        reserve_detail = self.call("GET", "/api/warehouseops/bins/%d" % self.reserve_bin["id"])[1]
        self.assertEqual(pick_detail["used_units"], 40)
        self.assertEqual(reserve_detail["used_units"], 15)

    def test_replenishment_above_minimum_skips(self):
        batch_id = self.receive(30)
        self.putaway(batch_id, 20, self.pick_bin["id"])
        self.call("POST", "/api/warehouseops/replenishment/rules", {"warehouse_id": self.warehouse["id"], "product_id": self.product["id"],
            "pick_bin_id": self.pick_bin["id"], "min_qty": 10, "max_qty": 30})
        result = self.call("POST", "/api/warehouseops/replenishment/evaluate", {})[1]
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "above minimum")

    def test_labour_assignment_completion_productivity(self):
        task = self.call("POST", "/api/warehouseops/labour/tasks", {"warehouse_id": self.warehouse["id"], "task_type": "picking",
            "title": "Pick urgent order", "units_planned": 60, "due_at": "2020-01-01 00:00:00"})[1]
        task = self.call("POST", "/api/warehouseops/labour/tasks/%d/assign" % task["id"], {"assigned_to": self.ctx["user_id"]})[1]
        task = self.call("POST", "/api/warehouseops/labour/tasks/%d/start" % task["id"], {})[1]
        self.assertEqual(task["status"], "in_progress")
        task = self.call("POST", "/api/warehouseops/labour/tasks/%d/complete" % task["id"], {"units_done": 60, "minutes_worked": 30})[1]
        self.assertEqual(task["units_per_hour"], 120)
        report = self.call("GET", "/api/warehouseops/labour/productivity")[1]
        self.assertGreaterEqual(report["totals"]["units_done"], 60)
        picking = next(row for row in report["by_type"] if row["task_type"] == "picking")
        self.assertEqual(picking["units_per_hour"], 120)

    def test_rbac_viewer_and_staff_limits(self):
        viewer = dict(self.ctx, role="viewer")
        self.assertEqual(self.call("GET", "/api/warehouseops/bins", ctx=viewer)[0], 200)
        with self.assertRaises(ApiError) as caught:
            self.call("POST", "/api/warehouseops/zones", {"warehouse_id": self.warehouse["id"], "code": "NEW", "name": "New"}, ctx=viewer)
        self.assertEqual(caught.exception.status, 403)
        staff = dict(self.ctx, role="staff")
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/zones", {"warehouse_id": self.warehouse["id"], "code": "NEW", "name": "New"}, ctx=staff)
        read_token_ctx = dict(self.ctx, scopes=["read"])
        with self.assertRaises(ApiError):
            self.call("POST", "/api/warehouseops/labour/tasks", {"title": "No write scope"}, ctx=read_token_ctx)

    def test_dashboard_and_reports(self):
        batch_id = self.receive(25)
        self.putaway(batch_id, 10, self.bin_a["id"])
        self.call("POST", "/api/warehouseops/quality/holds", {"batch_id": batch_id, "qty": 3, "reason": "Check labels"})
        dashboard = self.call("GET", "/api/warehouseops/dashboard")[1]
        self.assertEqual(dashboard["located_units"], 10)
        self.assertEqual(dashboard["unlocated_units"], 15)
        self.assertEqual(dashboard["held_units"], 3)
        for kind in ("capacity", "locations", "labour", "abc", "holds", "recalls", "shipments", "exceptions", "serials", "variance"):
            status, report = self.call("GET", "/api/warehouseops/reports/" + kind)
            self.assertEqual(status, 200, kind)
            self.assertIsInstance(report, dict)

    def test_handle_contract_and_unknown_routes(self):
        self.assertIsNone(self.service.handle("GET", "/api/products", {}, {}, self.ctx))
        status, data = self.service.handle(self.ctx, "GET", "/api/warehouseops/dashboard", {}, {})
        self.assertEqual(status, 200)
        self.assertIn("located_units", data)
        with self.assertRaises(ApiError) as caught:
            self.call("GET", "/api/warehouseops/unknown")
        self.assertEqual(caught.exception.status, 404)

    def test_wave_cancel_releases_created_reservations(self):
        self.receive(10)
        order = self.sales_order(4, reserve=False)
        wave = self.wave_for(order)
        cancelled = self.call("POST", "/api/warehouseops/waves/%d/cancel" % wave["id"], {"reason": "Customer changed order"})[1]
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.app.sales_order_detail(self.ctx, order["id"])["status"], "draft")
        stock = self.app.stock_summary(self.ctx, {})["items"][0]
        self.assertEqual(stock["available"], 10)

    def test_audit_trail_records_warehouse_actions(self):
        batch_id = self.receive(5)
        self.putaway(batch_id, 5, self.bin_a["id"])
        actions = [row["action"] for row in self.app.db.query("SELECT action FROM audit_log ORDER BY id")]
        self.assertIn("warehouseops.zone_created", actions)
        self.assertIn("warehouseops.putaway_completed", actions)
        self.assertTrue(self.app.verify_audit(self.ctx)["valid"])


if __name__ == "__main__":
    unittest.main()
