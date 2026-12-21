# Finance guide

StockVault finance is a double entry ledger built for trading businesses.
Every amount is integer cents. Every write runs in one database
transaction, is scoped to one organisation, checks the caller role and
token scope, and writes an audit entry in the same transaction as the
change it describes.

## Integration contract

1. The module is `stockvault/finance.py`.
2. `SCHEMA` holds the SQLite DDL. Apply it after the core schema because
   finance tables reference organisations, users, suppliers, customers,
   sales orders and purchase orders.
3. `FinanceService` takes the existing `App` object.
4. `handle(ctx, method, path, query, body)` returns a status and data
   pair for finance routes and returns `None` for every other route, so
   the main router can fall through to its own handlers and its own
   not found response.
5. The context carries `user_id`, `org_id`, `role` and `scopes`, exactly
   as the core application builds it.
6. Validation failures raise the shared `ApiError` with status 422.
   State conflicts raise 409. Records from another organisation raise
   404 so tenant boundaries cannot be probed.

## Money and currency rules

1. Ledger lines are always in the organisation base currency.
2. Expenses, supplier bills and supplier payments may carry a document
   currency. The exchange rate is stored as `rate_micro`, meaning the
   rate multiplied by one million, so conversion uses exact integer
   arithmetic with rounding half away from zero.
3. A rate may be supplied on the document or read from stored currency
   rates. The newest rate on or before the document date wins. When
   only the reverse pair is stored, the inverse rate is derived.
4. Supplier payables leave the ledger at the rate they entered. Any
   movement between the bill rate and the payment rate is booked to
   foreign exchange gain or foreign exchange loss. It is never hidden
   inside the payable balance.
5. Rounding drift across bill lines is placed on the first line so the
   journal always ties to the document header to the cent.

## Chart of accounts

`POST /api/finance/accounts/seed` creates the default chart. Seeding is
idempotent and never overwrites an account the business has renamed.
The chart covers cash, bank, receivables, inventory, input tax,
prepayments, equipment, accumulated depreciation, supplier advances,
payables, tax payable, accruals, customer deposits, payroll payable,
loans, owner capital, retained earnings, opening balance equity,
revenue, other income, sales returns, exchange gain, cost of goods
sold and the common operating expense accounts.

Custom accounts carry a code, a type, a subtype, a normal balance, an
optional parent of the same type and a flag for whether posting is
allowed. Inactive accounts and group accounts refuse new journal lines.
Account lists include live debit, credit and balance totals. The ledger
view for one account shows an opening balance, every posted line in
date order and a running balance that stays correct across pages.

## Journals

1. A journal needs at least two lines.
2. Each line carries exactly one of debit or credit.
3. Total debits must equal total credits and must be above zero.
4. Lines may carry a memo, a cost center, a party and a tax rate.
   Supplier and customer parties are checked against the organisation.
5. Draft journals can be edited and voided. Staff may draft. Managers
   post.
6. Posted journals are immutable. Database triggers refuse line edits,
   line deletes and journal deletes once a journal is posted.
7. Corrections happen by reversal. A reversal swaps every line, links
   both entries and marks the original as reversed. A journal cannot
   be reversed twice and a reversal cannot itself be reversed.
8. Opening balances post against opening balance equity automatically.
   The caller supplies the asset, liability, income or expense lines
   and the service adds the balancing equity line.

## Accounting periods

Periods can be created one at a time or generated for a whole year.
Overlapping periods are refused. Locking a period refuses any journal
dated inside it, enforced both in the service and by database triggers
so direct writes cannot bypass the lock. A period with draft journals
cannot be locked or closed. Unlocking is an admin action. Closing is
final.

Closing a period can move income and expense balances into retained
earnings with a closing journal dated on the final day of the period.
A profit credits retained earnings. A loss debits it. After closing,
the balance sheet carries the result inside equity and the profit and
loss accounts start again from zero.

## Expenses

Expenses move through draft, submitted, approved and paid, with
rejected and void as side states. The creator cannot approve their own
expense unless they are an admin or the owner. Approval recognises the
expense, input tax and an accrual, so profit lands in the expense
period. Payment settles the accrual from a bank account or from cash.
Voiding an approved or paid expense reverses the journals instead of
deleting history. Tax may be typed directly or computed from a stored
input tax rate.

## Supplier bills and payments

A bill carries supplier, bill number, issue date, due date, currency
and lines. Each line names an expense or asset account, an amount and
optional tax. Bill numbers are unique per supplier. A draft bill posts
nothing. Opening or approving a bill debits the line accounts and input
tax and credits accounts payable.

Payments allocate across many bills at once. Allocation cannot exceed a
bill balance, the payment amount or the supplier boundary. Money paid
beyond the allocated bills becomes a supplier advance and can be
allocated to a later bill without moving cash again. Voiding a payment
reverses its journals, restores bill balances and returns bills to open
or partly paid as appropriate. A bill with payments cannot be voided
until those payments are voided.

## Customer credit notes

A credit note is drafted, then issued by a manager. Issuing debits
sales returns and output tax and credits accounts receivable. Credit
can then be applied across sales orders, never beyond the unapplied
credit and never beyond an order balance after cash payments and other
credit. Applications can be undone by a manager. Voiding an issued
note reverses its journal, and only after every application is undone.

## Existing orders

Finance reads the orders the core application already owns and can post
them into the ledger without duplicating them.

1. Posting a reserved or shipped sales order debits receivables and
   credits revenue and output tax. Posting twice is refused.
2. Posting a received purchase order debits inventory and input tax
   and credits payables.
