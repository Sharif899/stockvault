# Python SDK and command line

StockVault ships a standard library Python client and an operator command
line. Both work against a local server or a hosted deployment.

## Client setup

Use a scoped API token for server work. Create tokens inside StockVault with
the smallest scope the job needs. A read token can inspect stock and reports.
A write token can receive stock, ship orders and record payments. An admin
token can manage members, tokens and webhooks.

```python
from stockvault.client import StockVaultClient

client = StockVaultClient(
    "https://stockvault.example.com",
    token="copy token from StockVault",
)
print(client.dashboard())
print(client.stock())
```

Interactive scripts can sign in with email and password. The session cookie
is kept in memory only and is cleared on sign out or password change.

```python
client = StockVaultClient("http://localhost:8000")
client.login("owner@example.com", "your password")
print(client.me())
client.logout()
```

## Safe retries

Stock and money writes accept an idempotency key. Reuse the same key when a
network failure makes the result unknown. StockVault returns the first result
instead of posting the movement or payment twice. A reused key with a changed
payload is rejected.

```python
key = client.new_idempotency_key("receive")
result = client.receive_stock(
    product_id=12,
    warehouse_id=3,
    qty=40,
    lot="LOT202612",
    expiry_date="2027-12-31",
    idempotency_key=key,
)
```

The client retries transient network failures and gateway errors a bounded
number of times. It does not retry validation or conflict errors because
those need a changed request or a business decision.

## Resources

Core collections are available as resource helpers.

```python
products = client.products.list(q="paracetamol", limit=50)
product = client.products.get(12)
order = client.sales_orders.create({
    "warehouse_id": 3,
    "customer_id": 8,
    "lines": [{"product_id": 12, "qty": 4}],
})
client.ship_sales_order(order["id"])
client.record_payment(order["id"], 280000, "transfer", "BANKREF123")
```

Extension namespaces use the same authenticated transport.

```python
trial_balance = client.finance.get("reports/trial_balance")
forecast = client.analytics.get("forecast", product_id=12, horizon_days=30)
tasks = client.platformops.get("tasks", status="open")
```

## Pagination

List endpoints that return items and total can be walked without manual
offset handling.

```python
for product in client.paginate("/api/products", page_size=100):
    print(product["sku"], product["name"])
```

## Errors

API failures raise StockVaultError. The exception carries the HTTP status,
the stable error code when supplied, the request id for support logs, and the
full payload. Passwords and tokens are never included in error messages by
the client.

## Command line

Set the deployment and token in the environment, then run commands.

```bash
export STOCKVAULT_URL=http://localhost:8000
export STOCKVAULT_TOKEN=copy_token_here
python3 -m stockvault.cli health
python3 -m stockvault.cli dashboard
python3 -m stockvault.cli stock
python3 -m stockvault.cli products --query paracetamol
python3 -m stockvault.cli report receivables
python3 -m stockvault.cli audit-verify
```

Write commands are explicit and auditable.

```bash
python3 -m stockvault.cli receive \
  --product-id 12 --warehouse-id 3 --qty 40 --lot LOT202612 \
  --expiry-date 2027-12-31 --idempotency-key receive_lot202612
python3 -m stockvault.cli ship 44 --idempotency-key ship_order44
python3 -m stockvault.cli pay 44 --amount-cents 280000 \
  --method transfer --reference BANKREF123
```

Generic get, post and patch commands cover extension routes before a typed
helper exists. JSON arguments must be objects. The command returns a nonzero
exit code and a JSON error body when the API rejects a request, which makes it
safe to use in scripts and scheduled jobs.

## Operational notes

Keep tokens in a secret store, never in source control. Use HTTPS outside a
trusted local network. Give each integration its own token so it can be
revoked without breaking other jobs. Review token last use and audit entries
when a person or vendor leaves.
