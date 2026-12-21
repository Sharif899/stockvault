# Procurement guide

## Purpose and integration

Procurement adds requisitions, RFQs, supplier quotes, contracts, price lists, purchase planning, goods receipt inspection, quarantine, landed cost, supplier returns, debit notes, supplier bills, three way matching, supplier scorecards and contract expiry alerts. It reuses core products, suppliers, warehouses, purchase orders, purchase lines, batches and stock movements. Accepted goods enter the same batch ledger as core receipts. Quarantined goods stay outside available stock until a manager releases them.

The parent application applies the core schema first, then applies `SCHEMA` from `stockvault.procurement`, creates one `ProcurementService` with the core `App`, authenticates the caller and passes the context dictionary to `handle`. The handler returns `None` outside `/api/procurement`, so core routing can continue. Inside procurement it returns a status and data pair. Query values may use the parsed query shape with list values or plain scalar values.

```python
from stockvault.procurement import ProcurementService, SCHEMA

app.db.connect().executescript(SCHEMA)
procurement = ProcurementService(app)
result = procurement.handle(ctx, method, path, query, body)
```

## Roles and segregation

Viewer can read. Staff can create and operate procurement records. Manager can approve, award, release quarantine, approve returns and plans, apply landed cost and override bill exceptions. Admin can manage approval policies and also holds manager rights through the core role ranking. Owner holds every right. Token scope is checked with the core `App.require` rule, so a read scope cannot write even when the role is senior.

Segregation is enforced where value or stock changes hands. A requester cannot approve, reject or convert their own requisition. An RFQ creator and linked requester cannot award the RFQ. A receiver cannot inspect or release their own goods receipt. A plan creator cannot approve the plan. A return creator cannot approve the return. A bill creator or matcher cannot override that bill exception. Each requisition approver can decide only once in a round.

## Requisitions and approval

A requisition belongs to one warehouse and has product lines with quantity and estimated unit cost in cents. Draft and rejected requisitions can be edited. Submission snapshots the approval rule, so later policy edits do not rewrite a live decision. Rejection needs a reason. Editing a rejected requisition returns it to draft and the next submission starts a new approval round while keeping history.

Admin approval policies have an upper threshold in cents, a required approval count, a minimum role and optional admin or owner gates. Submission picks the smallest active threshold that covers the estimated total, with an open threshold used last. Without a custom policy the default rule is one manager approval up to 100000 cents, two approvals with an admin gate up to 1000000 cents, and three approvals with admin and owner gates above that amount. Extra approvals are accepted when the count is met but a senior gate is still missing.

An approved requisition can become an RFQ or a purchase order. Purchase order conversion uses an effective supplier price when one exists, otherwise the requisition estimate. The response names the price source for every line. A linked contract must be active, belong to the supplier and cover the order date.

## RFQs and quotes

An RFQ has a warehouse, product lines, target unit costs, invited suppliers, an issue date and a due date. It can link to an approved requisition. Quotes are accepted only from invited suppliers while the RFQ is open. A late quote needs a manager and an explicit late flag. One supplier has one quote per RFQ. Partial quotes can be recorded for visibility, but they are not eligible for award.

Comparison scores eligible quotes out of 100. Price gives 60 points from the lowest eligible total. Lead time gives 25 points from the fastest eligible lead time. Validity gives 10 points, capped at 30 remaining days. Completeness gives 5 points. Expired and partial quotes stay visible with eligibility flags. Award needs a manager, a complete and current quote, and a reason when the chosen quote is neither recommended nor lowest. Award can create a core purchase order with quote lines, freight and quote tax. The procurement link records source, freight and tax basis for later matching.

## Contracts and price lists

A supplier contract has a reference, start and end dates, notice days, payment terms and an optional rebate rate in basis points. Draft contracts can be edited. Manager activation starts the contract. Termination suspends active linked price lists and resolves open alerts. Renewal creates a draft successor and can copy active or expired price lists and lines as drafts for review. The expiry sweep marks due contracts and price lists expired.

A price list belongs to a supplier and may link to a contract. It has effective dates and product tiers with minimum quantity, unit cost in cents and lead time. Linked price dates must sit inside the contract. Activation needs lines and an active linked contract. Activation rejects an overlapping active tier for the same supplier, product and minimum quantity. Price lookup checks active status, effective dates, contract status and contract dates. For one supplier it prefers the deepest quantity tier, then the newest effective date, then the lowest cost. Across suppliers planning prefers the lowest cost.

