# API guide

Base path is /api. Sign in with the session cookie from register or login, or send a scoped API token as a bearer token.

## Core flow

1. POST /api/register creates an organisation and owner.
2. POST /api/warehouses creates a warehouse.
3. POST /api/products creates a product. Money fields are integer cents.
4. POST /api/purchase_orders creates an approved purchase order.
5. POST /api/purchase_orders/ID/receive receives stock into batches.
6. POST /api/sales_orders reserves stock expiry first.
7. POST /api/sales_orders/ID/ship ships and records cost of goods sold.
8. POST /api/sales_orders/ID/payments records money received.
9. GET /api/dashboard returns valuation, revenue, outstanding balance, margin and alerts.
10. GET /api/audit/verify checks the audit chain.

## Safe retries

Send an Idempotency-Key header on stock and money writes. Repeating the same key with the same body returns the first response. Reusing the key with a different body returns a conflict.

## Roles

Viewer reads. Staff operates orders and stock. Manager adjusts stock, cancels orders and approves stocktakes. Admin manages members, tokens, webhooks and audit. Owner has every permission.

## Errors

Errors return JSON with error, code and request_id fields. Validation returns 422. Conflicts return 409. Missing tenant records return 404 so other organisations cannot probe record existence.

## Extension namespaces

Every extension route requires the same session or bearer token as core.
Role and token scope checks apply inside each service. Unknown extension
routes return 404. Records from another organisation return 404.

| Namespace | Purpose | Guide |
| --- | --- | --- |
| /api/finance | Double entry accounting, expenses, supplier bills, banking, tax, budgets and statements | FINANCE.md |
| /api/procurement | Requisitions, quotes, contracts, inspection, landed cost, returns and scorecards | PROCUREMENT.md |
| /api/salesops | Quotes, price lists, promotions, credit, returns, recurring orders and commissions | SALESOPS.md |
| /api/warehouseops | Bins, putaway, picking, packing, shipments, serials, kits, holds and recalls | WAREHOUSEOPS.md |
| /api/analytics | Forecasting, planning, classification, margin scenarios, alerts and saved reports | ANALYTICS.md |
| /api/platformops | Settings, approvals, tasks, notifications, documents, imports, backups and search | PLATFORMOPS.md |

GET on a namespace root returns its dashboard summary. Finance also accepts
GET /api/finance/dashboard. The machine readable description is available at
GET /api/openapi.json without authentication. It describes core paths,
extension namespaces, security schemes, pagination, idempotency and errors.

## Python SDK and command line

The stockvault.client module provides StockVaultClient with typed core
methods, resource helpers, extension namespaces, pagination and safe retry.
The stockvault.cli module provides operator commands for health, dashboard,
stock, orders, payments, reports, imports, audit verification and generic
extension calls. See SDK.md for examples.
