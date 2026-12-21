# Architecture

StockVault is a standard library Python WSGI application backed by SQLite.

## Layers

- HTTP routing, validation, authentication, authorisation and idempotency live in the application module.
- Schema, migrations, indexes, triggers and transaction handling live in the database module.
- Password hashing, token hashing, secret encryption and webhook signing live in the security module.
- The dashboard is static HTML, CSS and JavaScript served by the same process.

## Stock truth

Batches identify a product in a warehouse with a lot, expiry date and unit cost. Movements record signed quantity changes against a batch. On hand equals the sum of movement deltas. Reserved equals active reservations. Available equals on hand minus reserved. Valuation equals on hand multiplied by batch cost.

Sales reservation walks batches in expiry order, skips expired batches, and writes reservations inside an immediate transaction. Shipping consumes reservations and writes negative movements, so cost of goods sold comes from the batches actually picked.

## Money truth

All money is integer cents. Tax and discounts use basis points with rounded integer arithmetic. Payments cannot exceed the order balance and cannot reuse a reference inside an organisation.

## Audit truth

Each audit entry includes the previous entry hash for the organisation. Verification walks the chain and reports the first broken link. Webhook events are written to an outbox in the same transaction as the business change, then delivered with retry backoff.

## Scaling path

One writer process per SQLite file is the supported shape. That serves a single business well and keeps deployment cheap. The scale path is a Postgres adapter behind the same domain rules, plus object storage for exports and a queue worker for webhook delivery.

## Extension modules

Version 2 adds six domain services beside the core ledger.

- Finance owns chart of accounts, journals, periods, expenses, supplier
  bills, bank reconciliation, tax, budgets and financial statements.
- Procurement owns requisitions, requests for quote, contracts, inspection,
  landed cost, supplier returns, three way match and scorecards.
- Sales operations owns quotes, pricing, promotions, credit control,
  returns, recurring orders, delivery proof and commissions.
- Warehouse operations owns locations, putaway, picking waves, packing,
  shipments, serial numbers, kits, quality holds, recalls and cycle counts.
- Analytics owns demand history, forecasting, inventory planning,
  classification, margin scenarios, alerts and saved reports.
- Platform operations owns settings, feature flags, approvals, tasks,
  notifications, documents, import staging, backups, data quality, search,
  saved views, usage metering and retention.

Each service owns its schema, scopes every query by organisation, checks role
and token scope, validates money as integer cents where money moves, and
writes audit entries inside the business transaction. Extension stock effects
write through the same immutable movement ledger as core receiving, shipping,
transfer and stocktake flows.

## Startup and migration safety

Schema setup is serialised with a host file lock beside the database. Several
worker processes can start against one SQLite file without racing DDL. The
lock covers core migration and extension schema creation. It does not make
SQLite a multi host database. Run one database file on one host volume, or
move to the Postgres scale path for many hosts.

## Idempotency recovery

A stock or money write first reserves its idempotency key. A completed
response is stored and replayed. A reservation left by a crashed process for
more than ten minutes is treated as abandoned and can be retried with the
same key. Fresh reservations still block concurrent duplicates.