## Purchase planning

Planning is warehouse specific. It reads on hand, reserved and available stock from core batches, reorder level from the product, demand from reserved and shipped sales lines in the demand window, and open purchase order quantity. Arrived goods that are pending or quarantined are removed from incoming quantity because they are physically present but not accepted. Rejected quantity stays in expected supply because the supplier still owes acceptable goods or a credit decision.

Cover days equal horizon days plus lead time days plus safety days. Forecast quantity is daily demand multiplied by cover days and rounded up. Target stock is the greater of reorder level and forecast quantity. Projected stock is available stock plus net incoming quantity. Suggested quantity is target stock minus projected stock, with a floor of zero. Reason codes explain reorder pressure, forecast demand, empty available stock, incoming stock and reserved stock.

Supplier choice prefers the cheapest effective price across suppliers for the suggested quantity. Without a price it uses the most recent purchase order supplier and cost. Without either it uses product cost and leaves supplier empty. A generated plan needs manager approval from someone other than the creator. Conversion can create one purchase order per supplier, keep unassigned lines for a later conversion, or create one draft requisition for the full plan.

## Goods receipt and quality

A goods receipt can link to a purchase order or stand alone with supplier, warehouse and product lines. Linked receipts must match purchase order supplier and warehouse. Receipt quantity cannot exceed ordered quantity after accepted, pending and quarantined quantity are counted. Cancelled receipts release capacity. Rejected quantity can be delivered again.

Inspection splits pending quantity into accepted, rejected and quarantined quantity. Sampled quantity and defect quantity are recorded with defect code and notes. Accepted quantity creates or reuses a batch and writes a core stock movement. It also advances the purchase line received quantity and purchase order status. Rejected and quarantined quantity write no stock movement. Expiry tracked products need an expiry date for acceptance, and expired goods cannot be accepted. Quarantine release is a manager decision to accept or reject some or all held quantity. Receipt status and totals always show pending, accepted, rejected, quarantined and returned quantity.

## Landed cost

Landed cost records freight, duty, insurance, handling or another charge in cents against accepted receipt lines. Allocation basis can be value, weight or quantity. Value uses accepted quantity multiplied by unit cost. Weight uses accepted quantity multiplied by grams per unit. Quantity uses accepted quantity. Allocation uses the largest remainder method, so line allocations sum exactly to the charge and ties resolve by line order. A zero value basis can fall back to quantity only when the caller asks for that fallback. Weight allocation requires weight on every line.

Applying landed cost updates batch unit cost only when the batch still holds exactly the allocated quantity and belongs to one accepted receipt line. Shared or partly sold batches are reported as skipped, while the allocation remains recorded on the receipt line. An unapplied landed cost can be voided. Applied landed cost cannot be voided through this module.

## Supplier returns and debit notes

A supplier return can take available stock from a batch or held quantity from quarantine. Reserved stock is protected. Quarantine returns reduce held quantity and increase returned quantity without a stock movement. Stock returns write a negative core movement when shipped. Return value uses line unit cost, tax basis points and integer cents. Approval needs a manager other than the creator. Shipment can issue a debit note at once or leave debit note issue for a later call. Debit notes can be settled with a settlement reference or voided by a manager while still issued. Issued debit notes reduce net payable in bill matching.

## Supplier bills and three way match

A supplier bill links to one purchase order and supplier. Its reference is unique for that supplier. Goods, freight and tax are stored in cents. A supplied total must equal goods plus freight plus tax. Bill lines link to purchase lines, so product, ordered quantity, accepted quantity and purchase price are known without trusting bill text.

Matching compares purchase order, accepted receipt quantity and bill. Expected goods value uses the smaller of billed and accepted quantity at purchase price. Expected freight is purchase order freight scaled by billed goods value at purchase price. Expected tax uses the purchase order tax basis on expected goods plus expected freight. Variance is bill total minus expected total. Tolerance can be fixed cents, basis points of expected total, or both. Billed quantity above accepted quantity is always an exception, even with a large tolerance. Price variance, quantity variance and partly billed lines are reported per line. A manager who neither created the bill nor ran the match can approve an exception override with a reason. That moves the bill to approved for payment. This module does not execute payment.

## Supplier scorecards

