import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stockvault.app import ApiError, App
from stockvault.finance import FinanceService, SCHEMA


def register(app, email="owner@example.com", org="Acme Stores"):
    status, data, _token = app.register(
        {"org_name": org, "name": "Owner", "email": email,
         "password": "StrongPass123", "tax_bps": 1000}, {})
    assert status == 201, data
    return {"user_id": data["user"]["id"], "org_id": data["org"]["id"],
            "role": "owner", "scopes": ["read", "write", "admin"]}


class FinanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        # Integration applies SCHEMA with the core schema. Tests apply it
        # directly so this module can be verified on its own.
        self.app.db.connect().executescript(SCHEMA)
        self.ctx = register(self.app)
        self.fin = FinanceService(self.app)
        self.fin.seed_accounts(self.ctx)
        self.accounts = {
            row["code"]: row["id"]
            for row in self.fin.list_accounts(
                self.ctx, {"limit": ["200"]})["items"]}
        self.warehouse = self.app.create_simple(
            self.ctx, "warehouses",
            {"name": "Main", "code": "MAIN"},
            [("name", "text", True), ("code", "text", True)])
        self.supplier = self.app.create_simple(
            self.ctx, "suppliers", {"name": "Supplier One"},
            [("name", "text", True)])
        self.supplier2 = self.app.create_simple(
            self.ctx, "suppliers", {"name": "Supplier Two"},
            [("name", "text", True)])
        self.customer = self.app.create_simple(
            self.ctx, "customers", {"name": "Customer One"},
            [("name", "text", True)])
        self.product = self.app.create_simple(
            self.ctx, "products",
            {"sku": "MED1", "name": "Medicine", "cost_cents": 400,
             "price_cents": 10000},
            [("sku", "text", True), ("name", "text", True),
             ("cost_cents", "int", False), ("price_cents", "int", False)])
        self.user_seq = 0

    def tearDown(self):
        self.tmp.cleanup()

    def acct(self, code):
        return self.accounts[code]

    def make_ctx(self, role, scopes=None):
        self.user_seq += 1
        email = "user%d@example.com" % self.user_seq
        with self.app.db.tx() as conn:
            user_id = conn.execute(
                "INSERT INTO users(email,name,password_hash) VALUES(?,?,?)",
                (email, "User", "x")).lastrowid
            conn.execute(
                "INSERT INTO memberships(org_id,user_id,role) VALUES(?,?,?)",
                (self.ctx["org_id"], user_id, role))
        return {"user_id": user_id, "org_id": self.ctx["org_id"],
                "role": role, "scopes": scopes or ["read", "write", "admin"]}

    def journal(self, lines, entry_date="2027-01-05", memo="Entry",
                post=True, ctx=None):
        return self.fin.create_journal(ctx or self.ctx, {
            "entry_date": entry_date, "memo": memo, "post": post,
            "lines": lines})

    def simple_journal(self, debit_code, credit_code, amount,
                       entry_date="2027-01-05", memo="Entry"):
        return self.journal([
            {"account_id": self.acct(debit_code), "debit_cents": amount},
            {"account_id": self.acct(credit_code), "credit_cents": amount},
        ], entry_date=entry_date, memo=memo)

    def balance(self, code, as_of="2027-12-31"):
        rows = self.fin.list_accounts(
            self.ctx, {"limit": ["200"]})["items"]
        return next(r["balance_cents"] for r in rows if r["code"] == code)

    def make_bank(self, name="Main Bank", code="1010"):
        return self.fin.create_bank_account(self.ctx, {
            "name": name, "bank_name": "Test Bank",
            "account_last4": "1234", "gl_account_code": code})

    def make_expense(self, amount=50000, tax=0, account="6000",
                     expense_date="2027-01-10", submit=True, ctx=None):
        return self.fin.create_expense(ctx or self.ctx, {
            "payee": "Landlord", "account_id": self.acct(account),
            "amount_cents": amount, "tax_cents": tax,
            "expense_date": expense_date, "description": "Rent",
            "submit": submit})

    def make_bill(self, amount=80000, tax=0, bill_no="BILL1",
                  issue="2027-01-03", due="2027-02-02", status="open",
                  supplier=None, account="1200", **extra):
        body = {
            "supplier_id": (supplier or self.supplier)["id"],
            "bill_no": bill_no, "issue_date": issue, "due_date": due,
            "status": status,
            "lines": [{"account_id": self.acct(account),
                       "description": "Stock", "amount_cents": amount,
                       "tax_cents": tax}],
        }
        body.update(extra)
        return self.fin.create_bill(self.ctx, body)

    def sales_order(self, qty=1, price=None):
        self.app.receive_stock(self.ctx, {
            "product_id": self.product["id"],
            "warehouse_id": self.warehouse["id"], "qty": qty + 5,
            "lot": "LOT%d" % qty})
        line = {"product_id": self.product["id"], "qty": qty}
        if price is not None:
            line["unit_price_cents"] = price
        return self.app.create_sales_order(self.ctx, {
            "customer_id": self.customer["id"],
            "warehouse_id": self.warehouse["id"], "lines": [line]})

    def assertApi(self, status, fn, *args, **kwargs):
        with self.assertRaises(ApiError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)

    # ---------- chart and journals ----------
    def test_seed_chart_is_idempotent_and_typed(self):
        result = self.fin.seed_accounts(self.ctx)
        self.assertEqual(result, {"created": 0, "total": 38})
        rows = self.fin.list_accounts(self.ctx, {"limit": ["200"]})["items"]
        by_code = {r["code"]: r for r in rows}
        self.assertEqual(by_code["1010"]["subtype"], "bank")
        self.assertEqual(by_code["2000"]["normal_balance"], "credit")
        self.assertEqual(by_code["4200"]["normal_balance"], "debit")
        self.assertTrue(all(r["is_system"] for r in rows))
        income = self.fin.list_accounts(
            self.ctx, {"account_type": ["income"]})["items"]
        self.assertTrue(income)
        self.assertTrue(all(r["account_type"] == "income" for r in income))

    def test_create_account_validation_and_duplicate(self):
        account = self.fin.create_account(self.ctx, {
            "code": "1011", "name": "Second Bank", "account_type": "asset",
            "subtype": "bank"})
        self.assertEqual(account["normal_balance"], "debit")
        self.assertApi(409, self.fin.create_account, self.ctx, {
            "code": "1011", "name": "Copy", "account_type": "asset"})
        self.assertApi(422, self.fin.create_account, self.ctx, {
            "code": "9999", "name": "Bad", "account_type": "thing"})
        updated = self.fin.update_account(
            self.ctx, account["id"],
            {"name": "Reserve Bank", "version": account["version"]})
        self.assertEqual(updated["name"], "Reserve Bank")
        self.assertApi(409, self.fin.update_account, self.ctx,
                       account["id"],
                       {"name": "Stale", "version": account["version"]})

    def test_balanced_journal_and_trial_balance(self):
        journal = self.journal([
            {"account_id": self.acct("1010"), "debit_cents": 110000},
            {"account_id": self.acct("4000"), "credit_cents": 100000},
            {"account_id": self.acct("2100"), "credit_cents": 10000},
        ], memo="Sale")
        self.assertEqual(journal["status"], "posted")
        self.assertTrue(journal["entry_no"].startswith("JE2027"))
        trial = self.fin.trial_balance(self.ctx, {"as_of": ["2027-01-31"]})
        self.assertTrue(trial["balanced"])
        self.assertEqual(trial["total_debit_cents"], 110000)
        self.assertEqual(self.balance("4000"), 100000)
        self.assertEqual(self.balance("2100"), 10000)

    def test_unbalanced_journal_rejected_without_partial_write(self):
        before = self.fin.list_journals(self.ctx)["total"]
        self.assertApi(422, self.journal, [
            {"account_id": self.acct("1010"), "debit_cents": 100},
            {"account_id": self.acct("4000"), "credit_cents": 99},
        ])
        self.assertEqual(self.fin.list_journals(self.ctx)["total"], before)

    def test_journal_line_validation(self):
        self.assertApi(422, self.journal, [
            {"account_id": self.acct("1010"), "debit_cents": 100,
             "credit_cents": 100},
            {"account_id": self.acct("4000"), "credit_cents": 100},
        ])
        self.assertApi(422, self.journal, [
            {"account_id": self.acct("1010"), "debit_cents": 0},
            {"account_id": self.acct("4000"), "credit_cents": 100},
        ])
        self.assertApi(422, self.journal, [
            {"account_id": self.acct("1010"), "debit_cents": 100},
        ])
        self.fin.update_account(self.ctx, self.acct("6900"),
                                {"active": False})
        self.assertApi(409, self.simple_journal, "6900", "1010", 100)
        self.assertApi(404, self.journal, [
            {"account_id": 999999, "debit_cents": 100},
            {"account_id": self.acct("4000"), "credit_cents": 100},
        ])

    def test_draft_edit_post_and_void(self):
        draft = self.journal([
            {"account_id": self.acct("6000"), "debit_cents": 1000},
            {"account_id": self.acct("1010"), "credit_cents": 1000},
        ], post=False)
        edited = self.fin.update_journal(self.ctx, draft["id"], {
            "memo": "Corrected rent",
            "lines": [
                {"account_id": self.acct("6000"), "debit_cents": 1200},
                {"account_id": self.acct("1010"), "credit_cents": 1200},
            ]})
        self.assertEqual(edited["total_debit_cents"], 1200)
        posted = self.fin.post_journal(self.ctx, draft["id"])
        self.assertEqual(posted["status"], "posted")
        self.assertApi(409, self.fin.update_journal, self.ctx,
                       draft["id"], {"memo": "Too late"})
        self.assertApi(409, self.fin.void_journal, self.ctx, draft["id"])
        other = self.journal([
            {"account_id": self.acct("6000"), "debit_cents": 5},
            {"account_id": self.acct("1010"), "credit_cents": 5},
        ], post=False)
        self.assertEqual(
            self.fin.void_journal(self.ctx, other["id"])["status"], "void")
        self.assertEqual(self.balance("6000"), 1200)

    def test_reversal_nets_to_zero_and_cannot_repeat(self):
        journal = self.simple_journal("6000", "1010", 7000)
        reversal = self.fin.reverse_journal(
            self.ctx, journal["id"], {"reversal_date": "2027-01-20"})
        self.assertEqual(reversal["reversal_of_id"], journal["id"])
        self.assertEqual(
            self.fin.get_journal(self.ctx, journal["id"])["status"],
            "reversed")
        self.assertEqual(self.balance("6000"), 0)
        self.assertApi(409, self.fin.reverse_journal, self.ctx,
                       journal["id"], {})
        self.assertApi(409, self.fin.reverse_journal, self.ctx,
                       reversal["id"], {})

    def test_posted_lines_immutable_at_database_level(self):
        journal = self.simple_journal("6000", "1010", 7000)
        conn = self.app.db.connect()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE fin_journal_lines SET debit_cents=1 "
                "WHERE journal_id=?", (journal["id"],))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM fin_journals WHERE id=?",
                         (journal["id"],))

    def test_opening_balances_offset_to_equity(self):
        journal = self.fin.opening_balances(self.ctx, {
            "entry_date": "2027-01-01",
            "lines": [
                {"account_id": self.acct("1010"), "debit_cents": 500000},
                {"account_id": self.acct("1200"), "debit_cents": 200000},
                {"account_id": self.acct("2000"), "credit_cents": 100000},
            ]})
        self.assertEqual(journal["source_type"], "opening_balance")
        self.assertEqual(self.balance("3900"), 600000)
        sheet = self.fin.balance_sheet(self.ctx, {"as_of": ["2027-01-01"]})
        self.assertTrue(sheet["balanced"])
        self.assertEqual(sheet["total_assets_cents"], 700000)

    def test_account_ledger_running_balance(self):
        self.simple_journal("1010", "4000", 10000, "2027-01-02")
        self.simple_journal("6000", "1010", 3000, "2027-01-03")
        self.simple_journal("1010", "4000", 2000, "2027-01-04")
        ledger = self.fin.account_ledger(
            self.ctx, self.acct("1010"), {"from": ["2027-01-03"]})
        self.assertEqual(ledger["opening_net_debit_cents"], 10000)
        self.assertEqual(
            [r["running_balance_cents"] for r in ledger["items"]],
            [7000, 9000])
        page = self.fin.account_ledger(
            self.ctx, self.acct("1010"),
            {"limit": ["1"], "offset": ["1"]})
        self.assertEqual(page["items"][0]["running_balance_cents"], 7000)

    # ---------- periods ----------
    def test_generate_periods_and_overlap(self):
        result = self.fin.generate_periods(self.ctx, {"year": 2027})
        self.assertEqual((result["created"], result["skipped"]), (12, 0))
        again = self.fin.generate_periods(self.ctx, {"year": 2027})
        self.assertEqual((again["created"], again["skipped"]), (0, 12))
        self.assertApi(409, self.fin.create_period, self.ctx, {
            "name": "Overlap", "starts_on": "2027-01-15",
            "ends_on": "2027-02-15"})
        february = next(
            p for p in self.fin.list_periods(
                self.ctx, {"limit": ["50"]})["items"]
            if p["starts_on"] == "2027-02-01")
        self.assertEqual(february["ends_on"], "2027-02-28")

    def test_period_lock_blocks_posting_until_unlocked(self):
        period = self.fin.create_period(self.ctx, {
            "name": "January 2027", "starts_on": "2027-01-01",
            "ends_on": "2027-01-31"})
        draft = self.journal([
            {"account_id": self.acct("6000"), "debit_cents": 100},
            {"account_id": self.acct("1010"), "credit_cents": 100},
        ], post=False)
        self.assertApi(409, self.fin.lock_period, self.ctx, period["id"])
        self.fin.void_journal(self.ctx, draft["id"])
        locked = self.fin.lock_period(self.ctx, period["id"])
        self.assertEqual(locked["status"], "locked")
        self.assertApi(409, self.simple_journal, "6000", "1010", 100,
                       "2027-01-15")
        self.simple_journal("6000", "1010", 100, "2027-02-01")
        self.fin.unlock_period(self.ctx, period["id"])
        self.simple_journal("6000", "1010", 100, "2027-01-15")

    def test_period_close_moves_result_to_retained_earnings(self):
        self.simple_journal("1010", "4000", 100000, "2026-12-10")
        self.simple_journal("6000", "1010", 30000, "2026-12-11")
        period = self.fin.create_period(self.ctx, {
            "name": "December 2026", "starts_on": "2026-12-01",
            "ends_on": "2026-12-31"})
        closed = self.fin.close_period(self.ctx, period["id"], {})
        self.assertEqual(closed["status"], "closed")
        self.assertIsNotNone(closed["closing_journal_id"])
        self.assertEqual(self.balance("4000"), 0)
        self.assertEqual(self.balance("6000"), 0)
        self.assertEqual(self.balance("3100"), 70000)
        self.assertApi(409, self.fin.unlock_period, self.ctx, period["id"])
        self.assertApi(409, self.simple_journal, "6000", "1010", 100,
                       "2026-12-15")
        sheet = self.fin.balance_sheet(self.ctx, {"as_of": ["2026-12-31"]})
        self.assertTrue(sheet["balanced"])

    def test_period_close_with_loss(self):
        self.simple_journal("1010", "4000", 10000, "2026-11-10")
        self.simple_journal("6000", "1010", 25000, "2026-11-11")
        period = self.fin.create_period(self.ctx, {
            "name": "November 2026", "starts_on": "2026-11-01",
            "ends_on": "2026-11-30"})
        self.fin.close_period(self.ctx, period["id"], {})
        self.assertEqual(self.balance("3100"), -15000)

    # ---------- expenses ----------
    def test_expense_approval_accrues_then_payment_settles(self):
        bank = self.make_bank()
        expense = self.make_expense(amount=50000, tax=3750)
        self.assertEqual(expense["status"], "submitted")
        self.assertEqual(self.balance("6000"), 0)
        approved = self.fin.approve_expense(self.ctx, expense["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(self.balance("6000"), 50000)
        self.assertEqual(self.balance("1300"), 3750)
        self.assertEqual(self.balance("2200"), 53750)
        paid = self.fin.pay_expense(self.ctx, expense["id"], {
            "bank_account_id": bank["id"], "payment_date": "2027-01-15"})
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(self.balance("2200"), 0)
        self.assertEqual(self.balance("1010"), -53750)
        self.assertApi(409, self.fin.pay_expense, self.ctx, expense["id"],
                       {})

    def test_expense_segregation_and_rejection(self):
        manager = self.make_ctx("manager")
        expense = self.make_expense(ctx=manager)
        self.assertApi(403, self.fin.approve_expense, manager,
                       expense["id"])
        rejected = self.fin.reject_expense(
            self.ctx, expense["id"], {"reason": "Missing receipt"})
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rejection_reason"], "Missing receipt")
        self.assertApi(409, self.fin.approve_expense, self.ctx,
                       expense["id"])
        draft = self.make_expense(submit=False)
        self.assertApi(409, self.fin.approve_expense, self.ctx, draft["id"])
        self.assertEqual(
            self.fin.submit_expense(self.ctx, draft["id"])["status"],
            "submitted")

    def test_expense_void_paid_reverses_both_journals(self):
        expense = self.make_expense()
        self.fin.approve_expense(self.ctx, expense["id"])
        self.fin.pay_expense(self.ctx, expense["id"],
                             {"payment_date": "2027-01-15"})
        voided = self.fin.void_expense(
            self.ctx, expense["id"], {"reversal_date": "2027-01-20"})
        self.assertEqual(voided["status"], "void")
        self.assertEqual(self.balance("6000"), 0)
        self.assertEqual(self.balance("1000"), 0)
        self.assertEqual(self.balance("2200"), 0)

    def test_expense_tax_rate_and_account_type(self):
        rate = self.fin.create_tax_rate(self.ctx, {
            "code": "VAT75", "name": "Value added tax", "rate_bps": 750,
            "kind": "input"})
        expense = self.fin.create_expense(self.ctx, {
            "payee": "Shop", "account_id": self.acct("6500"),
            "amount_cents": 10000, "tax_rate_id": rate["id"],
            "expense_date": "2027-01-10", "submit": True})
        self.assertEqual(expense["tax_cents"], 750)
        self.assertEqual(expense["total_cents"], 10750)
        self.assertApi(422, self.fin.create_expense, self.ctx, {
            "payee": "Shop", "account_id": self.acct("1010"),
            "amount_cents": 100})

    # ---------- bills and supplier payments ----------
    def test_bill_posts_payable_and_partial_payment(self):
        bank = self.make_bank()
        bill = self.make_bill(amount=80000, tax=6000)
        self.assertEqual(bill["status"], "open")
        self.assertEqual(self.balance("1200"), 80000)
        self.assertEqual(self.balance("1300"), 6000)
        self.assertEqual(self.balance("2000"), 86000)
        partly = self.fin.pay_bill(self.ctx, bill["id"], {
            "amount_cents": 30000, "reference": "PAYB1",
            "bank_account_id": bank["id"], "payment_date": "2027-01-20"})
        self.assertEqual(partly["status"], "partly_paid")
        self.assertEqual(partly["balance_cents"], 56000)
        self.assertApi(409, self.fin.pay_bill, self.ctx, bill["id"], {
            "amount_cents": 56001, "reference": "PAYB2"})
        done = self.fin.pay_bill(self.ctx, bill["id"], {
            "amount_cents": 56000, "reference": "PAYB3",
            "bank_account_id": bank["id"], "payment_date": "2027-01-25"})
        self.assertEqual(done["status"], "paid")
        self.assertEqual(self.balance("2000"), 0)
        self.assertEqual(self.balance("1010"), -86000)

    def test_bill_draft_approve_void_and_duplicate_number(self):
        bill = self.make_bill(status="draft")
        self.assertEqual(self.balance("2000"), 0)
        approved = self.fin.approve_bill(self.ctx, bill["id"])
        self.assertEqual(approved["status"], "open")
        self.assertEqual(self.balance("2000"), 80000)
        voided = self.fin.void_bill(
            self.ctx, bill["id"], {"reversal_date": "2027-01-20"})
        self.assertEqual(voided["status"], "void")
        self.assertEqual(self.balance("2000"), 0)
        self.make_bill(bill_no="DUP1")
        self.assertApi(409, self.make_bill, bill_no="DUP1")
        other_supplier = self.make_bill(
            bill_no="DUP1", supplier=self.supplier2)
        self.assertEqual(other_supplier["bill_no"], "DUP1")

    def test_bill_line_tax_rate_rounding(self):
        rate = self.fin.create_tax_rate(self.ctx, {
            "code": "VAT75", "name": "Value added tax", "rate_bps": 750,
            "kind": "both"})
        bill = self.fin.create_bill(self.ctx, {
            "supplier_id": self.supplier["id"], "bill_no": "TAX1",
            "issue_date": "2027-01-03", "due_date": "2027-02-02",
            "lines": [
                {"account_id": self.acct("1200"), "description": "A",
                 "amount_cents": 3333, "tax_rate_id": rate["id"]},
                {"account_id": self.acct("6500"), "description": "B",
                 "amount_cents": 3333, "tax_rate_id": rate["id"]},
            ]})
        self.assertEqual(bill["subtotal_cents"], 6666)
        self.assertEqual(bill["tax_cents"], 500)
        trial = self.fin.trial_balance(self.ctx, {"as_of": ["2027-01-31"]})
        self.assertTrue(trial["balanced"])

    def test_supplier_payment_allocates_across_bills_with_advance(self):
        bank = self.make_bank()
        first = self.make_bill(amount=40000, bill_no="A1")
        second = self.make_bill(amount=30000, bill_no="A2")
        payment = self.fin.create_supplier_payment(self.ctx, {
            "supplier_id": self.supplier["id"],
            "bank_account_id": bank["id"], "amount_cents": 90000,
            "reference": "MULTI1", "payment_date": "2027-01-20",
            "allocations": [
                {"bill_id": first["id"], "amount_cents": 40000},
                {"bill_id": second["id"], "amount_cents": 20000},
            ]})
        self.assertEqual(payment["allocated_cents"], 60000)
        self.assertEqual(payment["unallocated_cents"], 30000)
        self.assertEqual(self.balance("1600"), 30000)
        self.assertEqual(self.fin.get_bill(self.ctx, first["id"])["status"],
                         "paid")
        allocated = self.fin.allocate_supplier_payment(
            self.ctx, payment["id"],
            {"bill_id": second["id"], "amount_cents": 10000,
             "allocation_date": "2027-01-22"})
        self.assertEqual(allocated["unallocated_cents"], 20000)
        self.assertEqual(
            self.fin.get_bill(self.ctx, second["id"])["status"], "paid")
        self.assertEqual(self.balance("1600"), 20000)
        self.assertEqual(self.balance("2000"), 0)

    def test_supplier_payment_validation_and_void(self):
        bill = self.make_bill(amount=40000)
        other = self.make_bill(amount=10000, bill_no="OTHER",
                               supplier=self.supplier2)
        self.assertApi(422, self.fin.create_supplier_payment, self.ctx, {
            "supplier_id": self.supplier["id"], "amount_cents": 10000,
            "reference": "WRONG1",
            "allocations": [{"bill_id": other["id"],
                             "amount_cents": 10000}]})
        payment = self.fin.create_supplier_payment(self.ctx, {
            "supplier_id": self.supplier["id"], "amount_cents": 40000,
            "reference": "VOID1", "payment_date": "2027-01-20",
            "allocations": [{"bill_id": bill["id"],
                             "amount_cents": 40000}]})
        self.assertApi(409, self.fin.create_supplier_payment, self.ctx, {
            "supplier_id": self.supplier["id"], "amount_cents": 100,
            "reference": "VOID1", "allocations": []})
        voided = self.fin.void_supplier_payment(
            self.ctx, payment["id"], {"reversal_date": "2027-01-25"})
        self.assertEqual(voided["status"], "void")
        restored = self.fin.get_bill(self.ctx, bill["id"])
        self.assertEqual((restored["status"], restored["paid_cents"]),
                         ("open", 0))
        self.assertEqual(self.balance("2000"), 50000)

    def test_foreign_bill_payment_books_exchange_gain(self):
        self.fin.create_currency_rate(self.ctx, {
            "from_currency": "USD", "to_currency": "NGN",
            "rate_micro": 1500000000, "effective_date": "2027-01-01"})
        bill = self.make_bill(amount=10000, bill_no="USD1",
                              currency="USD")
        self.assertEqual(bill["base_total_cents"], 15000000)
        self.assertEqual(self.balance("2000"), 15000000)
        self.fin.pay_bill(self.ctx, bill["id"], {
            "amount_cents": 10000, "reference": "USDPAY1",
            "payment_date": "2027-01-20",
            "exchange_rate_micro": 1400000000})
        self.assertEqual(self.balance("2000"), 0)
        self.assertEqual(self.balance("1000"), -14000000)
        self.assertEqual(self.balance("4300"), 1000000)
        trial = self.fin.trial_balance(self.ctx, {"as_of": ["2027-01-31"]})
        self.assertTrue(trial["balanced"])

    # ---------- credit notes and order posting ----------
    def test_credit_note_issue_apply_and_ageing(self):
        order = self.sales_order(qty=2)
        self.assertEqual(order["total_cents"], 22000)
        credit = self.fin.create_credit_note(self.ctx, {
            "customer_id": self.customer["id"],
            "sales_order_id": order["id"], "amount_cents": 5000,
            "tax_cents": 500, "issue_date": "2027-01-10",
            "reason": "Damaged goods"})
        issued = self.fin.issue_credit_note(self.ctx, credit["id"])
        self.assertEqual(issued["status"], "issued")
        self.assertEqual(self.balance("4200"), 5000)
        self.assertEqual(self.balance("1100"), -5500)
        self.assertApi(409, self.fin.apply_credit_note, self.ctx,
                       credit["id"], {"sales_order_id": order["id"],
                                      "amount_cents": 5501})
        applied = self.fin.apply_credit_note(self.ctx, credit["id"], {
            "sales_order_id": order["id"], "amount_cents": 5500})
        self.assertEqual(applied["status"], "applied")
        aged = self.fin.aged_receivables(self.ctx)
        self.assertEqual(aged["total_cents"], 16500)
        self.assertEqual(aged["items"][0]["credit_cents"], 5500)

    def test_credit_note_unapply_and_void(self):
        order = self.sales_order(qty=1)
        credit = self.fin.create_credit_note(self.ctx, {
            "customer_id": self.customer["id"], "amount_cents": 2000,
            "tax_cents": 200, "issue_date": "2027-01-10",
            "reason": "Goodwill"})
        self.fin.issue_credit_note(self.ctx, credit["id"])
        applied = self.fin.apply_credit_note(self.ctx, credit["id"], {
            "sales_order_id": order["id"], "amount_cents": 1000})
        application_id = applied["applications"][0]["id"]
        self.assertApi(409, self.fin.void_credit_note, self.ctx,
                       credit["id"], {})
        unapplied = self.fin.unapply_credit_note(self.ctx, credit["id"], {
            "application_id": application_id})
        self.assertEqual(unapplied["status"], "issued")
        voided = self.fin.void_credit_note(
            self.ctx, credit["id"], {"reversal_date": "2027-01-20"})
        self.assertEqual(voided["status"], "void")
        self.assertEqual(self.balance("4200"), 0)
        self.assertEqual(self.balance("1100"), 0)

    def test_post_sales_order_and_customer_receipt(self):
        bank = self.make_bank()
        order = self.sales_order(qty=1)
        journal = self.fin.post_sales_order(
            self.ctx, order["id"], {"entry_date": "2027-01-05"})
        self.assertEqual(journal["total_debit_cents"], 11000)
        self.assertEqual(self.balance("1100"), 11000)
        self.assertEqual(self.balance("4000"), 10000)
        self.assertEqual(self.balance("2100"), 1000)
        self.assertApi(409, self.fin.post_sales_order, self.ctx,
                       order["id"], {})
        receipt = self.fin.customer_receipt(self.ctx, order["id"], {
            "amount_cents": 6000, "reference": "RCPT1",
            "bank_account_id": bank["id"], "receipt_date": "2027-01-12"})
        self.assertEqual(receipt["paid_cents"], 6000)
        self.assertEqual(receipt["balance_cents"], 5000)
        self.assertEqual(self.balance("1100"), 5000)
        self.assertEqual(self.balance("1010"), 6000)
        self.assertApi(409, self.fin.customer_receipt, self.ctx,
                       order["id"], {"amount_cents": 5001,
                                     "reference": "RCPT2"})

    def test_post_purchase_order_and_bill_double_count_guard(self):
        order = self.app.create_purchase_order(self.ctx, {
            "supplier_id": self.supplier["id"],
            "warehouse_id": self.warehouse["id"],
            "lines": [{"product_id": self.product["id"], "qty": 10,
                       "unit_cost_cents": 400}]})
        self.assertApi(409, self.fin.post_purchase_order, self.ctx,
                       order["id"], {})
        line = order["lines"][0]
        self.app.receive_purchase_order(self.ctx, order["id"], {
            "lines": [{"line_id": line["id"], "qty": 10, "lot": "PO1"}]})
        journal = self.fin.post_purchase_order(
            self.ctx, order["id"], {"entry_date": "2027-01-06"})
        self.assertEqual(journal["total_debit_cents"], 4400)
        self.assertEqual(self.balance("1200"), 4000)
        self.assertEqual(self.balance("2000"), 4400)
        self.assertApi(409, self.make_bill, bill_no="POLINK",
                       purchase_order_id=order["id"])

    # ---------- bank reconciliation ----------
    def test_bank_account_and_import_dedupe(self):
        bank = self.make_bank()
        self.assertApi(409, self.make_bank, name="Another Bank")
        result = self.fin.import_bank_transactions(self.ctx, bank["id"], {
            "transactions": [
                {"txn_date": "2027-01-05", "description": "Sale receipt",
                 "reference": "R1", "amount_cents": 110000},
                {"txn_date": "2027-01-06", "description": "Rent",
                 "reference": "R2", "amount_cents": -50000},
                {"txn_date": "2027-01-05", "description": "Sale receipt",
                 "reference": "R1", "amount_cents": 110000},
            ]})
        self.assertEqual((result["created"], result["skipped"]), (2, 1))
        again = self.fin.import_bank_transactions(self.ctx, bank["id"], {
            "transactions": [
                {"txn_date": "2027-01-05", "description": "Sale receipt",
                 "reference": "R1", "amount_cents": 110000}]})
        self.assertEqual((again["created"], again["skipped"]), (0, 1))
        listed = self.fin.list_bank_transactions(
            self.ctx, bank["id"], {"status": ["unreconciled"]})
        self.assertEqual(listed["total"], 2)

    def test_bank_match_suggestions_match_and_unmatch(self):
        bank = self.make_bank()
        self.journal([
            {"account_id": self.acct("1010"), "debit_cents": 110000,
             "memo": "R1"},
            {"account_id": self.acct("4000"), "credit_cents": 110000},
        ], entry_date="2027-01-05", memo="Sale R1")
        txn = self.fin.create_bank_transaction(self.ctx, bank["id"], {
            "txn_date": "2027-01-06", "description": "Sale receipt",
            "reference": "R1", "amount_cents": 110000})
        suggestions = self.fin.bank_match_suggestions(self.ctx, txn["id"])
        self.assertEqual(len(suggestions["items"]), 1)
        self.assertGreater(suggestions["items"][0]["score"], 90)
        line_id = suggestions["items"][0]["id"]
        matched = self.fin.match_bank_transaction(
            self.ctx, txn["id"], {"journal_line_id": line_id})
        self.assertEqual(matched["status"], "matched")
        self.assertEqual(
            self.fin.bank_match_suggestions(self.ctx, txn["id"])["items"],
            [])
        unmatched = self.fin.unmatch_bank_transaction(self.ctx, txn["id"])
        self.assertEqual(unmatched["status"], "unreconciled")
        wrong = self.fin.create_bank_transaction(self.ctx, bank["id"], {
            "txn_date": "2027-01-06", "description": "Other",
            "reference": "R9", "amount_cents": 999})
        self.assertApi(409, self.fin.match_bank_transaction, self.ctx,
                       wrong["id"], {"journal_line_id": line_id})

    def test_auto_match_only_when_unique(self):
        bank = self.make_bank()
        self.simple_journal("1010", "4000", 10000, "2027-01-05")
        self.simple_journal("1010", "4100", 10000, "2027-01-05")
        self.simple_journal("1010", "4000", 7000, "2027-01-05")
        self.fin.import_bank_transactions(self.ctx, bank["id"], {
            "transactions": [
                {"txn_date": "2027-01-05", "description": "Ambiguous",
                 "reference": "A1", "amount_cents": 10000},
                {"txn_date": "2027-01-05", "description": "Unique",
                 "reference": "A2", "amount_cents": 7000},
                {"txn_date": "2027-01-05", "description": "Missing",
                 "reference": "A3", "amount_cents": 1234},
            ]})
        result = self.fin.auto_match_bank(self.ctx, bank["id"], {})
        self.assertEqual(result, {"bank_account_id": bank["id"],
                                  "matched": 1, "ambiguous": 1,
                                  "unmatched": 1})

    def test_categorise_bank_transaction_posts_journal(self):
        bank = self.make_bank()
        txn = self.fin.create_bank_transaction(self.ctx, bank["id"], {
            "txn_date": "2027-01-07", "description": "Bank fee",
            "reference": "FEE1", "amount_cents": -2500})
        done = self.fin.categorise_bank_transaction(self.ctx, txn["id"], {
            "account_id": self.acct("6700")})
        self.assertEqual(done["status"], "reconciled")
        self.assertEqual(self.balance("6700"), 2500)
        self.assertEqual(self.balance("1010"), -2500)
        self.assertApi(409, self.fin.unmatch_bank_transaction, self.ctx,
                       txn["id"])
        income_txn = self.fin.create_bank_transaction(
            self.ctx, bank["id"], {
                "txn_date": "2027-01-08", "description": "Interest",
                "reference": "INT1", "amount_cents": 900})
        self.fin.categorise_bank_transaction(self.ctx, income_txn["id"], {
            "account_id": self.acct("4100")})
        self.assertEqual(self.balance("4100"), 900)

    def test_recon_rules_suggest_and_auto_post(self):
        bank = self.make_bank()
        self.fin.create_recon_rule(self.ctx, {
            "name": "Rent rule", "pattern": "rent",
            "account_id": self.acct("6000"), "priority": 10})
        self.fin.create_recon_rule(self.ctx, {
            "name": "Fee rule", "pattern": "bank fee",
            "account_id": self.acct("6700"), "priority": 20,
            "auto_post": True, "amount_sign": "negative"})
        self.fin.import_bank_transactions(self.ctx, bank["id"], {
            "transactions": [
                {"txn_date": "2027-01-07", "description": "Monthly rent",
                 "reference": "X1", "amount_cents": -50000},
                {"txn_date": "2027-01-07", "description": "Bank fee",
                 "reference": "X2", "amount_cents": -1000},
                {"txn_date": "2027-01-07", "description": "Mystery",
                 "reference": "X3", "amount_cents": -777},
            ]})
        result = self.fin.apply_recon_rules(self.ctx, bank["id"])
        self.assertEqual(result, {"bank_account_id": bank["id"],
                                  "suggested": 1, "posted": 1,
                                  "unmatched": 1})
        rows = self.fin.list_bank_transactions(
            self.ctx, bank["id"], {"limit": ["50"]})["items"]
        rent = next(r for r in rows if r["reference"] == "X1")
        fee = next(r for r in rows if r["reference"] == "X2")
        self.assertEqual(rent["suggested_account_id"], self.acct("6000"))
        self.assertEqual(rent["status"], "unreconciled")
        self.assertEqual(fee["status"], "reconciled")
        self.assertEqual(self.balance("6700"), 1000)

    def test_bank_reconciliation_summary(self):
        bank = self.fin.create_bank_account(self.ctx, {
            "name": "Main Bank", "gl_account_code": "1010",
            "opening_balance_cents": 100000})
        self.simple_journal("1010", "4000", 50000, "2027-01-05")
        self.fin.import_bank_transactions(self.ctx, bank["id"], {
            "transactions": [
                {"txn_date": "2027-01-05", "description": "Receipt",
                 "reference": "S1", "amount_cents": 50000},
                {"txn_date": "2027-01-06", "description": "Fee",
                 "reference": "S2", "amount_cents": -2000},
            ]})
        self.fin.auto_match_bank(self.ctx, bank["id"], {})
        summary = self.fin.bank_reconciliation(
            self.ctx, bank["id"], {"as_of": ["2027-01-31"]})
        self.assertEqual(summary["book_balance_cents"], 50000)
        self.assertEqual(summary["statement_balance_cents"], 148000)
        self.assertEqual(summary["cleared_balance_cents"], 150000)
        self.assertEqual(summary["unreconciled_count"], 1)
        self.assertEqual(summary["unreconciled_out_cents"], -2000)
        txn = self.fin.list_bank_transactions(
            self.ctx, bank["id"], {"status": ["unreconciled"]})["items"][0]
        self.fin.ignore_bank_transaction(self.ctx, txn["id"])
        summary = self.fin.bank_reconciliation(
            self.ctx, bank["id"], {"as_of": ["2027-01-31"]})
        self.assertEqual(summary["unreconciled_count"], 0)
        self.fin.restore_bank_transaction(self.ctx, txn["id"])

    # ---------- tax, budgets, currency ----------
    def test_tax_summary_combines_documents(self):
        today = date.today()
        month_start = today.replace(day=1).isoformat()
        month_end = today.isoformat()
        self.sales_order(qty=1)
        self.make_bill(amount=5000, tax=500, bill_no="TAXSUM1",
                       issue=month_start, due=month_end)
        expense = self.make_expense(amount=2000, tax=200,
                                    expense_date=month_start)
        self.fin.approve_expense(self.ctx, expense["id"])
        credit = self.fin.create_credit_note(self.ctx, {
            "customer_id": self.customer["id"], "amount_cents": 1000,
            "tax_cents": 100, "issue_date": month_start,
            "reason": "Return"})
        self.fin.issue_credit_note(self.ctx, credit["id"])
        summary = self.fin.tax_summary(
            self.ctx, {"from": [month_start], "to": [month_end]})
        self.assertEqual(summary["output_tax_cents"], 900)
        self.assertEqual(summary["input_tax_cents"], 700)
        self.assertEqual(summary["net_payable_cents"], 200)
        self.assertEqual(summary["sales_net_cents"], 9000)
        self.assertEqual(summary["purchases_net_cents"], 7000)

    def test_tax_period_file_and_pay(self):
        self.sales_order(qty=1)
        today = date.today()
        start = today.replace(day=1).isoformat()
        self.make_bill(amount=3000, tax=300, bill_no="TAXPER1",
                       issue=start, due=today.isoformat())
        period = self.fin.create_tax_period(self.ctx, {
            "name": "Current month", "starts_on": start,
            "ends_on": today.isoformat()})
        self.assertApi(409, self.fin.pay_tax_period, self.ctx,
                       period["id"], {})
        filed = self.fin.file_tax_period(self.ctx, period["id"], {
            "filing_reference": "FILE1"})
        self.assertEqual(filed["status"], "filed")
        self.assertEqual(filed["net_payable_cents"], 700)
        self.assertApi(409, self.fin.file_tax_period, self.ctx,
                       period["id"], {})
        paid = self.fin.pay_tax_period(self.ctx, period["id"], {
            "payment_date": today.isoformat()})
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(self.balance("1010"), -700)

    def test_tax_period_refund_cannot_be_paid(self):
        period = self.fin.create_tax_period(self.ctx, {
            "name": "Quiet month", "starts_on": "2027-03-01",
            "ends_on": "2027-03-31"})
        self.make_bill(amount=5000, tax=500, bill_no="REFUND1",
                       issue="2027-03-05", due="2027-04-04")
        filed = self.fin.file_tax_period(self.ctx, period["id"], {})
        self.assertEqual(filed["net_payable_cents"], -500)
        self.assertEqual(filed["summary"]["refund_due_cents"], 500)
        self.assertApi(409, self.fin.pay_tax_period, self.ctx,
                       period["id"], {})

    def test_budget_variance_for_income_and_expense(self):
        self.simple_journal("1010", "4000", 120000, "2027-01-10")
        self.simple_journal("6000", "1010", 45000, "2027-01-11")
        budget = self.fin.create_budget(self.ctx, {
            "name": "First quarter 2027", "starts_on": "2027-01-01",
            "ends_on": "2027-03-31",
            "lines": [
                {"account_id": self.acct("4000"),
                 "period_label": "2027-01", "amount_cents": 100000},
                {"account_id": self.acct("6000"),
                 "period_label": "2027-01", "amount_cents": 50000},
            ]})
        lines = {l["account_code"]: l for l in budget["lines"]}
        self.assertEqual(lines["4000"]["actual_cents"], 120000)
        self.assertEqual(lines["4000"]["variance_cents"], 20000)
        self.assertEqual(lines["6000"]["variance_cents"], 5000)
        self.assertEqual(lines["6000"]["used_bps"], 9000)
        manager = self.make_ctx("manager")
        self.assertApi(403, self.fin.approve_budget, manager, budget["id"])
        approved = self.fin.approve_budget(self.ctx, budget["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertApi(422, self.fin.create_budget, self.ctx, {
            "name": "Bad budget", "starts_on": "2027-01-01",
            "ends_on": "2027-01-31",
            "lines": [{"account_id": self.acct("1010"),
                       "period_label": "2027-01", "amount_cents": 100}]})

    def test_currency_conversion_direct_inverse_and_missing(self):
        self.fin.create_currency_rate(self.ctx, {
            "from_currency": "USD", "to_currency": "NGN",
            "rate_micro": 1250000000, "effective_date": "2027-01-01"})
        direct = self.fin.convert_currency(self.ctx, {
            "amount_cents": 10000, "from_currency": "USD",
            "to_currency": "NGN", "date": "2027-01-15"})
        self.assertEqual(direct["converted_cents"], 12500000)
        inverse = self.fin.convert_currency(self.ctx, {
            "amount_cents": 12500000, "from_currency": "NGN",
            "to_currency": "USD", "date": "2027-01-15"})
        self.assertEqual(inverse["converted_cents"], 10000)
        same = self.fin.convert_currency(self.ctx, {
            "amount_cents": 500, "from_currency": "NGN",
            "to_currency": "NGN"})
        self.assertEqual(same["converted_cents"], 500)
        self.assertApi(422, self.fin.convert_currency, self.ctx, {
            "amount_cents": 500, "from_currency": "EUR",
            "to_currency": "NGN", "date": "2027-01-15"})
        self.assertApi(422, self.fin.convert_currency, self.ctx, {
            "amount_cents": 500, "from_currency": "USD",
            "to_currency": "NGN", "date": "2026-12-31"})

    def test_foreign_expense_uses_stored_rate(self):
        self.fin.create_currency_rate(self.ctx, {
            "from_currency": "USD", "to_currency": "NGN",
            "rate_micro": 1000000000, "effective_date": "2027-01-01"})
        expense = self.fin.create_expense(self.ctx, {
            "payee": "Software vendor", "account_id": self.acct("6600"),
            "amount_cents": 5000, "currency": "USD",
            "expense_date": "2027-01-10", "submit": True})
        self.assertEqual(expense["base_total_cents"], 5000000)
        self.fin.approve_expense(self.ctx, expense["id"])
        self.assertEqual(self.balance("6600"), 5000000)

    # ---------- reports and ageing ----------
    def test_profit_loss_balance_sheet_and_cashflow(self):
        self.fin.opening_balances(self.ctx, {
            "entry_date": "2026-12-31",
            "lines": [{"account_id": self.acct("1010"),
                       "debit_cents": 100000}]})
        self.journal([
            {"account_id": self.acct("1010"), "debit_cents": 110000},
            {"account_id": self.acct("4000"), "credit_cents": 100000},
            {"account_id": self.acct("2100"), "credit_cents": 10000},
        ], entry_date="2027-01-05", memo="Sale")
        self.simple_journal("5000", "1200", 40000, "2027-01-06")
        self.simple_journal("6000", "1010", 20000, "2027-01-07")
        self.simple_journal("1500", "1010", 30000, "2027-01-08")
        self.simple_journal("1010", "2500", 50000, "2027-01-09")
        report = self.fin.profit_loss(
            self.ctx, {"from": ["2027-01-01"], "to": ["2027-01-31"]})
        self.assertEqual(report["revenue_cents"], 100000)
        self.assertEqual(report["gross_profit_cents"], 60000)
        self.assertEqual(report["net_profit_cents"], 40000)
        self.assertEqual(report["net_margin_bps"], 4000)
        sheet = self.fin.balance_sheet(self.ctx, {"as_of": ["2027-01-31"]})
        self.assertTrue(sheet["balanced"])
        self.assertEqual(sheet["current_earnings_cents"], 40000)
        flow = self.fin.cashflow(
            self.ctx, {"from": ["2027-01-01"], "to": ["2027-01-31"]})
        self.assertEqual(flow["opening_cash_cents"], 100000)
        self.assertEqual(flow["categories"]["operating"]["net_cents"],
                         90000)
        self.assertEqual(flow["categories"]["investing"]["net_cents"],
                         -30000)
        self.assertEqual(flow["categories"]["financing"]["net_cents"],
                         50000)
        self.assertEqual(flow["closing_cash_cents"], 210000)
        self.assertEqual(self.balance("1010"), 210000)

    def test_aged_payables_bills_and_received_orders(self):
        self.make_bill(amount=40000, bill_no="OLD1", issue="2026-10-01",
                       due="2026-10-31")
        self.make_bill(amount=20000, bill_no="NEW1", issue="2027-01-20",
                       due="2027-02-19")
        order = self.app.create_purchase_order(self.ctx, {
            "supplier_id": self.supplier["id"],
            "warehouse_id": self.warehouse["id"],
            "lines": [{"product_id": self.product["id"], "qty": 10,
                       "unit_cost_cents": 400}]})
        aged = self.fin.aged_payables(self.ctx, {"as_of": ["2027-01-31"]})
        self.assertEqual(aged["total_cents"], 60000)
        line = order["lines"][0]
        self.app.receive_purchase_order(self.ctx, order["id"], {
            "lines": [{"line_id": line["id"], "qty": 10, "lot": "AGE1"}]})
        aged = self.fin.aged_payables(self.ctx, {"as_of": ["2027-01-31"]})
        sources = {(i["source"], i["id"]) for i in aged["items"]}
        self.assertIn(("purchase_order", order["id"]), sources)
        self.assertEqual(aged["total_cents"], 64400)
        self.assertEqual(aged["buckets"]["over_90"], 40000)
        self.assertEqual(aged["buckets"]["not_due"], 20000)
        self.assertEqual(aged["buckets"]["days_1_30"], 4400)
        self.make_bill(amount=4400, bill_no="LINKED1",
                       issue="2027-01-21", due="2027-02-20",
                       purchase_order_id=order["id"])
        aged = self.fin.aged_payables(self.ctx, {"as_of": ["2027-01-31"]})
        sources = {(i["source"], i["id"]) for i in aged["items"]}
        self.assertNotIn(("purchase_order", order["id"]), sources)
        self.assertEqual(aged["total_cents"], 64400)

    def test_aged_receivables_buckets(self):
        recent = self.sales_order(qty=1)
        old = self.sales_order(qty=2)
        self.app.db.connect().execute(
            "UPDATE sales_orders SET created_at='2026-09-01 09:00:00' "
            "WHERE id=?", (old["id"],))
        aged = self.fin.aged_receivables(
            self.ctx, {"as_of": ["2027-01-31"]})
        self.assertEqual(aged["total_cents"], 33000)
        self.assertEqual(aged["buckets"]["over_90"], 22000)
        self.assertEqual(aged["buckets"]["days_1_30"], 11000)
        self.assertEqual(aged["items"][0]["id"], old["id"])
        self.assertEqual(aged["items"][1]["id"], recent["id"])

    def test_general_ledger_filters(self):
        self.simple_journal("1010", "4000", 10000, "2027-01-05")
        self.simple_journal("6000", "1010", 3000, "2027-02-05")
        january = self.fin.general_ledger(self.ctx, {
            "from": ["2027-01-01"], "to": ["2027-01-31"]})
        self.assertEqual(january["total"], 2)
        bank_lines = self.fin.general_ledger(self.ctx, {
            "account_id": [str(self.acct("1010"))]})
        self.assertEqual(bank_lines["total"], 2)
        self.assertTrue(all(
            r["account_code"] == "1010" for r in bank_lines["items"]))

    def test_dashboard_summarises_finance_state(self):
        bank = self.make_bank()
        self.simple_journal(
            "1010", "4000", 80000, date.today().isoformat())
        self.make_bill(amount=30000, bill_no="DASH1",
                       issue=date.today().isoformat(),
                       due=date.today().isoformat())
        self.make_expense(expense_date=date.today().isoformat())
        self.fin.create_bank_transaction(self.ctx, bank["id"], {
            "txn_date": date.today().isoformat(),
            "description": "Unknown", "reference": "D1",
            "amount_cents": -100})
        dash = self.fin.dashboard(self.ctx)
        self.assertEqual(dash["bank_cents"], 80000)
        self.assertEqual(dash["month"]["revenue_cents"], 80000)
        self.assertEqual(dash["open_bills"]["count"], 1)
        self.assertEqual(dash["pending_expenses"]["count"], 1)
        self.assertEqual(dash["unreconciled_bank"]["count"], 1)
        self.assertTrue(dash["chart_seeded"])

    # ---------- isolation, roles and routing ----------
    def test_tenant_isolation(self):
        journal = self.simple_journal("1010", "4000", 10000)
        bill = self.make_bill()
        other_ctx = register(self.app, "other@example.com", "Other Org")
        self.assertEqual(
            self.fin.list_accounts(other_ctx)["total"], 0)
        self.assertEqual(self.fin.list_journals(other_ctx)["total"], 0)
        self.assertApi(404, self.fin.get_journal, other_ctx, journal["id"])
        self.assertApi(404, self.fin.get_bill, other_ctx, bill["id"])
        self.assertApi(404, self.fin.account_ledger, other_ctx,
                       self.acct("1010"))
        self.assertApi(404, self.fin.create_expense, other_ctx, {
            "payee": "X", "account_id": self.acct("6000"),
            "amount_cents": 100})

    def test_role_and_scope_rules(self):
        viewer = self.make_ctx("viewer")
        staff = self.make_ctx("staff")
        manager = self.make_ctx("manager")
        self.assertEqual(self.fin.list_accounts(viewer)["total"], 38)
        self.assertApi(403, self.fin.create_account, viewer, {
            "code": "1011", "name": "Bank", "account_type": "asset"})
        self.assertApi(403, self.fin.seed_accounts, staff)
        draft = self.journal([
            {"account_id": self.acct("6000"), "debit_cents": 100},
            {"account_id": self.acct("1010"), "credit_cents": 100},
        ], post=False, ctx=staff)
        self.assertApi(403, self.fin.post_journal, staff, draft["id"])
        self.fin.post_journal(manager, draft["id"])
        expense = self.make_expense(ctx=staff)
        self.assertApi(403, self.fin.approve_expense, staff, expense["id"])
        read_only = self.make_ctx("owner", scopes=["read"])
        self.assertApi(403, self.fin.create_expense, read_only, {
            "payee": "X", "account_id": self.acct("6000"),
            "amount_cents": 100})
        period = self.fin.create_period(manager, {
            "name": "March 2027", "starts_on": "2027-03-01",
            "ends_on": "2027-03-31"})
        self.assertApi(403, self.fin.lock_period, manager, period["id"])

    def test_handle_routing_and_unmatched(self):
        status, data = self.fin.handle(
            self.ctx, "GET", "/api/finance/dashboard", {}, None)
        self.assertEqual(status, 200)
        self.assertIn("cash_and_bank_cents", data)
        status, created = self.fin.handle(
            self.ctx, "POST", "/api/finance/journals", {}, {
                "entry_date": "2027-01-05", "memo": "Routed",
                "post": True,
                "lines": [
                    {"account_id": self.acct("1010"),
                     "debit_cents": 5000},
                    {"account_id": self.acct("4000"),
                     "credit_cents": 5000},
                ]})
        self.assertEqual(status, 201)
        status, fetched = self.fin.handle(
            self.ctx, "GET",
            "/api/finance/journals/%d" % created["id"], {}, None)
        self.assertEqual(fetched["memo"], "Routed")
        status, trial = self.fin.handle(
            self.ctx, "GET", "/api/finance/reports/trial_balance",
            {"as_of": ["2027-01-31"]}, None)
        self.assertTrue(trial["balanced"])
        self.assertIsNone(self.fin.handle(
            self.ctx, "GET", "/api/products", {}, None))
        self.assertIsNone(self.fin.handle(
            self.ctx, "GET", "/api/finance/unknown", {}, None))
        self.assertIsNone(self.fin.handle(
            self.ctx, "DELETE", "/api/finance/accounts", {}, None))
        self.assertIsNone(self.fin.handle(
            self.ctx, "GET", "/api/financial/accounts", {}, None))

    def test_handle_expense_and_bank_routes(self):
        status, expense = self.fin.handle(
            self.ctx, "POST", "/api/finance/expenses", {}, {
                "payee": "Landlord", "account_id": self.acct("6000"),
                "amount_cents": 10000, "expense_date": "2027-01-10",
                "submit": True})
        self.assertEqual(status, 201)
        status, approved = self.fin.handle(
            self.ctx, "POST",
            "/api/finance/expenses/%d/approve" % expense["id"], {}, {})
        self.assertEqual(approved["status"], "approved")
        status, bank = self.fin.handle(
            self.ctx, "POST", "/api/finance/bank_accounts", {},
            {"name": "Main Bank", "gl_account_code": "1010"})
        self.assertEqual(status, 201)
        status, imported = self.fin.handle(
            self.ctx, "POST",
            "/api/finance/bank_accounts/%d/import" % bank["id"], {}, {
                "transactions": [{
                    "txn_date": "2027-01-12", "description": "Rent",
                    "reference": "RENT1", "amount_cents": -10000}]})
        self.assertEqual(imported["created"], 1)
        status, summary = self.fin.handle(
            self.ctx, "GET",
            "/api/finance/bank_accounts/%d/reconciliation" % bank["id"],
            {"as_of": ["2027-01-31"]}, None)
        self.assertEqual(summary["unreconciled_count"], 1)

    def test_audit_trail_records_finance_actions(self):
        expense = self.make_expense()
        self.fin.approve_expense(self.ctx, expense["id"])
        self.simple_journal("1010", "4000", 1000)
        actions = [r["action"] for r in self.app.db.query(
            "SELECT action FROM audit_log WHERE org_id=? "
            "AND action LIKE 'finance.%' ORDER BY id",
            (self.ctx["org_id"],))]
        self.assertIn("finance.accounts_seeded", actions)
        self.assertIn("finance.expense_created", actions)
        self.assertIn("finance.expense_approve", actions)
        self.assertIn("finance.journal_posted", actions)

    def test_schema_is_idempotent(self):
        self.app.db.connect().executescript(SCHEMA)
        self.app.db.connect().executescript(SCHEMA)
        self.assertEqual(self.fin.list_accounts(self.ctx)["total"], 38)


if __name__ == "__main__":
    unittest.main()
