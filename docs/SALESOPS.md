# SalesOps

SalesOps adds the selling side of StockVault. It covers quotes, price lists,
promotions and coupons, customer credit, returns, recurring orders, delivery
notes with proof of delivery, commissions, customer segments, follow up tasks,
backorders, invoice documents and customer statements.

All money values are integer cents. Percentages use basis points, so 1000 means
ten percent. Dates use ISO date text. Every record belongs to one organisation
and every query is scoped to the organisation in the caller context.

## Integration

The parent application applies the schema once and delegates matching routes to
the service. The handler returns a status and payload pair for SalesOps routes
and returns None for every other path, so the parent can keep its own routing.

```python
from stockvault.salesops import SCHEMA, SalesOpsService

app.db.connect().executescript(SCHEMA)
salesops = SalesOpsService(app)
result = salesops.handle(ctx, method, path, query, body)
if result is not None:
    status, payload = result
```

The context needs org_id, user_id, role and scopes, exactly as the existing
application builds it. Query values may be plain values or lists of values, so
both parsed query strings and simple dictionaries work.

## Access rules

1. Viewer can read lists, details, previews, credit status, statements and the dashboard.
2. Staff can create quotes, returns, recurring orders, delivery notes, follow up tasks and backorders, and can apply credit notes and promotions.
3. Manager is required for price lists, promotions, coupons, credit profiles, credit holds, return approval and completion, commission plans, commission approval, payouts, segments and invoice voiding.
4. Token scopes still apply through the shared require helper. Read routes need the read scope and write routes need the write scope.

Every write runs in one database transaction and writes an audit entry in the
same transaction. A failed validation or stock shortage rolls the whole write
back, including reservations, redemptions and document numbers.

## Dashboard

GET /api/salesops/dashboard returns open quote value, quotes expiring within
seven days, pending returns, recurring orders due, dispatched and partly
delivered notes, open delivery exceptions, pending and approved commission
amounts, open backorder units, overdue invoice value, overdue follow up tasks,
active credit holds and held quarantine units. Pass on_date to view the board
as at a chosen date.

## Price lists and customer tiers

POST /api/salesops/price_lists creates a list with optional items. Each item
sets a unit price for a product from a minimum quantity, which gives quantity
breaks. A list may also carry a discount in basis points for products without
an item row. Lists can be limited to a customer tier, marked as the default,
given a priority and bounded by starts_on and ends_on effective dates.

PATCH /api/salesops/price_lists/{id} updates name, tier, discount, priority,
active state and effective dates. POST /api/salesops/price_lists/{id}/items
adds a quantity break and DELETE on the item route removes one.

POST /api/salesops/pricing/customers/{customer_id} assigns a tier and an
optional price list to a customer. GET on the same route reads the assignment.

POST /api/salesops/pricing/resolve prices lines without saving anything. Price
resolution order is strict.

1. A manual unit_price_cents on the line wins.
2. An explicit price_list_id wins next, and it must be active on the chosen date.
3. The customer assigned list wins next.
4. A list matching the customer tier wins next.
5. The default list wins next.
6. The product price is the final fallback.

Within a list, the largest quantity break at or below the line quantity wins.
The response names the price source for every line so staff can explain a price.

## Promotions and coupons

POST /api/salesops/promotions creates a promotion. Kinds are percent, fixed and
bogo. A bogo promotion uses buy_qty and get_qty and discounts the cheapest
eligible units. Promotions can be scoped to one product, one category or one
customer segment. They can require a minimum net subtotal, cap their own
discount with max_discount_cents, run between effective dates, limit total use,
limit use per customer, and require a coupon.

POST /api/salesops/promotions/{id}/coupons adds a coupon code with its own
usage limits and effective dates. Codes are stored in upper case. Adding a
coupon does not change whether the promotion requires one. Set coupon_required
when creating the promotion for a code only offer.

POST /api/salesops/promotions/preview prices lines and evaluates promotions
without redeeming anything. Stackable promotions apply in priority order, each
on the amount still remaining on eligible lines. A non stackable promotion is
compared against the full stackable set and the larger discount wins. Callers
can cap the total with max_promotion_cents or max_promotion_bps.

Redemption is recorded only when a quote converts to a sales order, when a
recurring order is generated, or when promotions are applied to an existing
draft or reserved unpaid order through POST /api/salesops/orders/{id}/promotions.
That keeps previews and abandoned quotes from burning coupon usage.

## Quotes

POST /api/salesops/quotes creates a quote for a customer and warehouse. Lines
are priced through the pricing rules, line discounts and promotions are applied,
and tax uses the organisation tax rate. The quote stores subtotal, line
discount, promotion discount, tax and total in cents, plus valid_until, terms
and a note.

The lifecycle is draft, sent, accepted, rejected, expired, cancelled and
converted. POST /api/salesops/quotes/{id}/send, accept, reject, cancel and
expire move a quote through those states with guards on every step. Accepting
checks customer credit. POST /api/salesops/quotes/expire sweeps quotes whose
validity date has passed. POST /api/salesops/quotes/{id}/clone copies a quote
into a fresh draft.