Scorecards can cover a date period and rank every supplier. Quality gives 40 points from accepted share of inspected quantity, blended with defect rate when samples exist. Delivery gives 30 points from on time first receipts and average lead time from purchase order creation to first receipt. Price gives 20 points from weighted quote premium above the lowest quote for the same RFQ line. Compliance gives 10 points from bill accuracy and quote win rate. Missing components are excluded and the score is scaled over available points, with data completeness shown in basis points. A supplier with no measured activity has no score and ranks last. Managers can save a snapshot with the full metrics.

## Contract expiry alerts

Expiring contract reads list active contracts ending within a chosen window, with days remaining, severity and notice due flag. Alert generation stores one alert per contract and threshold bucket. Buckets are expired, 7 days critical, 30 days high, 60 days medium and 90 days low. Generation is idempotent for a bucket. Managers can acknowledge open alerts. Termination resolves open alerts for that contract.

## Routes

All routes sit below `/api/procurement`. Collection routes support list reads and creation where creation is shown. Detail routes use the numeric id. List routes accept limit, offset, search text and the filters named in the service list specifications.

```text
GET dashboard
GET or POST approval_policies; POST approval_policies/ID/deactivate
GET or POST requisitions; GET or PATCH requisitions/ID
POST requisitions/ID/submit; POST requisitions/ID/approve; POST requisitions/ID/reject
POST requisitions/ID/cancel; POST requisitions/ID/convert_to_rfq
POST requisitions/ID/convert_to_purchase_order
GET or POST rfqs; GET rfqs/ID; POST rfqs/ID/issue; POST rfqs/ID/cancel
POST rfqs/ID/invite_suppliers; POST rfqs/ID/quotes; GET rfqs/ID/comparison; POST rfqs/ID/award
GET quotes/ID; POST quotes/ID/withdraw
GET or POST contracts; GET contracts/ID; POST contracts/ID/activate
POST contracts/ID/terminate; POST contracts/ID/renew; POST contracts/ID/price_lists
GET contracts/expiring; POST contracts/expire_due
GET or POST price_lists; GET price_lists/ID
POST price_lists/ID/activate; POST price_lists/ID/suspend; GET price_lookup
GET contract_alerts; POST contract_alerts/generate; POST contract_alerts/ID/acknowledge
GET plans; POST plans/preview; POST plans/generate; GET plans/ID
POST plans/ID/approve; POST plans/ID/convert; POST plans/ID/cancel
POST plans/ID/lines/LINE_ID/supplier
GET or POST goods_receipts; GET goods_receipts/ID; POST goods_receipts/ID/inspect
POST goods_receipts/ID/release_quarantine; POST goods_receipts/ID/close
POST goods_receipts/ID/cancel
GET or POST landed_costs; GET landed_costs/ID; POST landed_costs/ID/apply
POST landed_costs/ID/void
GET or POST supplier_returns; GET supplier_returns/ID
POST supplier_returns/ID/approve; POST supplier_returns/ID/ship
POST supplier_returns/ID/cancel; POST supplier_returns/ID/debit_note
GET debit_notes; GET debit_notes/ID; POST debit_notes/ID/settle; POST debit_notes/ID/void
GET or POST supplier_bills; GET supplier_bills/ID; POST supplier_bills/ID/match
POST supplier_bills/ID/void
GET three_way_matches; GET three_way_matches/ID
POST three_way_matches/ID/approve_override
GET scorecards; POST scorecards/snapshot; GET suppliers/ID/scorecard
```

## Data and audit rules

Every procurement table carries `org_id`. Reads and writes check organisation scope, and cross organisation records return not found. Money fields end in `_cents` and use integers. Rates use basis points. Quantities are whole units. Writes run in one database transaction with the audit entry, so a failed line rolls back the header, stock movement, status change and audit write together. Optimistic version checks apply where the API accepts a version on update. Status transitions reject invalid states with conflict errors. Validation errors use the core error shape through `ApiError`.

## Testing

Run `python3 -m unittest tests.test_procurement`. The suite applies `SCHEMA` in setup, builds organisation scoped users and core catalogue records, and covers approval thresholds, segregation, RFQ scoring and award, contract prices, planning, inspection, quarantine, landed cost bases, returns, debit notes, three way matching, scorecards, alerts, tenant isolation, role checks, token scope, atomic rollback and audit chain validity.
