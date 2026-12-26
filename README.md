# StockVault

[![CI](https://github.com/Sharif899/stockvault/actions/workflows/ci.yml/badge.svg)](https://github.com/Sharif899/stockvault/actions/workflows/ci.yml)

![StockVault cover](media/cover.webp)

Every unit accounted for.

**Proof:** 22,438 production lines. 307 tests passing. Release v2.0.0. Run it locally to open the light dashboard and the invented live demo.

StockVault is a heavy open source inventory and money operations platform for shops, pharmacies, clinics, food stores, warehouses and distributors. It tracks what arrived, where it sits, which batch expires first, what was reserved, what shipped, what was paid and who changed anything.

## Why it exists

Small businesses lose money quietly. Stock walks away. Medicine expires. A customer order promises the last unit twice. Cash collected does not match invoices. Spreadsheets get edited and nobody can prove what changed.

StockVault attacks that loss with one rule. Stock truth comes from an immutable movement ledger. Balances are derived from recorded receipts, shipments, transfers, adjustments and stocktakes. The ledger cannot be updated or deleted through the database triggers shipped in the schema.

## What is built

- Multi organisation tenancy with strict organisation isolation on every record.
- Owner, admin, manager, staff and viewer roles.
- Secure sign in with salted password hashing, hashed sessions, login throttling and session revocation on password change.
- Team invites with expiring hashed tokens.
- Scoped API tokens shown once and stored only as hashes.
- Warehouses, products, barcodes, categories, reorder levels, suppliers and customers.
- Batches with lot, expiry date and unit cost.
- Purchase orders with tax, partial receiving and over receiving protection.
- Sales orders with discounts, tax, exact cent totals and customer balances.
- Expiry first reservations that skip expired batches.
- Atomic shipping with cost of goods sold from the actual batches picked.
- Payments with duplicate reference protection and overpayment protection.
- Warehouse transfers that move stock atomically.
- Manager approved adjustments and stocktakes with variance lines.
- Low stock and expiry alerts.
- Dashboard valuation, revenue, collected cash, outstanding balance and gross margin.
- Reports for valuation, movements, sales by day and receivables.
- Product CSV import with created, updated and error counts.
- Stock CSV export.
- Idempotency keys for safe retries on stock and money writes.
- Optimistic concurrency on catalogue records.
- Tamper evident audit chain with a verification endpoint.
- Signed webhooks with an outbox, retry backoff and private host blocking.
- Security headers, body size limits, request ids, health and metrics endpoints.
- Light responsive dashboard with a live invented demo.
- Finance with double entry journals, period locks, expenses, supplier bills, bank reconciliation, tax, budgets and statements.
- Procurement with requisitions, approval segregation, supplier quotes, contracts, inspection quarantine, landed cost, three way match and scorecards.
- Sales operations with quotes, price lists, promotions, credit holds, returns, recurring orders, delivery proof and commissions.
- Warehouse execution with bins, putaway, picking waves, packing, shipments, serial numbers, kits, quality holds, recalls and cycle counts.
- Analytics with forecasting, safety stock, reorder planning, classification, margin scenarios, alert rules and saved reports.
- Platform operations with approvals, tasks, notifications, document templates, import staging, backup verification, data quality and global search.
- Python SDK, operator command line and OpenAPI description at /api/openapi.json.

## Run locally

```bash
python3 -m stockvault.app
```

Open http://localhost:8000 and choose Open live demo. The demo organisation, products, orders and payments are invented.

Run tests:

```bash
python3 -m unittest discover -s tests -v
```

Module guides live in docs/FINANCE.md, docs/PROCUREMENT.md,
docs/SALESOPS.md, docs/WAREHOUSEOPS.md, docs/ANALYTICS.md,
docs/PLATFORMOPS.md and docs/SDK.md. The quality gate reports honest line
counts and checks syntax and visible copy:

```bash
python3 scripts/quality.py
```

No third party Python packages are required. The backend uses the Python standard library and SQLite in WAL mode, which keeps free hosting simple and the audit surface small.

## Production shape

Set a strong secret and a durable database path:

```bash
STOCKVAULT_SECRET=replace_with_a_long_random_value
STOCKVAULT_DB=/data/stockvault.db
PORT=8000
python3 -m stockvault.app
```

Docker and Render files are included. For a larger deployment, put the app behind HTTPS, back up the database file on a schedule, keep the secret in the host secret store, and run one writer instance per database file. SQLite is excellent for a single business or a focused hosted tier. A future Postgres adapter is the natural scale step for many concurrent tenants.

## Honest limits

StockVault proves what was recorded. It cannot prove that a physical count was honest, that a batch was stored correctly, or that medicine remained potent. Always verify physical stock, storage conditions and expiry before dispensing or selling. Payment recording is reconciliation, not a payment gateway. Card and transfer collection still happens through your chosen provider.

## Contributing

Good first issues are welcome. Read CONTRIBUTING.md, keep money in integer cents, keep every query organisation scoped, and add a test for every stock or money rule you touch.

## Licence

MIT. See LICENSE.

## Star And Contribute

StockVault is open source inventory, orders, payments and audit proof for shops, pharmacies, clinics and warehouses. It carries 22,438 production lines and 307 tests. If it helps your business or your learning, star the repo so other builders and operators can find it.

New contributors can start with a scoped issue labelled `good first issue`. Comment on the issue first so work is not duplicated.

## Paid Setup Help

I offer paid StockVault setup, data import help and staff training. Contact sherifolabode@gmail.com with your shop type, current stock process and timeline. The open source core stays free.