POST /api/salesops/quotes/{id}/convert creates a real sales order in the same
transaction. It rechecks expiry, credit and promotion availability, reserves
stock FEFO through the existing batch balances, records coupon redemption and
marks the quote converted. If stock is short the conversion rolls back, unless
allow_backorder is true, in which case the available stock is reserved, the
order stays draft and a backorder is opened for the shortfall.

## Customer credit

PUT /api/salesops/credit/customers/{customer_id} sets limit_cents, terms_days,
tier and status. Setting a tier also updates customer pricing so tier price
lists apply at once.

GET /api/salesops/credit/customers/{customer_id} returns the profile, exposure,
available credit, holds and an aging summary. Exposure counts unpaid sales
orders, accepted quotes, active holds and unapplied credit notes. A customer
with no profile is not credit controlled, but a blocking hold still stops new
orders.

POST /api/salesops/credit/customers/{customer_id}/check tests an additional
amount without saving anything. POST on the holds route places a hold with an
amount, an optional block_orders flag, a reason and an optional expiry date.
POST /api/salesops/credit/holds/{id}/release releases a hold and
POST /api/salesops/credit/expire_holds sweeps expired holds.

Credit is enforced when a quote is accepted, when a quote converts and when a
recurring order is generated. Aging buckets are current, one to thirty days,
thirty one to sixty days, sixty one to ninety days and over ninety days, based
on invoice due dates where present and order date plus terms otherwise.

## Returns and credit notes

POST /api/salesops/returns opens a return against a shipped sales order. Lines
reference sales lines and the total returned quantity can never exceed the
quantity sold, across all live returns for that line.

The flow is requested, approved, received, inspected and completed, with reject
and cancel exits. Receive records how many units arrived. Inspect splits the
received units into restock, quarantine and scrap quantities, with condition,
disposition, lot and expiry details.

Completing a return is one transaction. Restock units move back into a batch
through the shared stock ledger. Quarantine units are held outside available
stock until released or disposed through the quarantine routes, so damaged
goods can never be sold by accident. Scrap units add nothing back.

Settlement is refund, credit or none. The amount is valued from the original
line totals plus the matching tax share, less any promotion share, and can
never exceed the order total across completed returns. A refund needs a method
and a unique reference and can never exceed cash already paid. A credit
resolution issues a numbered credit note.

GET /api/salesops/credit_notes lists notes with remaining balance.
POST /api/salesops/credit_notes/{id}/apply applies a note to an unpaid order
for the same customer, in full or in part, and records a payment with method
credit_note so balances and statements stay true. POST on the void route voids
an untouched note.

GET /api/salesops/quarantine lists held units. Release moves units into stock
with a lot and expiry. Dispose closes the item without touching stock.

## Recurring orders

POST /api/salesops/recurring creates a schedule for a customer and warehouse.
Frequencies are weekly, monthly, quarterly, yearly and custom day counts, each
with an interval count. Monthly schedules remember their anchor day, so a
schedule starting on the last day of January runs on the last day of February
and returns to the last day of March.

Mode order creates a reserved sales order with pricing, promotions and credit
checks. Mode quote creates a draft quote valid for fourteen days. Schedules can
carry coupon codes, a price list, an end date, a maximum run count and
allow_backorder.

POST /api/salesops/recurring/generate generates everything due as at a date.
Each run is recorded against its scheduled date, so generating twice never
creates duplicates. With catch_up true, missed periods are generated in order
up to max_per_schedule. A failed run, for example a credit block, is recorded
with its error and the schedule does not advance, so fixing the cause and
generating again retries the same date. Pause, resume and cancel routes control
the schedule.

## Delivery notes and proof of delivery

POST /api/salesops/deliveries creates a delivery note for a reserved or shipped
order. Lines default to the full remaining quantity and can be split across
several notes, but planned quantity across live notes can never exceed the
order quantity. Carrier, tracking, scheduled date and address are stored, with
the customer address as the default.

Dispatch moves a note to dispatched. POST /api/salesops/deliveries/{id}/pod
records proof of delivery with received_by, an optional signature reference and
delivered quantities per line. Partial proof leaves the note partly_delivered
and more proof can be recorded until it is delivered.

POST /api/salesops/deliveries/{id}/exceptions records damaged, shortage,
refused, late, address and other exceptions, optionally linked to a return.
GET /api/salesops/delivery_exceptions lists them and the resolve route closes
one with a resolution note.

## Commissions

POST /api/salesops/commissions/plans creates a plan on a revenue or margin
basis. Tiers set a rate in basis points from a threshold. Rates are marginal,
so each band of basis earns its own rate, and the basis already accrued in the
period counts toward the bands. A single rate_bps is accepted as a one tier
plan.

