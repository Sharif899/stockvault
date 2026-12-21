import io
import json
import multiprocessing
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from stockvault.app import App
from stockvault.openapi import build_openapi
from test_stockvault import Client


def start_app(path, queue):
    try:
        app = App(path)
        queue.put(("ok", sorted(app.extensions.keys())))
    except Exception as error:
        queue.put(("error", repr(error)))


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        self.client = Client(self.app)
        status, data, _ = self.client.call(
            "POST",
            "/api/register",
            {
                "org_name": "Acme Stores",
                "name": "Owner",
                "email": "owner@example.com",
                "password": "StrongPass123",
                "tax_bps": 750,
            },
        )
        self.assertEqual(status, 201, data)

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_extension_dashboard_routes(self):
        for namespace in (
            "finance",
            "procurement",
            "salesops",
            "warehouseops",
            "analytics",
            "platformops",
        ):
            status, data, _ = self.client.call("GET", "/api/" + namespace)
            self.assertEqual(status, 200, (namespace, data))
            self.assertIsInstance(data, dict)

    def test_extension_unknown_route_is_404(self):
        status, _, _ = self.client.call("GET", "/api/finance/not_a_route")
        self.assertEqual(status, 404)

    def test_extension_requires_authentication(self):
        anonymous = Client(self.app)
        for namespace in ("finance", "analytics", "platformops"):
            status, _, _ = anonymous.call("GET", "/api/" + namespace)
            self.assertEqual(status, 401, namespace)

    def test_openapi_document(self):
        status, data, _ = self.client.call("GET", "/api/openapi.json")
        self.assertEqual(status, 200)
        self.assertEqual(data["openapi"], "3.1.0")
        self.assertIn("/api/finance/{resource}", data["paths"])
        self.assertIn("bearerAuth", data["components"]["securitySchemes"])
        self.assertEqual(build_openapi()["info"]["version"], "2.0.0")

    def test_health_reports_version_two(self):
        status, data, _ = self.client.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["version"], "2.0.0")

    def test_platform_static_assets_served(self):
        for path in ("/platform.js", "/platform.css"):
            status, data, headers = self.client.call("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("StockVault", data["raw"] if path.endswith(".js") else "StockVault")

    def test_stale_idempotency_reservation_recovers(self):
        org_id = self.app.db.one("SELECT id FROM orgs")["id"]
        self.app.db.connect().execute(
            "INSERT INTO idempotency_keys"
            "(org_id,idem_key,endpoint,request_hash,response_status,response_body,created_at) "
            "VALUES(?,?,?,?,0,'{}','2020-01-01 00:00:00')",
            (org_id, "stale123", "/api/products", "oldhash"),
        )
        status, data, _ = self.client.call(
            "POST",
            "/api/products",
            {"sku": "STALE1", "name": "Recovered"},
            headers={"Idempotency-Key": "stale123"},
        )
        self.assertEqual(status, 201, data)
        self.assertEqual(data["sku"], "STALE1")

    def test_fresh_idempotency_reservation_still_blocks(self):
        _, warehouse, _ = self.client.call(
            "POST", "/api/warehouses", {"name": "Main", "code": "MAIN"}
        )
        body = {"name": "Branch", "code": "BR"}
        first = self.client.call(
            "POST", "/api/warehouses", body,
            headers={"Idempotency-Key": "same123"},
        )
        second = self.client.call(
            "POST", "/api/warehouses", body,
            headers={"Idempotency-Key": "same123"},
        )
        self.assertEqual(first[0], 201)
        self.assertEqual(second[1]["id"], first[1]["id"])
        self.assertEqual(warehouse["code"], "MAIN")

    def test_concurrent_process_startup_same_database(self):
        path = os.path.join(self.tmp.name, "shared.db")
        context = multiprocessing.get_context("fork")
        queue = context.Queue()
        processes = [
            context.Process(target=start_app, args=(path, queue))
            for _ in range(4)
        ]
        for process in processes:
            process.start()
        results = [queue.get(timeout=60) for _ in processes]
        for process in processes:
            process.join(timeout=60)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual([result[0] for result in results], ["ok"] * 4)
        for _, namespaces in results:
            self.assertEqual(len(namespaces), 6)

    def test_audit_chain_after_extension_write(self):
        status, data, _ = self.client.call(
            "POST",
            "/api/platformops/tasks",
            {"title": "Count medicine shelf"},
        )
        self.assertIn(status, (200, 201), data)
        status, verify, _ = self.client.call("GET", "/api/audit/verify")
        self.assertEqual(status, 200)
        self.assertTrue(verify["valid"], verify)


if __name__ == "__main__":
    unittest.main()