3. A supplier bill linked to a purchase order and a purchase order
   journal cannot both recognise the same debt. The second route is
   refused with a conflict.
4. A customer receipt records the payment on the sales order and posts
   cash or bank against receivables in the same transaction. Receipt
   references stay unique per organisation through the core payments
   table.

## Bank accounts and reconciliation

Each bank account maps to one ledger account, so book balance is always
the ledger balance of that account. The opening statement balance feeds
reconciliation only. Post an opening balance journal as well when the
book balance should carry the same starting point. Statement lines
import in batches
of up to five hundred. A hash of account, date, description, reference
and amount makes reimporting the same statement safe. Duplicates are
counted and skipped, never doubled.

Matching connects a statement line to a posted journal line on the same
bank ledger account with the same signed amount. Suggestions rank by
date distance and reference text. Auto matching only acts when exactly
one candidate exists. Ambiguous lines stay untouched for a human.

Categorising a statement line posts the other side of the entry and
marks the line reconciled. Rules match description or reference text,
amount sign and amount range in priority order. A rule either suggests
an account or posts automatically when the business has opted in. The
reconciliation summary shows book balance, statement balance, cleared
balance, the difference and the unreconciled totals.

## Tax

Tax rates carry a code, a rate in basis points, a kind of output, input
or both, and optional effective dates. The tax summary for a range
combines output tax from reserved and shipped sales orders, less tax
on issued credit notes, against input tax from open and paid supplier
bills and approved and paid expenses. It also reports net sales, net
purchases and the tax payable ledger balance so document tax and ledger
tax can be compared before filing.

Tax periods cannot overlap. Filing stores a snapshot of output tax,
input tax and net payable with the filing reference, so later document
changes never rewrite a filed return. Paying a filed period debits tax
payable and credits bank. A period with a refund due cannot be paid.

## Budgets

A budget covers income and expense accounts by month. Each line names
an account, a month label and an amount. Variance compares the budget
with posted journals in that month. Income variance is favourable when
actual income beats budget. Expense variance is favourable when actual
spending stays under budget. Managers create budgets. Admins approve
them.

## Reports

1. Trial balance lists every nonzero account balance as debit or credit
   and proves the two totals agree.
2. Profit and loss shows revenue, cost of goods sold, gross profit,
   other income, operating expenses, net profit and margins in basis
   points.
3. Balance sheet shows assets, liabilities, equity and current
   earnings, and proves assets equal liabilities plus equity plus
   current earnings.
4. Cashflow follows journals touching cash and bank accounts and
   classifies each journal as operating, investing or financing from
   the other accounts in the entry. Opening cash plus net change
   equals closing cash.
5. Aged payables combines open supplier bills with received purchase
   orders that have no linked bill, so one debt is never counted
   twice. A partly received order only owes for what arrived, with tax
   in the same proportion as the full order. Buckets run from not due
   through over ninety days.
6. Aged receivables uses sales order balances after cash payments and
   applied credit, with terms of thirty days from order creation, and
   reports unapplied credit beside the total.
7. General ledger lists posted lines with account, journal and source
   filters for audit work.
8. The dashboard summarises cash and bank, receivables, payables, tax
   payable, month revenue and profit, open and overdue bills, pending
   expenses, draft journals, unreconciled bank lines and top expenses.

## Roles

1. Viewers read accounts, journals, documents, bank data and reports.
2. Staff draft journals, raise expenses and bills, import bank lines,
   match and categorise statement lines, apply credit, record customer
   receipts and store currency rates.
3. Managers post and reverse journals, approve and pay expenses, open
   and pay bills, issue credit notes, manage bank accounts, rules, tax
   rates, tax periods, budgets, accounts and periods, and post orders.
4. Admins lock and close periods and approve budgets.
5. Token scopes apply on top of roles through the shared require check.
   A read only token cannot write even when its owner could.

## Route map

Accounts live under `/api/finance/accounts`. Periods live under
`/api/finance/periods`. Journals live under `/api/finance/journals`.
Opening balances post to `/api/finance/opening_balances`. Expenses live
under `/api/finance/expenses`. Bills live under `/api/finance/bills`.
Supplier payments live under `/api/finance/supplier_payments`. Credit
notes live under `/api/finance/credit_notes`. Bank accounts live under
`/api/finance/bank_accounts` and statement lines under
`/api/finance/bank_transactions`. Rules live under
`/api/finance/recon_rules`. Tax rates live under
`/api/finance/tax_rates`, tax periods under
`/api/finance/tax_periods` and the live summary under
`/api/finance/tax_summary`. Budgets live under `/api/finance/budgets`.
Currency rates live under `/api/finance/currency_rates` and conversion
under `/api/finance/currency/convert`. Reports live under
`/api/finance/reports` with names `trial_balance`, `profit_loss`,
`balance_sheet`, `cashflow`, `aged_payables`, `aged_receivables` and
`general_ledger`. Order posting lives under
`/api/finance/sales_orders` and `/api/finance/purchase_orders` with
`post_journal` and `receipts` actions. The summary screen reads
`/api/finance/dashboard`.

## Design decisions worth knowing

1. Reversed journals still count in reports together with their
   reversal, so the pair nets to zero and the audit trail stays whole.
2. Draft and void journals never count in any report.
3. Document ageing and ledger balances are reported side by side
   rather than forced to agree, because a business may age documents
   before posting every order journal.
4. Cashflow classifies a whole journal by its strongest counterparty
   signal. Financing wins over investing, and investing wins over
   operating, which keeps loan and equipment entries out of operating
   cashflow even when fees ride along.
5. Every sequence number is allocated inside the writing transaction,
   so concurrent writers cannot mint the same entry number.