POST /api/salesops/commissions accrues commission for a sales order and a
member of the organisation. Revenue basis is subtotal less discount. Margin
basis also removes cost of goods and needs a shipped order. One accrual per
plan, user and order is enforced.

Commissions move from pending to approved, and can be rejected or cancelled
before payout. POST /api/salesops/commissions/payouts gathers approved unpaid
commissions for a user and period, or an explicit list of commission ids. A
payout must be approved before it can be paid with a reference, and paying marks
every included commission paid. Cancelling a payout releases its commissions.

Returns claw commission back. Unpaid accruals are reduced in proportion to the
returned value. Paid accruals create a pending negative clawback entry so the
next payout settles it. GET /api/salesops/commissions/summary totals pending,
approved and paid amounts per person.

## Segments and follow up tasks

POST /api/salesops/segments creates a manual segment from customer ids or a
rules segment. Rules can test total spent, order count, open balance, recent
ordering, purchased category and customer tier. Rules segments refresh on
creation and through POST /api/salesops/segments/{id}/refresh. Manual members
survive a refresh. Member routes add and remove customers.

POST /api/salesops/followups creates a task for a customer with an assignee,
due date and priority. Tasks can be completed, cancelled and reopened. The list
route filters by status, assignee, customer and overdue state.

POST /api/salesops/followups/generate creates tasks in bulk for a segment, for
quotes expiring within a chosen window, or for overdue invoices. Generation is
deduplicated against open tasks with the same title and source, so running it
daily is safe.

## Backorders

POST /api/salesops/backorders opens a backorder for a customer, warehouse and
product, priced through the pricing rules unless a price is given. Backorders
also arrive from quote conversion when allow_backorder is used. Priority
controls allocation order, with lower numbers served first.

POST /api/salesops/backorders/allocate reserves newly arrived stock for open
backorders in priority order, FEFO, skipping expired batches. Partial
allocation is the default and can be turned off with allow_partial. A manual
backorder gets its own sales order on first allocation. A backorder linked to
an existing order reserves against that order line and the order becomes
reserved once every shortfall is covered.

Cancel releases reservations and cancels an unpaid allocated order that was
created for the backorder. Fulfil closes an allocated backorder once its order
has shipped.

## Invoices and statements

POST /api/salesops/invoices issues an invoice document for a sales order.
Issuing twice returns the same invoice. The due date defaults to the issue date
plus the customer terms. The document snapshot stores seller, buyer, warehouse,
lines, promotions, totals, currency, tax rate, payment instructions and notes,
so later catalogue changes never rewrite an issued invoice.

GET /api/salesops/invoices/{id} returns the document with live paid amount,
balance, payments and a computed status of issued, partly_paid, paid, overdue
or void. Voiding is blocked once any payment exists.

GET /api/salesops/statements/customers/{customer_id} builds a statement for a
period with opening balance, dated order, payment and available credit entries,
a running balance, closing balance, refund totals, aging and current credit
position. POST on the same route saves a snapshot and GET /api/salesops/statements
lists saved snapshots.

## Route index

1. GET /api/salesops/dashboard
2. GET and POST /api/salesops/price_lists, with detail, update and item routes
3. POST /api/salesops/pricing/resolve and customer pricing routes
4. GET and POST /api/salesops/promotions, preview, detail, update and coupon routes
5. GET and POST /api/salesops/quotes, with lifecycle, clone, expire and convert routes
6. POST /api/salesops/orders/{id}/promotions
7. Credit profile, check, hold, release and expire routes under /api/salesops/credit
8. GET and POST /api/salesops/returns, with approve, reject, cancel, receive, inspect and complete routes
9. GET /api/salesops/quarantine with release and dispose routes
10. GET /api/salesops/credit_notes with apply and void routes
11. GET and POST /api/salesops/recurring, with generate, pause, resume and cancel routes
12. GET and POST /api/salesops/deliveries, with dispatch, fail, cancel, pod and exception routes
13. GET /api/salesops/delivery_exceptions with a resolve route
14. Commission plans, accrual, summary and payout routes under /api/salesops/commissions
15. GET and POST /api/salesops/segments, with refresh and member routes
16. GET and POST /api/salesops/followups, with generate and lifecycle routes
17. GET and POST /api/salesops/backorders, with allocate, cancel and fulfil routes
18. GET and POST /api/salesops/invoices, with document and void routes
19. Statement routes under /api/salesops/statements

## Testing

The test suite applies the schema in setup and exercises pricing precedence,
quantity breaks, promotion stacking and caps, coupon limits, quote lifecycle
and conversion, credit exposure and holds, return inspection with restock and
quarantine, credit note application, recurring schedules with month end
anchoring and retry after failure, proof of delivery with exceptions,
commission tiers and payouts with clawback, segment rules, follow up
generation, backorder allocation priority, invoice documents, statements, role
checks, tenant isolation and audit writing.

Run the salesops test module with the unittest runner from the project root.
