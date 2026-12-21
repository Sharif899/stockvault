import io
import json
import os
import sys
import unittest
import urllib.error
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stockvault.cli import main, parse_json_argument
from stockvault.client import (
    Namespace,
    Resource,
    StockVaultClient,
    StockVaultError,
    TransportResponse,
)


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), body))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def ok(payload, headers=None, status=200):
    return TransportResponse(status, json.dumps(payload).encode(), headers or {})


class ClientTests(unittest.TestCase):
    def client(self, responses, **kwargs):
        transport = FakeTransport(responses)
        client = StockVaultClient(
            "https://example.test/",
            transport=transport,
            retry_delay=0,
            **kwargs,
        )
        return client, transport

    def test_health_url_and_headers(self):
        client, transport = self.client([ok({"status": "ok"})], token="svk_test")
        self.assertEqual(client.health(), {"status": "ok"})
        method, url, headers, body = transport.calls[0]
        self.assertEqual((method, url), ("GET", "https://example.test/api/health"))
        self.assertEqual(headers["Authorization"], "Bearer svk_test")
        self.assertIsNone(body)

    def test_login_cookie_retained(self):
        client, transport = self.client([
            ok({"user": {"id": 1}}, {"Set-Cookie": "sv_session=abc; Path=/; HttpOnly"}),
            ok({"user": {"id": 1}}),
        ])
        client.login("owner@example.com", "StrongPass123")
        client.me()
        self.assertEqual(transport.calls[1][2]["Cookie"], "sv_session=abc")

    def test_logout_clears_cookie(self):
        client, _ = self.client([ok({"signed_out": True})])
        client.cookie = "sv_session=abc"
        client.logout()
        self.assertEqual(client.cookie, "")

    def test_error_details_preserved(self):
        client, _ = self.client([
            ok({"error": "not enough stock", "code": "conflict", "request_id": "r1"}, status=409),
        ])
        with self.assertRaises(StockVaultError) as caught:
            client.dashboard()
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(caught.exception.request_id, "r1")

    def test_network_retry_then_success(self):
        client, transport = self.client([
            urllib.error.URLError("down"),
            ok({"status": "ok"}),
        ], retries=1)
        self.assertEqual(client.health()["status"], "ok")
        self.assertEqual(len(transport.calls), 2)

    def test_server_error_retry(self):
        client, _ = self.client([
            ok({"error": "busy"}, status=503),
            ok({"status": "ok"}),
        ], retries=1)
        self.assertEqual(client.health()["status"], "ok")

    def test_client_error_not_retried(self):
        client, transport = self.client([
            ok({"error": "bad"}, status=422),
            ok({"status": "ok"}),
        ], retries=2)
        with self.assertRaises(StockVaultError):
            client.health()
        self.assertEqual(len(transport.calls), 1)

    def test_idempotency_header(self):
        client, transport = self.client([ok({"id": 4}, status=201)])
        client.receive_stock(1, 2, 3, lot="L1", idempotency_key="key123")
        self.assertEqual(transport.calls[0][2]["Idempotency-Key"], "key123")
        self.assertEqual(json.loads(transport.calls[0][3])["lot"], "L1")

    def test_resource_crud_paths(self):
        client, transport = self.client([
            ok({"items": []}),
            ok({"id": 7}),
            ok({"id": 8}, status=201),
            ok({"id": 7, "name": "New"}),
        ])
        resource = Resource(client, "products")
        resource.list(q="med")
        resource.get(7)
        resource.create({"sku": "M1", "name": "Medicine"})
        resource.update(7, {"name": "New"})
        urls = [call[1] for call in transport.calls]
        self.assertIn("q=med", urls[0])
        self.assertTrue(urls[1].endswith("/api/products/7"))
        self.assertTrue(urls[2].endswith("/api/products"))
        self.assertEqual(transport.calls[3][0], "PATCH")

    def test_namespace_paths(self):
        client, transport = self.client([
            ok({"items": []}),
            ok({"id": 1}, status=201),
        ])
        namespace = Namespace(client, "finance")
        namespace.get("accounts", limit=10)
        namespace.post("journals/1/post", {})
        self.assertIn("/api/finance/accounts?limit=10", transport.calls[0][1])
        self.assertTrue(transport.calls[1][1].endswith("/api/finance/journals/1/post"))

    def test_paginate_all_pages(self):
        client, _ = self.client([
            ok({"items": [{"id": 1}, {"id": 2}], "total": 3}),
            ok({"items": [{"id": 3}], "total": 3}),
        ])
        rows = list(client.paginate("/api/products", page_size=2))
        self.assertEqual([row["id"] for row in rows], [1, 2, 3])

    def test_payment_payload(self):
        client, transport = self.client([ok({"balance_cents": 0})])
        client.record_payment(9, 500, "card", "REF1")
        payload = json.loads(transport.calls[0][3])
        self.assertEqual(payload["amount_cents"], 500)
        self.assertTrue(transport.calls[0][1].endswith("/api/sales_orders/9/payments"))

    def test_export_stock_raw_csv(self):
        client, _ = self.client([
            TransportResponse(200, b"sku,name\nM1,Medicine\n", {}),
        ])
        self.assertIn("M1,Medicine", client.export_stock_csv())

    def test_new_idempotency_keys_differ(self):
        self.assertNotEqual(
            StockVaultClient.new_idempotency_key(),
            StockVaultClient.new_idempotency_key(),
        )


class FakeCliClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = []

    def health(self):
        self.calls.append("health")
        return {"status": "ok"}

    def dashboard(self):
        return {"stock_value_cents": 123}

    def get(self, path, params=None):
        return {"path": path, "params": params}

    def post(self, path, payload, idempotency_key=None):
        return {"path": path, "payload": payload, "key": idempotency_key}

    def receive_stock(self, *args, **kwargs):
        return {"args": args, "kwargs": kwargs}

    def export_stock_csv(self):
        return "sku,name\nM1,Medicine\n"


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(argv, client_factory=FakeCliClient)
        return code, output.getvalue()

    def test_health_command(self):
        code, output = self.run_cli(["health"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["status"], "ok")

    def test_generic_post_command(self):
        code, output = self.run_cli([
            "post", "/api/finance/journals", "--json", '{"memo":"rent"}',
            "--idempotency-key", "abc",
        ])
        data = json.loads(output)
        self.assertEqual(code, 0)
        self.assertEqual(data["payload"], {"memo": "rent"})
        self.assertEqual(data["key"], "abc")

    def test_receive_command(self):
        code, output = self.run_cli([
            "receive", "--product-id", "1", "--warehouse-id", "2",
            "--qty", "5", "--lot", "L9",
        ])
        data = json.loads(output)
        self.assertEqual(code, 0)
        self.assertEqual(data["args"], [1, 2, 5])
        self.assertEqual(data["kwargs"]["lot"], "L9")

    def test_export_command_prints_csv(self):
        code, output = self.run_cli(["export-stock"])
        self.assertEqual(code, 0)
        self.assertIn("M1,Medicine", output)

    def test_parse_json_argument_rejects_list(self):
        with self.assertRaises(SystemExit):
            parse_json_argument("[1,2]", "json")

    def test_api_error_returns_one(self):
        class BrokenClient(FakeCliClient):
            def health(self):
                raise StockVaultError("down", status=503, code="busy")

        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["health"], client_factory=BrokenClient)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["status"], 503)


if __name__ == "__main__":
    unittest.main()
