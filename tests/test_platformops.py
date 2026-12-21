import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stockvault.app import App, ApiError
from stockvault.platformops import PlatformOpsService, SCHEMA


def stamp(days=0, hours=0):
    moment = datetime.now(timezone.utc) + timedelta(days=days, hours=hours)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


class PlatformOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "test.db"))
        self.svc = PlatformOpsService(self.app)
        status, data, self.token = self.app.handle(
            "POST", "/api/register", {},
            {"org_name": "Acme Stores", "name": "Owner One",
             "email": "owner@example.com", "password": "StrongPass123",
             "tax_bps": 1000}, {"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(status, 201, data)
        self.org_id = data["org"]["id"]
        self.owner_id = data["user"]["id"]
        self.manager_id = self.add_member("manager@example.com", "Manager One", "manager")
        self.admin_id = self.add_member("admin@example.com", "Admin One", "admin")
        self.staff_id = self.add_member("staff@example.com", "Staff One", "staff")
        self.viewer_id = self.add_member("viewer@example.com", "Viewer One", "viewer")
        self.owner = self.ctx(self.owner_id, "owner", "Owner One")
        self.admin = self.ctx(self.admin_id, "admin", "Admin One")
        self.manager = self.ctx(self.manager_id, "manager", "Manager One")
        self.staff = self.ctx(self.staff_id, "staff", "Staff One")
        self.viewer = self.ctx(self.viewer_id, "viewer", "Viewer One")
        conn = self.app.db.connect()
        self.warehouse_id = conn.execute(
            "INSERT INTO warehouses(org_id,name,code) VALUES(?,?,?)",
            (self.org_id, "Main Store", "MAIN")).lastrowid
        self.product_id = conn.execute(
            """INSERT INTO products(org_id,sku,barcode,name,category,unit,
               cost_cents,price_cents,reorder_level) VALUES(?,?,?,?,?,?,?,?,?)""",
            (self.org_id, "MED1", "12345", "Medicine", "Health", "pack",
             500, 900, 5)).lastrowid
        self.customer_id = conn.execute(
            "INSERT INTO customers(org_id,name,email,address) VALUES(?,?,?,?)",
            (self.org_id, "Customer One", "customer@example.com", "1 Market Road")).lastrowid
        self.supplier_id = conn.execute(
            "INSERT INTO suppliers(org_id,name,email,address) VALUES(?,?,?,?)",
            (self.org_id, "Supplier One", "supplier@example.com", "2 Depot Road")).lastrowid

    def tearDown(self):
        self.tmp.cleanup()

    def add_member(self, email, name, role, org_id=None):
        conn = self.app.db.connect()
        user_id = conn.execute(
            "INSERT INTO users(email,name,password_hash) VALUES(?,?,?)",
            (email, name, "not a real hash")).lastrowid
        conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES(?,?,?)",
                     (org_id or self.org_id, user_id, role))
        return user_id

    def ctx(self, user_id, role, name, org_id=None, scopes=None):
        return {"org_id": org_id or self.org_id, "user_id": user_id, "role": role,
                "name": name, "email": name.split()[0].lower() + "@example.com",
                "scopes": scopes or ["read", "write", "admin"]}

    def call(self, ctx, method, path, body=None, query=None):
        return self.svc.handle(method, path, query or {}, body or {}, ctx)

    def ok(self, ctx, method, path, body=None, query=None, status=200):
        got, data = self.call(ctx, method, path, body, query)
        self.assertEqual(got, status, data)
        return data

    def fails(self, ctx, method, path, body=None, query=None, status=422):
        with self.assertRaises(ApiError) as caught:
            self.call(ctx, method, path, body, query)
        self.assertEqual(caught.exception.status, status, caught.exception.message)
        return caught.exception

    def other_org(self):
        status, data, _ = self.app.handle(
            "POST", "/api/register", {},
            {"org_name": "Other Stores", "name": "Other Owner",
             "email": "other@example.com", "password": "StrongPass123"},
            {"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(status, 201, data)
        return self.ctx(data["user"]["id"], "owner", "Other Owner",
                        org_id=data["org"]["id"])

    def workflow(self, steps=None, name="Purchase approval", entity_type="generic"):
        return self.ok(self.manager, "POST", "/api/platformops/approval_workflows",
                       {"name": name, "entity_type": entity_type,
                        "steps": steps or [{"name": "Manager review",
                                            "approver_role": "manager"}]}, status=201)

    def approval(self, workflow_id, title="Approve purchase"):
        return self.ok(self.staff, "POST", "/api/platformops/approvals",
                       {"workflow_id": workflow_id, "title": title,
                        "amount_cents": 50000}, status=201)

    def sales_order(self):
        conn = self.app.db.connect()
        order_id = conn.execute(
            """INSERT INTO sales_orders(org_id,customer_id,warehouse_id,status,
               subtotal_cents,discount_cents,tax_cents,total_cents,paid_cents,created_by)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (self.org_id, self.customer_id, self.warehouse_id, "reserved",
             9000, 0, 900, 9900, 4000, self.owner_id)).lastrowid
        conn.execute(
            """INSERT INTO sales_lines(org_id,sales_order_id,product_id,qty,
               unit_price_cents,line_total_cents) VALUES(?,?,?,?,?,?)""",
            (self.org_id, order_id, self.product_id, 10, 900, 9000))
        return order_id

    def purchase_order(self):
        conn = self.app.db.connect()
        order_id = conn.execute(
            """INSERT INTO purchase_orders(org_id,supplier_id,warehouse_id,status,
               subtotal_cents,tax_cents,total_cents,expected_date,created_by)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (self.org_id, self.supplier_id, self.warehouse_id, "approved",
             15000, 1500, 16500, "2030-01-15", self.owner_id)).lastrowid
        conn.execute(
            """INSERT INTO purchase_lines(org_id,purchase_order_id,product_id,
               qty_ordered,unit_cost_cents) VALUES(?,?,?,?,?)""",
            (self.org_id, order_id, self.product_id, 30, 500))
        return order_id

    # settings and flags

    def test_schema_is_idempotent(self):
        PlatformOpsService(self.app)
        self.app.db.connect().executescript(SCHEMA)
        tables = {row["name"] for row in self.app.db.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("plat_settings", "plat_tasks", "plat_import_jobs",
                      "plat_backups", "plat_rate_policies"):
            self.assertIn(table, tables)

    def test_settings_defaults_update_and_validation(self):
        data = self.ok(self.viewer, "GET", "/api/platformops/settings")
        self.assertEqual(data["settings"]["invoice_prefix"], "INV")
        self.assertEqual(data["organisation"]["currency"], "NGN")
        updated = self.ok(self.admin, "PATCH", "/api/platformops/settings",
                          {"settings": {"invoice_prefix": "sale",
                                        "low_stock_threshold": 12,
                                        "require_approval_for_purchases": True,
                                        "default_warehouse_id": self.warehouse_id}})
        self.assertEqual(updated["settings"]["invoice_prefix"], "SALE")
        self.assertEqual(updated["settings"]["low_stock_threshold"], 12)
        self.fails(self.manager, "PATCH", "/api/platformops/settings",
                   {"settings": {"locale": "yo"}}, status=403)
        self.fails(self.admin, "PATCH", "/api/platformops/settings",
                   {"settings": {"unknown_key": 1}})
        self.fails(self.admin, "PATCH", "/api/platformops/settings",
                   {"settings": {"fiscal_year_start_month": 13}})
        self.fails(self.admin, "PATCH", "/api/platformops/settings",
                   {"settings": {"default_warehouse_id": 99999}})

    def test_settings_bulk_update_is_atomic(self):
        self.ok(self.admin, "PATCH", "/api/platformops/settings",
                {"settings": {"locale": "en"}})
        self.fails(self.admin, "PATCH", "/api/platformops/settings",
                   {"settings": {"locale": "yo", "bogus": True}})
        data = self.ok(self.admin, "GET", "/api/platformops/settings")
        self.assertEqual(data["settings"]["locale"], "en")

    def test_organisation_profile_update(self):
        data = self.ok(self.owner, "PATCH", "/api/platformops/settings/organisation",
                       {"name": "Acme Retail", "currency": "usd", "tax_bps": 750})
        self.assertEqual(data["organisation"]["name"], "Acme Retail")
        self.assertEqual(data["organisation"]["currency"], "USD")
        self.assertEqual(data["organisation"]["tax_bps"], 750)
        self.fails(self.owner, "PATCH", "/api/platformops/settings/organisation",
                   {"currency": "US"})
        self.fails(self.staff, "PATCH", "/api/platformops/settings/organisation",
                   {"name": "Nope"}, status=403)

    def test_feature_flag_lifecycle_and_evaluation(self):
        flag = self.ok(self.admin, "POST", "/api/platformops/feature_flags",
                       {"key": "new_checkout", "name": "New checkout",
                        "enabled": True, "rollout_bps": 10000,
                        "roles": ["staff", "manager"]}, status=201)
        self.assertEqual(flag["roles"], ["staff", "manager"])
        staff_eval = self.ok(self.staff, "GET", "/api/platformops/feature_flags/evaluate",
                             query={"q": "", "key": "new_checkout"})
        self.assertTrue(staff_eval["enabled"])
        viewer_eval = self.ok(self.viewer, "GET", "/api/platformops/feature_flags/evaluate",
                              query={"key": "new_checkout"})
        self.assertFalse(viewer_eval["enabled"])
        toggled = self.ok(self.admin, "POST",
                          "/api/platformops/feature_flags/%d/toggle" % flag["id"], {})
        self.assertEqual(toggled["enabled"], 0)
        missing = self.ok(self.staff, "GET", "/api/platformops/feature_flags/evaluate",
                          query={"key": "not_there"})
        self.assertFalse(missing["enabled"])
        self.ok(self.admin, "DELETE", "/api/platformops/feature_flags/%d" % flag["id"])
        self.fails(self.admin, "GET", "/api/platformops/feature_flags/%d" % flag["id"],
                   status=404)

    def test_feature_flag_rollout_duplicate_and_version(self):
        flag = self.ok(self.admin, "POST", "/api/platformops/feature_flags",
                       {"key": "beta_reports", "name": "Beta reports",
                        "enabled": True, "rollout_bps": 0}, status=201)
        result = self.ok(self.owner, "GET", "/api/platformops/feature_flags/evaluate",
                         query={"key": "beta_reports"})
        self.assertFalse(result["enabled"])
        self.assertIn("rollout", result["reason"])
        self.fails(self.admin, "POST", "/api/platformops/feature_flags",
                   {"key": "beta_reports", "name": "Copy"}, status=409)
        self.fails(self.admin, "PATCH", "/api/platformops/feature_flags/%d" % flag["id"],
                   {"rollout_bps": 5000, "version": 99}, status=409)
        updated = self.ok(self.admin, "PATCH",
                          "/api/platformops/feature_flags/%d" % flag["id"],
                          {"rollout_bps": 10000, "version": flag["version"]})
        self.assertEqual(updated["version"], flag["version"] + 1)

    # approvals

    def test_approval_two_step_flow_and_notifications(self):
        flow = self.workflow(steps=[
            {"name": "Manager review", "approver_role": "manager", "sla_hours": 24},
            {"name": "Admin review", "approver_role": "admin", "sla_hours": 24}])
        request = self.approval(flow["id"])
        self.assertEqual(request["status"], "pending")
        self.assertEqual(request["current_step"]["name"], "Manager review")
        awaiting = self.ok(self.manager, "GET", "/api/platformops/approvals",
                           query={"awaiting_me": "1"})
        self.assertEqual([item["id"] for item in awaiting["items"]], [request["id"]])
        self.assertEqual(self.ok(self.viewer, "GET", "/api/platformops/approvals",
                                 query={"awaiting_me": "1"})["total"], 0)
        notes = self.ok(self.manager, "GET", "/api/platformops/notifications",
                        query={"unread": "1"})
        self.assertTrue(any("Approval needed" in item["title"]
                            for item in notes["items"]))
        step_one = self.ok(self.manager, "POST",
                           "/api/platformops/approvals/%d/actions" % request["id"],
                           {"action": "approve", "comment": "Looks right"})
        self.assertEqual(step_one["current_position"], 2)
        self.assertEqual(step_one["status"], "pending")
        done = self.ok(self.admin, "POST",
                       "/api/platformops/approvals/%d/actions" % request["id"],
                       {"action": "approve"})
        self.assertEqual(done["status"], "approved")
        self.assertIsNotNone(done["decided_at"])
        self.fails(self.admin, "POST",
                   "/api/platformops/approvals/%d/actions" % request["id"],
                   {"action": "approve"}, status=409)

    def test_approval_self_approval_and_wrong_approver_blocked(self):
        flow = self.workflow()
        request = self.ok(self.owner, "POST", "/api/platformops/approvals",
                          {"workflow_id": flow["id"], "title": "Owner request"},
                          status=201)
        self.fails(self.owner, "POST",
                   "/api/platformops/approvals/%d/actions" % request["id"],
                   {"action": "approve"}, status=403)
        other = self.approval(flow["id"], "Staff request")
        self.fails(self.viewer, "POST",
                   "/api/platformops/approvals/%d/actions" % other["id"],
                   {"action": "approve"}, status=403)

    def test_approval_required_approvals_are_distinct(self):
        flow = self.workflow(steps=[{"name": "Two managers",
                                     "approver_role": "manager",
                                     "required_approvals": 2}])
        request = self.approval(flow["id"])
        partly = self.ok(self.manager, "POST",
                         "/api/platformops/approvals/%d/actions" % request["id"],
                         {"action": "approve"})
        self.assertEqual(partly["status"], "pending")
        self.fails(self.manager, "POST",
                   "/api/platformops/approvals/%d/actions" % request["id"],
                   {"action": "approve"}, status=409)
        done = self.ok(self.admin, "POST",
                       "/api/platformops/approvals/%d/actions" % request["id"],
                       {"action": "approve"})
        self.assertEqual(done["status"], "approved")

    def test_standing_delegation_allows_delegate(self):
        flow = self.workflow(steps=[{"name": "Named manager",
                                     "approver_role": "manager",
                                     "approver_user_id": self.manager_id}])
        delegation = self.ok(self.manager, "POST", "/api/platformops/delegations",
                             {"to_user_id": self.staff_id, "workflow_id": flow["id"],
                              "starts_at": stamp(hours=-1), "ends_at": stamp(days=2),
                              "reason": "On leave"}, status=201)
        request = self.ok(self.admin, "POST", "/api/platformops/approvals",
                          {"workflow_id": flow["id"], "title": "Delegated decision"},
                          status=201)
        done = self.ok(self.staff, "POST",
                       "/api/platformops/approvals/%d/actions" % request["id"],
                       {"action": "approve"})
        self.assertEqual(done["status"], "approved")
        self.assertEqual(done["actions"][0]["delegated_from_id"], self.manager_id)
        off = self.ok(self.manager, "DELETE",
                      "/api/platformops/delegations/%d" % delegation["id"])
        self.assertEqual(off["delegation"]["active"], 0)

    def test_delegate_action_and_manual_escalation(self):
        flow = self.workflow(steps=[{"name": "Manager review",
                                     "approver_role": "manager",
                                     "approver_user_id": self.manager_id,
                                     "escalation_role": "admin"}])
        first = self.approval(flow["id"], "Delegate me")
        delegated = self.ok(self.manager, "POST",
                            "/api/platformops/approvals/%d/actions" % first["id"],
                            {"action": "delegate",
                             "delegate_to_user_id": self.viewer_id})
        self.assertEqual(delegated["current_step"]["delegated_to_id"], self.viewer_id)
        done = self.ok(self.viewer, "POST",
                       "/api/platformops/approvals/%d/actions" % first["id"],
                       {"action": "approve"})
        self.assertEqual(done["status"], "approved")
        second = self.approval(flow["id"], "Escalate me")
        escalated = self.ok(self.manager, "POST",
                            "/api/platformops/approvals/%d/actions" % second["id"],
                            {"action": "escalate", "comment": "Urgent"})
        self.assertEqual(escalated["current_step"]["approver_role"], "admin")
        self.assertEqual(escalated["current_step"]["escalation_count"], 1)

    def test_escalate_overdue_scan(self):
        flow = self.workflow(steps=[{"name": "Manager review",
                                     "approver_role": "manager", "sla_hours": 1,
                                     "escalation_role": "admin"}])
        request = self.approval(flow["id"], "Late decision")
        self.app.db.connect().execute(
            "UPDATE plat_approval_request_steps SET due_at = ? WHERE request_id = ?",
            (stamp(hours=-2), request["id"]))
        result = self.ok(self.manager, "POST", "/api/platformops/approvals/escalate_overdue")
        self.assertEqual(result["escalated"], [request["id"]])
        detail = self.ok(self.admin, "GET", "/api/platformops/approvals/%d" % request["id"])
        self.assertEqual(detail["current_step"]["approver_role"], "admin")
        self.assertFalse(detail["overdue"])
        again = self.ok(self.manager, "POST", "/api/platformops/approvals/escalate_overdue")
        self.assertEqual(again["count"], 0)

    def test_approval_reject_changes_resubmit_and_cancel(self):
        flow = self.workflow()
        request = self.approval(flow["id"], "Needs work")
        sent_back = self.ok(self.manager, "POST",
                            "/api/platformops/approvals/%d/actions" % request["id"],
                            {"action": "request_changes", "comment": "Add quotes"})
        self.assertEqual(sent_back["status"], "changes_requested")
        resent = self.ok(self.staff, "POST",
                         "/api/platformops/approvals/%d/actions" % request["id"],
                         {"action": "resubmit", "comment": "Quotes added"})
        self.assertEqual((resent["status"], resent["round"]), ("pending", 2))
        rejected = self.ok(self.manager, "POST",
                           "/api/platformops/approvals/%d/actions" % request["id"],
                           {"action": "reject", "comment": "Too costly"})
        self.assertEqual(rejected["status"], "rejected")
        second = self.approval(flow["id"], "Cancel me")
        cancelled = self.ok(self.staff, "POST",
                            "/api/platformops/approvals/%d/actions" % second["id"],
                            {"action": "cancel"})
        self.assertEqual(cancelled["status"], "cancelled")

    def test_workflow_steps_locked_while_pending(self):
        flow = self.workflow()
        self.approval(flow["id"])
        self.fails(self.manager, "PATCH",
                   "/api/platformops/approval_workflows/%d" % flow["id"],
                   {"steps": [{"name": "New step", "approver_role": "admin"}]},
                   status=409)

    # tasks, comments, notifications

    def test_task_lifecycle_and_filters(self):
        task = self.ok(self.manager, "POST", "/api/platformops/tasks",
                       {"title": "Count medicine", "assignee_id": self.staff_id,
                        "priority": "high", "due_at": stamp(days=-1),
                        "entity_type": "product", "entity_id": self.product_id},
                       status=201)
        self.assertTrue(task["overdue"])
        overdue = self.ok(self.viewer, "GET", "/api/platformops/tasks",
                          query={"overdue": "1"})
        self.assertEqual([item["id"] for item in overdue["items"]], [task["id"]])
        mine = self.ok(self.staff, "GET", "/api/platformops/tasks", query={"mine": "1"})
        self.assertEqual(mine["total"], 1)
        started = self.ok(self.staff, "PATCH", "/api/platformops/tasks/%d" % task["id"],
                          {"status": "in_progress", "version": task["version"]})
        done = self.ok(self.staff, "PATCH", "/api/platformops/tasks/%d" % task["id"],
                       {"status": "done", "version": started["version"]})
        self.assertIsNotNone(done["completed_at"])
        self.fails(self.staff, "PATCH", "/api/platformops/tasks/%d" % task["id"],
                   {"status": "blocked"}, status=409)
        notes = self.ok(self.manager, "GET", "/api/platformops/notifications")
        self.assertTrue(any("Task completed" in item["title"] for item in notes["items"]))

    def test_task_comments_mentions_and_activity(self):
        task = self.ok(self.manager, "POST", "/api/platformops/tasks",
                       {"title": "Review prices", "assignee_id": self.staff_id},
                       status=201)
        comment = self.ok(self.manager, "POST",
                          "/api/platformops/tasks/%d/comments" % task["id"],
                          {"body": "@staff@example.com please check the shelf price"},
                          status=201)
        self.assertEqual(comment["author_name"], "Manager One")
        mentions = self.ok(self.staff, "GET", "/api/platformops/mentions",
                           query={"unseen": "1"})
        self.assertEqual(mentions["total"], 1)
        self.ok(self.staff, "POST",
                "/api/platformops/mentions/%d/seen" % mentions["items"][0]["id"])
        self.assertEqual(self.ok(self.staff, "GET", "/api/platformops/mentions",
                                 query={"unseen": "1"})["total"], 0)
        feed = self.ok(self.viewer, "GET", "/api/platformops/activity")
        verbs = [item["verb"] for item in feed["items"]]
        self.assertIn("task.created", verbs)
        self.assertIn("comment.created", verbs)
        all_feed = self.ok(self.viewer, "GET", "/api/platformops/activity",
                           query={"source": "all", "limit": "100"})
        self.assertTrue(any(item["source"] == "audit" for item in all_feed["items"]))

    def test_generic_comment_on_product(self):
        comment = self.ok(self.staff, "POST", "/api/platformops/comments",
                          {"entity_type": "product", "entity_id": self.product_id,
                           "body": "Barcode label is faded",
                           "mention_user_ids": [self.manager_id]}, status=201)
        listed = self.ok(self.viewer, "GET", "/api/platformops/comments",
                         query={"entity_type": "product",
                                "entity_id": str(self.product_id)})
        self.assertEqual(listed["items"][0]["id"], comment["id"])
        self.fails(self.staff, "POST", "/api/platformops/comments",
                   {"entity_type": "product", "entity_id": 99999, "body": "Ghost"},
                   status=404)

    def test_notification_preferences_suppress_and_digest(self):
        self.ok(self.staff, "PUT", "/api/platformops/notification_preferences",
                {"preferences": [{"kind": "task", "in_app": False}]})
        self.ok(self.manager, "POST", "/api/platformops/tasks",
                {"title": "Quiet task", "assignee_id": self.staff_id}, status=201)
        notes = self.ok(self.staff, "GET", "/api/platformops/notifications")
        self.assertEqual(notes["total"], 0)
        self.ok(self.staff, "PUT", "/api/platformops/notification_preferences",
                {"preferences": [{"kind": "task", "in_app": True,
                                  "digest_mode": "daily"}]})
        self.ok(self.manager, "POST", "/api/platformops/tasks",
                {"title": "Digest task", "assignee_id": self.staff_id}, status=201)
        notes = self.ok(self.staff, "GET", "/api/platformops/notifications")
        self.assertEqual(notes["items"][0]["delivery_mode"], "daily")
        rule = self.ok(self.staff, "POST", "/api/platformops/digest_rules",
                       {"name": "Morning digest", "kind": "task",
                        "frequency": "daily", "hour_utc": 7}, status=201)
        result = self.ok(self.staff, "POST",
                         "/api/platformops/digest_rules/%d/run" % rule["id"])
        self.assertEqual(result["count"], 1)
        self.assertIsNotNone(result["digest_notification_id"])
        again = self.ok(self.staff, "POST",
                        "/api/platformops/digest_rules/%d/run" % rule["id"])
        self.assertEqual(again["count"], 0)
        hour = datetime.now(timezone.utc).hour
        self.ok(self.staff, "PUT", "/api/platformops/notification_preferences",
                {"preferences": [{"kind": "task", "in_app": True,
                                  "digest_mode": "immediate",
                                  "quiet_start": hour,
                                  "quiet_end": (hour + 1) % 24}]})
        self.ok(self.manager, "POST", "/api/platformops/tasks",
                {"title": "Quiet hours task", "assignee_id": self.staff_id}, status=201)
        quiet_notes = self.ok(self.staff, "GET", "/api/platformops/notifications",
                              query={"kind": "task"})
        self.assertEqual(quiet_notes["items"][0]["delivery_mode"], "daily")

    def test_notification_read_state_is_personal(self):
        self.ok(self.manager, "POST", "/api/platformops/tasks",
                {"title": "Read me", "assignee_id": self.staff_id}, status=201)
        notes = self.ok(self.staff, "GET", "/api/platformops/notifications",
                        query={"unread": "1"})
        note_id = notes["items"][0]["id"]
        self.fails(self.manager, "POST",
                   "/api/platformops/notifications/%d/read" % note_id, status=404)
        self.ok(self.staff, "POST", "/api/platformops/notifications/%d/read" % note_id)
        self.assertEqual(self.ok(self.staff, "GET", "/api/platformops/notifications",
                                 query={"unread": "1"})["unread_count"], 0)
        result = self.ok(self.staff, "POST", "/api/platformops/notifications/read_all")
        self.assertEqual(result["count"], 0)

    # templates and documents

    def make_template(self, kind="invoice", key="sales_invoice"):
        return self.ok(self.manager, "POST", "/api/platformops/templates",
                       {"key": key, "name": kind.title() + " document", "kind": kind,
                        "subject": kind.title() + " {{ document_number }} for {{ customer_name }}",
                        "body": "Hello {{ customer_name }}\n{{ lines_text }}\n"
                                "Total {{ currency }} {{ total_cents | money }}\n"
                                "Balance {{ balance_cents | money | default:0.00 }}"},
                       status=201)

    def test_template_validation_and_escaping(self):
        checked = self.ok(self.staff, "POST", "/api/platformops/templates/validate",
                          {"subject": "Hi {{ name }}",
                           "body": "Dear {{ name | upper }} ref {{ ref | default:none }}",
                           "variables": {"name": "<b>Ada</b>"}})
        self.assertEqual(checked["missing"], [])
        self.assertIn("&lt;B&gt;ADA&lt;/B&gt;", checked["preview"]["body"])
        self.assertIn("ref none", checked["preview"]["body"])
        self.fails(self.staff, "POST", "/api/platformops/templates/validate",
                   {"body": "Hello {{ name | raw }}"})
        self.fails(self.staff, "POST", "/api/platformops/templates/validate",
                   {"body": "Hello {{ name "})
        template = self.make_template()
        rendered = self.ok(self.staff, "POST",
                           "/api/platformops/templates/%d/render" % template["id"],
                           {"entity_type": "sales_order",
                            "entity_id": self.sales_order(),
                            "variables": {"customer_name": "<script>alert(1)</script>"}})
        self.assertNotIn("<script>", rendered["body"])
        self.assertIn("&lt;script&gt;", rendered["body"])
        self.assertIn("99.00", rendered["body"])

    def test_template_missing_variable_is_reported(self):
        template = self.ok(self.manager, "POST", "/api/platformops/templates",
                           {"key": "greeting", "name": "Greeting", "kind": "generic",
                            "body": "Hello {{ first_name }} {{ last_name }}"}, status=201)
        error = self.fails(self.staff, "POST",
                           "/api/platformops/templates/%d/render" % template["id"],
                           {"variables": {"first_name": "Ada"}})
        self.assertIn("last_name", error.message)

    def test_invoice_and_delivery_documents(self):
        order_id = self.sales_order()
        template = self.make_template()
        document = self.ok(self.staff, "POST", "/api/platformops/documents",
                           {"template_id": template["id"], "kind": "invoice",
                            "entity_id": order_id}, status=201)
        self.assertIn("INV", document["rendered_subject"])
        self.assertIn("MED1", document["rendered_body"])
        self.assertIn("59.00", document["rendered_body"])
        self.assertEqual(document["checksum"],
                         hashlib.sha256((document["rendered_subject"] + "\n"
                                         + document["rendered_body"]).encode()).hexdigest())
        delivery_template = self.ok(
            self.manager, "POST", "/api/platformops/templates",
            {"key": "delivery_note", "name": "Delivery note", "kind": "delivery",
             "subject": "Delivery {{ document_number }}",
             "body": "Deliver to {{ customer_name }} at {{ customer_address }}\n{{ lines_text }}"},
            status=201)
        delivery = self.ok(self.staff, "POST", "/api/platformops/documents",
                           {"template_key": "delivery_note", "entity_id": order_id},
                           status=201)
        self.assertIn("DEL", delivery["rendered_subject"])
        voided = self.ok(self.manager, "POST",
                         "/api/platformops/documents/%d/void" % document["id"],
                         {"reason": "Wrong total"})
        self.assertEqual(voided["status"], "void")
        listed = self.ok(self.viewer, "GET", "/api/platformops/documents",
                         query={"entity_type": "sales_order",
                                "entity_id": str(order_id)})
        self.assertEqual(listed["total"], 2)

    def test_purchase_document(self):
        order_id = self.purchase_order()
        template = self.ok(
            self.manager, "POST", "/api/platformops/templates",
            {"key": "purchase_order_doc", "name": "Purchase document", "kind": "purchase",
             "subject": "Purchase {{ document_number }}",
             "body": "Supplier {{ supplier_name }}\n{{ lines_text }}\n"
                     "Expected {{ expected_date | date }}\n"
                     "Total {{ total_cents | money }}"}, status=201)
        document = self.ok(self.staff, "POST", "/api/platformops/documents",
                           {"template_id": template["id"], "entity_id": order_id},
                           status=201)
        self.assertIn("PUR", document["rendered_subject"])
        self.assertIn("Supplier One", document["rendered_body"])
        self.assertIn("165.00", document["rendered_body"])
        self.fails(self.staff, "POST", "/api/platformops/documents",
                   {"template_id": template["id"], "entity_id": 99999}, status=404)

    # imports

    def test_import_customers_mapping_commit_and_rollback(self):
        job = self.ok(self.manager, "POST", "/api/platformops/imports",
                      {"kind": "customers", "filename": "people.csv",
                       "csv": "Full Name,Email Address,Phone\n"
                              "Ada Buyer,ada@example.com,0801\n"
                              "Bola Buyer,bola@example.com,0802\n",
                       "mapping": {"name": "Full Name", "email": "Email Address",
                                   "phone": "Phone"}}, status=201)
        self.assertEqual((job["valid_rows"], job["error_rows"]), (2, 0))
        committed = self.ok(self.manager, "POST",
                            "/api/platformops/imports/%d/commit" % job["id"], {})
        self.assertEqual(committed["status"], "committed")
        self.assertEqual(committed["committed_now"], 2)
        row = self.app.db.one("SELECT * FROM customers WHERE email = 'ada@example.com'")
        self.assertEqual(row["active"], 1)
        rolled = self.ok(self.manager, "POST",
                         "/api/platformops/imports/%d/rollback" % job["id"])
        self.assertEqual(rolled["rolled_back_rows"], 2)
        row = self.app.db.one("SELECT * FROM customers WHERE email = 'ada@example.com'")
        self.assertEqual(row["active"], 0)
        self.fails(self.manager, "POST",
                   "/api/platformops/imports/%d/rollback" % job["id"], status=409)

    def test_import_validation_duplicates_and_existing_skip(self):
        job = self.ok(self.manager, "POST", "/api/platformops/imports",
                      {"kind": "suppliers",
                       "rows": [{"name": "New Supplier", "email": "new@example.com"},
                                {"name": "Bad Email", "email": "not an email"},
                                {"name": "Supplier One", "email": "supplier@example.com"},
                                {"name": "Copy", "email": "new@example.com"}]},
                      status=201)
        self.assertEqual(job["error_rows"], 2)
        self.assertEqual(job["warning_rows"], 1)
        self.fails(self.manager, "POST",
                   "/api/platformops/imports/%d/commit" % job["id"],
                   {"all_or_nothing": True})
        committed = self.ok(self.manager, "POST",
                            "/api/platformops/imports/%d/commit" % job["id"], {})
        self.assertEqual(committed["status"], "partial")
        self.assertEqual(committed["committed_now"], 1)
        statuses = [row["status"] for row in committed["rows"]]
        self.assertEqual(statuses, ["committed", "error", "skipped", "error"])

    def test_import_mapping_can_be_fixed_before_commit(self):
        job = self.ok(self.manager, "POST", "/api/platformops/imports",
                      {"kind": "customers",
                       "csv": "Person,Contact\nAda,ada@example.com\n",
                       "mapping": {"name": "Person", "email": "Person"}}, status=201)
        self.assertEqual(job["error_rows"], 1)
        fixed = self.ok(self.manager, "PATCH",
                        "/api/platformops/imports/%d/mapping" % job["id"],
                        {"mapping": {"name": "Person", "email": "Contact"}})
        self.assertEqual((fixed["valid_rows"], fixed["error_rows"]), (1, 0))

    def test_import_opening_balances_commit_and_rollback(self):
        job = self.ok(self.manager, "POST", "/api/platformops/imports",
                      {"kind": "opening_balances",
                       "rows": [{"sku": "MED1", "warehouse_code": "MAIN", "qty": 25,
                                 "lot": "OPEN1", "expiry_date": "2031-01-01"}]},
                      status=201)
        committed = self.ok(self.manager, "POST",
                            "/api/platformops/imports/%d/commit" % job["id"], {})
        self.assertEqual(committed["committed_now"], 1)
        balance = self.app.db.one(
            "SELECT COALESCE(SUM(delta),0) AS c FROM movements WHERE ref_type = 'import_job'")
        self.assertEqual(balance["c"], 25)
        rolled = self.ok(self.manager, "POST",
                         "/api/platformops/imports/%d/rollback" % job["id"])
        self.assertEqual(rolled["status"], "rolled_back")
        balance = self.app.db.one("SELECT COALESCE(SUM(delta),0) AS c FROM movements")
        self.assertEqual(balance["c"], 0)
        reasons = [row["reason"] for row in self.app.db.query(
            "SELECT reason FROM movements ORDER BY id")]
        self.assertEqual(reasons, ["opening_balance", "import_rollback"])

    def test_import_opening_balance_errors_and_blocked_rollback(self):
        bad = self.ok(self.manager, "POST", "/api/platformops/imports",
                      {"kind": "stock",
                       "rows": [{"sku": "NOPE", "warehouse_code": "MAIN", "qty": 5},
                                {"sku": "MED1", "warehouse_code": "MAIN", "qty": 0}]},
                      status=201)
        self.assertEqual(bad["kind"], "opening_balances")
        self.assertEqual(bad["error_rows"], 2)
        job = self.ok(self.manager, "POST", "/api/platformops/imports",
                      {"kind": "opening_balances",
                       "rows": [{"sku": "MED1", "warehouse_code": "MAIN", "qty": 10,
                                 "lot": "OPEN2"}]}, status=201)
        committed = self.ok(self.manager, "POST",
                            "/api/platformops/imports/%d/commit" % job["id"], {})
        batch_id = committed["rows"][0]["created_batch_id"]
        self.app.db.connect().execute(
            """INSERT INTO movements(org_id,product_id,warehouse_id,batch_id,delta,
               reason,user_id) VALUES(?,?,?,?,?,?,?)""",
            (self.org_id, self.product_id, self.warehouse_id, batch_id, -8,
             "sale", self.owner_id))
        self.fails(self.manager, "POST",
                   "/api/platformops/imports/%d/rollback" % job["id"], status=409)
        detail = self.ok(self.manager, "GET", "/api/platformops/imports/%d" % job["id"])
        self.assertEqual(detail["status"], "committed")

    # exports, backups, quality

    def test_export_jobs_csv_json_and_formula_guard(self):
        self.app.db.connect().execute(
            "INSERT INTO customers(org_id,name,email) VALUES(?,?,?)",
            (self.org_id, "=2+2", "formula@example.com"))
        export = self.ok(self.manager, "POST", "/api/platformops/exports",
                         {"kind": "customers", "format": "csv"}, status=201)
        self.assertEqual(export["row_count"], 2)
        self.assertNotIn("content", export)
        download = self.ok(self.manager, "GET",
                           "/api/platformops/exports/%d/download" % export["id"])
        self.assertIn("'=2+2", download["content"])
        self.assertEqual(download["checksum"],
                         hashlib.sha256(download["content"].encode()).hexdigest())
        stock = self.ok(self.manager, "POST", "/api/platformops/exports",
                        {"kind": "stock", "format": "json"}, status=201)
        body = self.ok(self.manager, "GET",
                       "/api/platformops/exports/%d/download" % stock["id"])
        parsed = json.loads(body["content"])
        self.assertEqual(parsed["kind"], "stock")
        self.fails(self.viewer, "POST", "/api/platformops/exports",
                   {"kind": "customers"}, status=403)
        self.app.db.connect().execute(
            "UPDATE plat_export_jobs SET expires_at = ? WHERE id = ?",
            (stamp(days=-1), export["id"]))
        purged = self.ok(self.admin, "POST", "/api/platformops/exports/purge_expired")
        self.assertEqual(purged["purged"], 1)

    def test_backup_manifest_verify_drift_and_dry_run(self):
        backup = self.ok(self.admin, "POST", "/api/platformops/backups",
                         {"name": "Before stocktake"}, status=201)
        self.assertGreater(backup["table_count"], 10)
        self.assertNotIn("password_hash", json.dumps(backup["manifest"]))
        verified = self.ok(self.admin, "POST",
                           "/api/platformops/backups/%d/verify" % backup["id"])
        self.assertTrue(verified["valid"], verified)
        self.assertTrue(verified["manifest_integrity"])
        self.app.db.connect().execute(
            "INSERT INTO products(org_id,sku,name) VALUES(?,?,?)",
            (self.org_id, "NEW1", "New product"))
        drifted = self.ok(self.admin, "POST",
                          "/api/platformops/backups/%d/verify" % backup["id"])
        self.assertFalse(drifted["valid"])
        self.assertTrue(any(item["table"] == "products" for item in drifted["drift"]))
        before = self.app.db.one("SELECT COUNT(*) AS c FROM products")["c"]
        dry = self.ok(self.admin, "POST",
                      "/api/platformops/backups/%d/restore_dry_run" % backup["id"])
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["would_restore"])
        after = self.app.db.one("SELECT COUNT(*) AS c FROM products")["c"]
        self.assertEqual(before, after)

    def test_backup_tampered_manifest_is_refused(self):
        backup = self.ok(self.admin, "POST", "/api/platformops/backups",
                         {"name": "Tamper check"}, status=201)
        manifest = backup["manifest"]
        manifest["tables"]["products"]["rows"] = 999
        result = self.ok(self.admin, "POST", "/api/platformops/backups/verify_manifest",
                         {"manifest": manifest, "checksum": backup["checksum"]})
        self.assertFalse(result["manifest_integrity"])
        self.assertFalse(result["valid"])
        self.fails(self.manager, "POST", "/api/platformops/backups",
                   {"name": "Nope"}, status=403)

    def test_data_quality_scan_defaults_and_resolution(self):
        conn = self.app.db.connect()
        conn.execute("INSERT INTO customers(org_id,name,email) VALUES(?,?,?)",
                     (self.org_id, "No Email Customer", ""))
        conn.execute("INSERT INTO products(org_id,sku,name) VALUES(?,?,?)",
                     (self.org_id, "BARE1", "Bare product"))
        scan = self.ok(self.staff, "POST", "/api/platformops/quality_scans", {},
                       status=201)
        self.assertGreaterEqual(scan["issue_count"], 3)
        issues = self.ok(self.viewer, "GET", "/api/platformops/quality_issues",
                         query={"status": "open"})
        messages = [item["message"] for item in issues["items"]]
        self.assertTrue(any("email is missing" in message for message in messages))
        self.assertTrue(any("barcode is missing" in message for message in messages))
        first = issues["items"][0]
        resolved = self.ok(self.staff, "POST",
                           "/api/platformops/quality_issues/%d/resolve" % first["id"])
        self.assertEqual(resolved["status"], "resolved")
        second_scan = self.ok(self.staff, "POST", "/api/platformops/quality_scans", {},
                              status=201)
        self.assertEqual(second_scan["rule_count"], scan["rule_count"])

    def test_data_quality_custom_rules(self):
        rule = self.ok(self.manager, "POST", "/api/platformops/quality_rules",
                       {"key": "price_floor", "name": "Price floor",
                        "entity_type": "products", "field": "price_cents",
                        "rule_type": "minimum", "params": {"value": 1000},
                        "severity": "error"}, status=201)
        scan = self.ok(self.manager, "POST", "/api/platformops/quality_scans",
                       {"seed_defaults": False}, status=201)
        self.assertEqual(scan["issue_count"], 1)
        issues = self.ok(self.manager, "GET", "/api/platformops/quality_issues",
                         query={"severity": "error"})
        self.assertIn("below 1000", issues["items"][0]["message"])
        ignored = self.ok(self.manager, "POST",
                          "/api/platformops/quality_issues/%d/ignore"
                          % issues["items"][0]["id"])
        self.assertEqual(ignored["status"], "ignored")
        self.ok(self.manager, "DELETE", "/api/platformops/quality_rules/%d" % rule["id"])
        self.fails(self.manager, "POST", "/api/platformops/quality_rules",
                   {"key": "bad_rule", "name": "Bad", "entity_type": "products",
                    "field": "email", "rule_type": "required"})

    # search, views, usage, retention, audit

    def test_global_search_ranking_and_tenant_scope(self):
        self.ok(self.manager, "POST", "/api/platformops/tasks",
                {"title": "Medicine count", "assignee_id": self.staff_id}, status=201)
        result = self.ok(self.viewer, "GET", "/api/platformops/search",
                         query={"q": "Medicine"})
        types = {item["entity_type"] for item in result["items"]}
        self.assertIn("product", types)
        self.assertIn("task", types)
        self.assertEqual(result["items"][0]["title"], "Medicine")
        self.assertEqual(result["items"][0]["route"],
                         "/api/products/" + str(self.product_id))
        only_tasks = self.ok(self.viewer, "GET", "/api/platformops/search",
                             query={"q": "Medicine", "types": "task"})
        self.assertEqual({item["entity_type"] for item in only_tasks["items"]}, {"task"})
        other = self.other_org()
        other_result = self.ok(other, "GET", "/api/platformops/search",
                               query={"q": "Medicine"})
        self.assertEqual(other_result["total"], 0)
        wildcard = self.ok(self.viewer, "GET", "/api/platformops/search",
                           query={"q": "%%"})
        self.assertEqual(wildcard["total"], 0)

    def test_saved_views_shared_and_private(self):
        shared = self.ok(self.staff, "POST", "/api/platformops/saved_views",
                         {"name": "Low stock", "entity_type": "products",
                          "filters": {"active": 1}, "columns": ["sku", "name"],
                          "sort": {"field": "name", "direction": "asc"},
                          "is_shared": True}, status=201)
        private = self.ok(self.staff, "POST", "/api/platformops/saved_views",
                          {"name": "My products", "entity_type": "products"},
                          status=201)
        viewer_views = self.ok(self.viewer, "GET", "/api/platformops/saved_views",
                               query={"entity_type": "products"})
        self.assertEqual([item["id"] for item in viewer_views["items"]], [shared["id"]])
        self.fails(self.viewer, "GET", "/api/platformops/saved_views/%d" % private["id"],
                   status=404)
        self.fails(self.manager, "PATCH",
                   "/api/platformops/saved_views/%d" % shared["id"],
                   {"name": "Hijack"}, status=404)
        updated = self.ok(self.staff, "PATCH",
                          "/api/platformops/saved_views/%d" % private["id"],
                          {"filters": {"category": "Health"},
                           "version": private["version"]})
        self.assertEqual(updated["filters"], {"category": "Health"})

    def test_usage_metering_and_summary(self):
        self.ok(self.viewer, "GET", "/api/platformops/dashboard")
        self.ok(self.viewer, "GET", "/api/platformops/search", query={"q": "Medicine"})
        recorded = self.ok(self.admin, "POST", "/api/platformops/usage/record",
                           {"method": "POST", "route": "/api/sales_orders",
                            "status_code": 201, "units": 5}, status=201)
        self.assertEqual(recorded["units"], 5)
        summary = self.ok(self.admin, "GET", "/api/platformops/usage/summary",
                          query={"days": "7"})
        self.assertGreaterEqual(summary["total"]["units"], 7)
        routes = {item["route"] for item in summary["by_route"]}
        self.assertIn("/api/platformops/search", routes)
        self.assertIn("/api/sales_orders", routes)
        self.fails(self.manager, "GET", "/api/platformops/usage/summary", status=403)

    def test_rate_limit_block_and_policy_exemption(self):
        policy = self.ok(self.admin, "POST", "/api/platformops/rate_policies",
                         {"name": "Search guard", "route_pattern": "/api/platformops/search",
                          "method": "GET", "limit_count": 2, "window_seconds": 3600,
                          "action": "block"}, status=201)
        self.ok(self.viewer, "GET", "/api/platformops/search", query={"q": "Medicine"})
        self.ok(self.viewer, "GET", "/api/platformops/search", query={"q": "Medicine"})
        self.fails(self.viewer, "GET", "/api/platformops/search",
                   query={"q": "Medicine"}, status=429)
        decision = self.ok(self.admin, "POST", "/api/platformops/rate_policies/evaluate",
                           {"method": "GET", "route": "/api/platformops/search", "user_id": self.viewer_id})
        self.assertEqual(decision["policies"][0]["used"], 3)
        self.ok(self.admin, "PATCH", "/api/platformops/rate_policies/%d" % policy["id"],
                {"limit_count": 10})
        self.ok(self.viewer, "GET", "/api/platformops/search", query={"q": "Medicine"})

    def test_rate_limit_warn_action(self):
        self.ok(self.admin, "POST", "/api/platformops/rate_policies",
                {"name": "Task warning", "route_pattern": "/api/platformops/tasks",
                 "method": "GET", "limit_count": 1, "window_seconds": 3600,
                 "action": "warn"}, status=201)
        first = self.ok(self.viewer, "GET", "/api/platformops/tasks")
        self.assertNotIn("rate_warnings", first)
        second = self.ok(self.viewer, "GET", "/api/platformops/tasks")
        self.assertEqual(len(second["rate_warnings"]), 1)

    def test_retention_preview_and_run(self):
        conn = self.app.db.connect()
        conn.execute(
            """INSERT INTO plat_notifications(org_id,user_id,kind,title,read_at,created_at)
               VALUES(?,?,?,?,?,?)""",
            (self.org_id, self.staff_id, "task", "Old note", stamp(days=-90),
             stamp(days=-90)))
        policy = self.ok(self.admin, "POST", "/api/platformops/retention_policies",
                         {"entity_type": "notifications", "retain_days": 30,
                          "action": "delete"}, status=201)
        preview = self.ok(self.admin, "POST",
                          "/api/platformops/retention_policies/%d/preview" % policy["id"])
        self.assertEqual(preview["eligible_rows"], 1)
        run = self.ok(self.admin, "POST",
                      "/api/platformops/retention_policies/%d/run" % policy["id"])
        self.assertEqual(run["deleted"], 1)
        audit_policy = self.ok(self.admin, "POST", "/api/platformops/retention_policies",
                               {"entity_type": "audit_log", "retain_days": 1,
                                "action": "delete"}, status=201)
        self.assertEqual(audit_policy["action"], "archive_only")
        audit_run = self.ok(self.admin, "POST",
                            "/api/platformops/retention_policies/%d/run"
                            % audit_policy["id"])
        self.assertEqual(audit_run["deleted"], 0)
        self.assertGreater(self.app.db.one("SELECT COUNT(*) AS c FROM audit_log")["c"], 0)

    def test_audit_export_json_and_csv_chain(self):
        self.ok(self.admin, "PATCH", "/api/platformops/settings",
                {"settings": {"locale": "en"}})
        exported = self.ok(self.admin, "POST", "/api/platformops/audit/export",
                           {"format": "json"})
        parsed = json.loads(exported["content"])
        self.assertEqual(parsed["organisation_id"], self.org_id)
        self.assertTrue(exported["chain"]["valid"], exported["chain"])
        self.assertGreater(exported["row_count"], 0)
        csv_export = self.ok(self.admin, "GET", "/api/platformops/audit/export",
                             query={"format": "csv", "action": "platformops"})
        self.assertIn("entry_hash", csv_export["content"].splitlines()[0])
        self.assertIn("platformops.settings.updated", csv_export["content"])
        self.fails(self.manager, "POST", "/api/platformops/audit/export",
                   {"format": "json"}, status=403)

    # access control and routing

    def test_rbac_and_token_scope_matrix(self):
        self.fails(self.viewer, "POST", "/api/platformops/tasks",
                   {"title": "Nope"}, status=403)
        self.fails(self.staff, "POST", "/api/platformops/approval_workflows",
                   {"name": "Nope", "steps": [{"name": "Step",
                                               "approver_role": "manager"}]},
                   status=403)
        self.fails(self.manager, "POST", "/api/platformops/feature_flags",
                   {"key": "nope_flag", "name": "Nope"}, status=403)
        read_only = self.ctx(self.owner_id, "owner", "Owner One", scopes=["read"])
        self.ok(read_only, "GET", "/api/platformops/settings")
        self.fails(read_only, "PATCH", "/api/platformops/settings",
                   {"settings": {"locale": "yo"}}, status=403)

    def test_tenant_isolation_for_platform_records(self):
        task = self.ok(self.manager, "POST", "/api/platformops/tasks",
                       {"title": "Private task"}, status=201)
        template = self.make_template()
        backup = self.ok(self.admin, "POST", "/api/platformops/backups",
                         {"name": "Private backup"}, status=201)
        other = self.other_org()
        self.fails(other, "GET", "/api/platformops/tasks/%d" % task["id"], status=404)
        self.fails(other, "GET", "/api/platformops/templates/%d" % template["id"],
                   status=404)
        self.fails(other, "GET", "/api/platformops/backups/%d" % backup["id"],
                   status=404)
        other_settings = self.ok(other, "GET", "/api/platformops/settings")
        self.assertEqual(other_settings["settings"]["invoice_prefix"], "INV")

    def test_handle_fallthrough_unknown_route_and_environ_auth(self):
        self.assertIsNone(self.svc.handle("GET", "/api/products", {}, {}, self.owner))
        self.fails(self.owner, "GET", "/api/platformops/not_a_route", status=404)
        status, data = self.svc.handle(
            "GET", "/api/platformops/dashboard", {}, {}, None,
            environ={"HTTP_COOKIE": "sv_session=" + self.token})
        self.assertEqual(status, 200)
        self.assertIn("tasks_open", data)

    def test_dashboard_counts(self):
        self.ok(self.manager, "POST", "/api/platformops/tasks",
                {"title": "Open task", "assignee_id": self.staff_id,
                 "due_at": stamp(days=-1)}, status=201)
        flow = self.workflow()
        self.approval(flow["id"])
        data = self.ok(self.staff, "GET", "/api/platformops/dashboard")
        self.assertEqual(data["tasks_open"], 1)
        self.assertEqual(data["tasks_overdue"], 1)
        self.assertEqual(data["tasks_assigned_to_you"], 1)
        self.assertEqual(data["approvals_pending"], 1)
        self.assertGreaterEqual(data["notifications_unread"], 1)
        self.assertTrue(data["recent_activity"])


if __name__ == "__main__":
    unittest.main()
