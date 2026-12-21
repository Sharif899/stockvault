"""Python client for the StockVault HTTP API.

The client uses only the standard library. It supports bearer API tokens,
cookie sessions returned by sign in, idempotency keys for safe retries,
bounded retry on transient network failures, and typed convenience methods
for the core resources plus generic access to every extension namespace.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


class StockVaultError(Exception):
    """Raised when the API returns an error or cannot be reached."""

    def __init__(self, message, status=None, code=None, request_id=None, payload=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.request_id = request_id
        self.payload = payload or {}

    def __repr__(self):
        return "StockVaultError(status=%r, code=%r, message=%r)" % (
            self.status,
            self.code,
            self.message,
        )


class TransportResponse:
    """Small response container used by injectable transports in tests."""

    def __init__(self, status, payload, headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}


class UrllibTransport:
    """Default HTTP transport with redirects disabled for credential safety."""

    def __init__(self, timeout=30):
        self.timeout = timeout

    def __call__(self, method, url, headers, body):
        request = urllib.request.Request(
            url,
            data=body,
            headers=headers,
            method=method,
        )

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, response_headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect())
        try:
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                return TransportResponse(
                    response.status,
                    raw,
                    dict(response.headers.items()),
                )
        except urllib.error.HTTPError as error:
            return TransportResponse(
                error.code,
                error.read(),
                dict(error.headers.items()) if error.headers else {},
            )


class Resource:
    """Generic resource helper bound to one API collection path."""

    def __init__(self, client, path):
        self.client = client
        self.path = path.strip("/")

    def list(self, **params):
        return self.client.get("/api/" + self.path, params=params or None)

    def get(self, record_id):
        return self.client.get("/api/%s/%s" % (self.path, record_id))

    def create(self, payload, idempotency_key=None):
        return self.client.post(
            "/api/" + self.path,
            payload,
            idempotency_key=idempotency_key,
        )

    def update(self, record_id, payload):
        return self.client.patch("/api/%s/%s" % (self.path, record_id), payload)

    def action(self, record_id, action, payload=None, idempotency_key=None):
        return self.client.post(
            "/api/%s/%s/%s" % (self.path, record_id, action),
            payload or {},
            idempotency_key=idempotency_key,
        )


class Namespace:
    """Generic access to an extension namespace such as finance."""

    def __init__(self, client, name):
        self.client = client
        self.name = name.strip("/")

    def get(self, path, **params):
        return self.client.get(
            "/api/%s/%s" % (self.name, path.strip("/")),
            params=params or None,
        )

    def post(self, path, payload=None, idempotency_key=None):
        return self.client.post(
            "/api/%s/%s" % (self.name, path.strip("/")),
            payload or {},
            idempotency_key=idempotency_key,
        )

    def patch(self, path, payload):
        return self.client.patch(
            "/api/%s/%s" % (self.name, path.strip("/")),
            payload,
        )

    def resource(self, path):
        return Resource(self.client, self.name + "/" + path.strip("/"))


class StockVaultClient:
    """Client for one StockVault deployment.

    Pass an API token for server to server work. For interactive use, call
    login or register and the session cookie is retained in memory only.
    """

    def __init__(
        self,
        base_url="http://localhost:8000",
        token=None,
        timeout=30,
        retries=2,
        retry_delay=0.25,
        transport=None,
        user_agent="stockvault python client",
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.cookie = ""
        self.retries = max(0, int(retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.transport = transport or UrllibTransport(timeout=timeout)
        self.user_agent = user_agent

        self.warehouses = Resource(self, "warehouses")
        self.products = Resource(self, "products")
        self.suppliers = Resource(self, "suppliers")
        self.customers = Resource(self, "customers")
        self.purchase_orders = Resource(self, "purchase_orders")
        self.sales_orders = Resource(self, "sales_orders")
        self.stocktakes = Resource(self, "stocktakes")
        self.tokens = Resource(self, "tokens")
        self.webhooks = Resource(self, "webhooks")
        self.invites = Resource(self, "invites")

        self.finance = Namespace(self, "finance")
        self.procurement = Namespace(self, "procurement")
        self.salesops = Namespace(self, "salesops")
        self.warehouseops = Namespace(self, "warehouseops")
        self.analytics = Namespace(self, "analytics")
        self.platformops = Namespace(self, "platformops")

    def _headers(self, idempotency_key=None):
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
        }
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        elif self.cookie:
            headers["Cookie"] = self.cookie
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _capture_cookie(self, headers):
        value = headers.get("Set-Cookie") or headers.get("set-cookie")
        if value:
            first = value.split(";")[0].strip()
            if first.endswith("="):
                self.cookie = ""
            elif first:
                self.cookie = first

    def request(self, method, path, payload=None, params=None, idempotency_key=None):
        if not path.startswith("/"):
            path = "/" + path
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean, doseq=True)
        body = None
        if method in ("POST", "PATCH", "PUT"):
            body = json.dumps(payload or {}).encode()
        attempts = self.retries + 1
        last_error = None
        for attempt in range(attempts):
            try:
                response = self.transport(
                    method,
                    url,
                    self._headers(idempotency_key),
                    body,
                )
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
                last_error = error
                if attempt + 1 < attempts:
                    time.sleep(self.retry_delay * (2 ** attempt))
                    continue
                raise StockVaultError("could not reach StockVault: %s" % error) from error
            self._capture_cookie(response.headers)
            raw = response.payload
            if isinstance(raw, bytes):
                text = raw.decode(errors="replace")
            else:
                text = str(raw or "")
            data = {}
            if text:
                try:
                    data = json.loads(text)
                except ValueError:
                    data = {"raw": text}
            if 200 <= response.status < 300:
                return data
            if response.status in (502, 503, 504) and attempt + 1 < attempts:
                time.sleep(self.retry_delay * (2 ** attempt))
                continue
            raise StockVaultError(
                data.get("error") or "request failed",
                status=response.status,
                code=data.get("code"),
                request_id=data.get("request_id"),
                payload=data,
            )
        raise StockVaultError("could not reach StockVault: %s" % last_error)

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, payload=None, idempotency_key=None):
        return self.request(
            "POST",
            path,
            payload=payload or {},
            idempotency_key=idempotency_key,
        )

    def patch(self, path, payload):
        return self.request("PATCH", path, payload=payload)

    @staticmethod
    def new_idempotency_key(prefix="sv"):
        return prefix + "_" + uuid.uuid4().hex

    def health(self):
        return self.get("/api/health")

    def ready(self):
        return self.get("/api/ready")

    def metrics(self):
        return self.get("/api/metrics")

    def register(self, org_name, name, email, password, currency="NGN", tax_bps=0):
        return self.post(
            "/api/register",
            {
                "org_name": org_name,
                "name": name,
                "email": email,
                "password": password,
                "currency": currency,
                "tax_bps": tax_bps,
            },
        )

    def login(self, email, password, org_id=None):
        payload = {"email": email, "password": password}
        if org_id is not None:
            payload["org_id"] = org_id
        return self.post("/api/login", payload)

    def demo(self):
        return self.post("/api/demo", {})

    def me(self):
        return self.get("/api/me")

    def logout(self):
        result = self.post("/api/logout", {})
        self.cookie = ""
        return result

    def change_password(self, current_password, new_password):
        result = self.post(
            "/api/password",
            {
                "current_password": current_password,
                "new_password": new_password,
            },
        )
        self.cookie = ""
        return result

    def accept_invite(self, token, name, password):
        return self.post(
            "/api/invites/accept",
            {"token": token, "name": name, "password": password},
        )

    def dashboard(self):
        return self.get("/api/dashboard")

    def stock(self, warehouse_id=None):
        return self.get("/api/stock", params={"warehouse_id": warehouse_id})

    def receive_stock(self, product_id, warehouse_id, qty, lot=None, expiry_date=None,
                      cost_cents=None, note=None, idempotency_key=None):
        payload = {
            "product_id": product_id,
            "warehouse_id": warehouse_id,
            "qty": qty,
        }
        if lot is not None:
            payload["lot"] = lot
        if expiry_date is not None:
            payload["expiry_date"] = expiry_date
        if cost_cents is not None:
            payload["cost_cents"] = cost_cents
        if note is not None:
            payload["note"] = note
        return self.post(
            "/api/stock/receive",
            payload,
            idempotency_key=idempotency_key,
        )

    def adjust_stock(self, batch_id, delta, reason, idempotency_key=None):
        return self.post(
            "/api/stock/adjust",
            {"batch_id": batch_id, "delta": delta, "reason": reason},
            idempotency_key=idempotency_key,
        )

    def transfer_stock(self, from_warehouse_id, to_warehouse_id, lines,
                       idempotency_key=None):
        return self.post(
            "/api/stock/transfer",
            {
                "from_warehouse_id": from_warehouse_id,
                "to_warehouse_id": to_warehouse_id,
                "lines": lines,
            },
            idempotency_key=idempotency_key,
        )

    def receive_purchase_order(self, order_id, lines, idempotency_key=None):
        return self.purchase_orders.action(
            order_id,
            "receive",
            {"lines": lines},
            idempotency_key=idempotency_key,
        )

    def cancel_purchase_order(self, order_id):
        return self.purchase_orders.action(order_id, "cancel", {})

    def ship_sales_order(self, order_id, idempotency_key=None):
        return self.sales_orders.action(
            order_id,
            "ship",
            {},
            idempotency_key=idempotency_key,
        )

    def cancel_sales_order(self, order_id):
        return self.sales_orders.action(order_id, "cancel", {})

    def record_payment(self, order_id, amount_cents, method, reference,
                       idempotency_key=None):
        return self.sales_orders.action(
            order_id,
            "payments",
            {
                "amount_cents": amount_cents,
                "method": method,
                "reference": reference,
            },
            idempotency_key=idempotency_key,
        )

    def approve_stocktake(self, stocktake_id, idempotency_key=None):
        return self.stocktakes.action(
            stocktake_id,
            "approve",
            {},
            idempotency_key=idempotency_key,
        )

    def report(self, kind):
        return self.get("/api/reports/" + kind)

    def import_products_csv(self, csv_text, idempotency_key=None):
        return self.post(
            "/api/import/products",
            {"csv": csv_text},
            idempotency_key=idempotency_key,
        )

    def export_stock_csv(self):
        result = self.get("/api/export/stock.csv")
        if isinstance(result, dict):
            return result.get("raw") or result.get("csv") or ""
        return str(result)

    def audit(self, limit=50, offset=0):
        return self.get("/api/audit", params={"limit": limit, "offset": offset})

    def verify_audit(self):
        return self.get("/api/audit/verify")

    def members(self):
        return self.get("/api/members")

    def invite_member(self, email, role="staff"):
        return self.invites.create({"email": email, "role": role})

    def create_token(self, name, scopes=None):
        return self.tokens.create({"name": name, "scopes": scopes or ["read"]})

    def revoke_token(self, token_id):
        return self.tokens.action(token_id, "revoke", {})

    def create_webhook(self, url, events="*"):
        return self.webhooks.create({"url": url, "events": events})

    def process_outbox(self):
        return self.post("/api/outbox/process", {})

    def paginate(self, path, page_size=50, **params):
        """Yield every item from a list endpoint that returns items and total."""
        offset = 0
        while True:
            page = self.get(
                path,
                params=dict(params, limit=page_size, offset=offset),
            )
            items = page.get("items", []) if isinstance(page, dict) else []
            for item in items:
                yield item
            offset += len(items)
            total = page.get("total") if isinstance(page, dict) else None
            if not items or (total is not None and offset >= total):
                return
            if total is None and len(items) < page_size:
                return
