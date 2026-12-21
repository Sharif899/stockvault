import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stockvault.app import ApiError, App
from stockvault.analytics import ( AnalyticsService, SCHEMA, abc_classification, abc_xyz_matrix,
    alert_dedupe_decision, alert_fingerprint, break_even,
    coefficient_of_variation, confidence_band, cohort_profitability,
    cusum_shifts, discount_impact, economic_order_quantity,
    evaluate_alert_rule, expected_shortage, exponential_smoothing,
    expiry_risk, forecast_accuracy, forecast_series, gmroi, holt_forecast,
    inventory_turnover, inverse_normal, lead_time_demand, linear_trend,
    lost_sales_estimate, mad_anomalies, margin_analysis, median,
    moving_average, optimal_price_constant_elasticity, order_up_to_level,
    price_elasticity, price_for_target_margin, price_scenario,
    price_scenario_grid, quantile, quantity_discount_choice,
    reorder_point, reorder_recommendation, rows_to_csv, rows_to_json,
    safety_stock, seasonal_indices, seasonal_naive_forecast,
    shrinkage_spikes, stockout_probability, supplier_reliability,
    target_variance, weighted_moving_average, xyz_classification, )


class PureAnalyticsTests(unittest.TestCase):
    def test_moving_averages_known_answers(self):
        self.assertEqual(moving_average([2, 4, 6, 8], 2), [3.0, 5.0, 7.0])
        self.assertEqual( weighted_moving_average([10, 20, 30], [1, 3]), [17.5, 27.5] )
        with self.assertRaises(ValueError):
            moving_average([1], 2)

    def test_exponential_smoothing_known_answer(self):
        result = exponential_smoothing([10, 12, 14], alpha=0.5, horizon=2)
        self.assertEqual(result["level"], 12.5)
        self.assertEqual(result["forecast"], [12.5, 12.5])
        self.assertEqual(result["residuals"], [2.0, 3.0])

    def test_holt_and_linear_trend(self):
        trend = linear_trend([3, 5, 7, 9])
        self.assertAlmostEqual(trend["slope"], 2.0)
        self.assertAlmostEqual(trend["intercept"], 3.0)
        self.assertAlmostEqual(trend["r_squared"], 1.0)
        holt = holt_forecast([10, 12, 14, 16], alpha=0.5, beta=0.5, horizon=2)
        self.assertGreater(holt["forecast"][0], 16)
        self.assertGreater(holt["forecast"][1], holt["forecast"][0])

    def test_seasonality_known_answers(self):
        indices = seasonal_indices([10, 20, 10, 20], 2)
        self.assertAlmostEqual(indices[0], 2 / 3)
        self.assertAlmostEqual(indices[1], 4 / 3)
        self.assertEqual(seasonal_naive_forecast([1, 2, 3, 4], 2, 3), [3.0, 4.0, 3.0])

    def test_forecast_series_methods_and_fallback(self):
        series = [10, 12, 11, 13, 12, 14, 13] * 4
        seasonal = forecast_series(series, horizon=7, method="holt_winters")
        self.assertEqual(seasonal["method_used"], "holt_winters")
        self.assertAlmostEqual(seasonal["forecast"][0], 10.0, places=5)
        fallback = forecast_series([5, 6, 7], horizon=2, method="holt_winters")
        self.assertEqual(fallback["method_used"], "exponential_smoothing")
        self.assertEqual(len(fallback["lower"]), 2)
        self.assertLessEqual(fallback["lower"][0], fallback["forecast"][0])
        self.assertGreaterEqual(fallback["upper"][0], fallback["forecast"][0])

    def test_forecast_accuracy_and_confidence(self):
        accuracy = forecast_accuracy([10, 20], [12, 18])
        self.assertEqual(accuracy["mae"], 2.0)
        self.assertEqual(accuracy["rmse"], 2.0)
        self.assertAlmostEqual(accuracy["mape_pct"], 15.0)
        self.assertEqual(accuracy["bias"], 0.0)
        band = confidence_band([100], sigma=10, confidence=0.95)
        self.assertAlmostEqual(band["upper"][0], 119.5996, places=3)
        self.assertAlmostEqual(inverse_normal(0.975), 1.959964, places=5)

    def test_distribution_helpers(self):
        self.assertEqual(median([1, 3, 2, 4]), 2.5)
        self.assertEqual(quantile([0, 10, 20, 30], 0.25), 7.5)
        self.assertAlmostEqual(coefficient_of_variation([10, 10, 10]), 0.0)
        self.assertAlmostEqual(coefficient_of_variation([0, 20]), 1.0)

    def test_safety_stock_and_reorder_point_known_answers(self):
        demand = lead_time_demand(10, 2, 5, 1)
        self.assertEqual(demand["mean"], 50)
        self.assertAlmostEqual(demand["sigma"], 10.954451, places=5)
        safety = safety_stock(10, 2, 5, 1, service_level=0.95)
        self.assertAlmostEqual(safety["safety_stock"], 18.018469, places=5)
        point = reorder_point(10, 2, 5, 1, service_level=0.95)
        self.assertAlmostEqual(point["reorder_point"], 68.018469, places=5)
        upto = order_up_to_level(10, 0, 5, review_days=7)
        self.assertEqual(upto["order_up_to"], 120)

    def test_stockout_probability_and_expected_shortage(self):
        self.assertAlmostEqual(stockout_probability(50, 10, 2, 5, 0), 0.5, places=6)
        shortage = expected_shortage(50, 10, 2, 5, 0)
        self.assertAlmostEqual(shortage, 1.7841, places=3)
        self.assertEqual(stockout_probability(10, 10, 0, 5, 0), 1.0)

    def test_eoq_known_answer(self):
        result = economic_order_quantity(10000, 5000, 250)
        self.assertAlmostEqual(result["eoq"], 632.455532, places=5)
        self.assertAlmostEqual( result["annual_ordering_cost_cents"], result["annual_holding_cost_cents"], places=5, )
        self.assertEqual(economic_order_quantity(0, 5000, 250)["eoq"], 0.0)

    def test_quantity_discount_choice(self):
        result = quantity_discount_choice( annual_demand=10000, order_cost_cents=5000, holding_rate=0.25,
            tiers=[ {"minimum_qty": 1, "unit_cost_cents": 1000}, {"minimum_qty": 1000, "unit_cost_cents": 900}, ], )
        self.assertEqual(result["best"]["tier_minimum_qty"], 1000)
        self.assertGreaterEqual(result["best"]["quantity"], 1000)

    def test_reorder_recommendation_pack_and_pipeline(self):
        result = reorder_recommendation( available=10, on_order=5, daily_mean=10, daily_sigma=0,
            lead_mean=5, order_cost_cents=5000, holding_cost_per_unit_cents=250, pack_size=50,
            minimum_order_qty=100, )
        self.assertTrue(result["needs_order"])
        self.assertEqual(result["inventory_position"], 15)
        self.assertEqual(result["recommended_order_qty"] % 50, 0)
        self.assertGreaterEqual(result["recommended_order_qty"], 100)
        calm = reorder_recommendation(1000, 0, 1, 0, 5)
        self.assertFalse(calm["needs_order"])
        self.assertEqual(calm["recommended_order_qty"], 0)

    def test_abc_xyz_classification(self):
        rows = abc_classification([ {"key": "a", "value": 80}, {"key": "b", "value": 15}, {"key": "c", "value": 5}, ])
        self.assertEqual([row["abc_class"] for row in rows], ["A", "B", "C"])
        self.assertEqual(xyz_classification([10, 11, 9, 10])["xyz_class"], "X")
        self.assertEqual(xyz_classification([0, 20, 0, 20])["xyz_class"], "Y")
        self.assertEqual(xyz_classification([0, 0, 100])["xyz_class"], "Z")
        for row in rows:
            row["xyz_class"] = "X"
        self.assertEqual(abc_xyz_matrix(rows)[0]["cell"], "AX")

    def test_margin_break_even_and_target_price(self):
        margin = margin_analysis(900, 500, units=10)
        self.assertEqual(margin["unit_margin_cents"], 400)
        self.assertAlmostEqual(margin["margin_pct"], 44.4444, places=3)
        self.assertEqual(margin["gross_profit_cents"], 4000)
        self.assertEqual(price_for_target_margin(500, 50), 1000)
        even = break_even(900, 500, 10000)
        self.assertEqual(even["units"], 25)
        self.assertFalse(break_even(400, 500, 10000)["reachable"])

    def test_elasticity_and_price_scenarios(self):
        observed = price_elasticity(100, 110, 100, 80, method="arc")
        self.assertAlmostEqual(observed["elasticity"], -2.333333, places=5)
        self.assertEqual(observed["label"], "elastic")
        scenario = price_scenario(1000, 500, 100, elasticity=-2, price_change_pct=10)
        self.assertAlmostEqual(scenario["new_units"], 82.6446, places=3)
        grid = price_scenario_grid(1000, 500, 100, -2, [-10, 0, 10])
        self.assertEqual(len(grid["scenarios"]), 3)
        self.assertEqual( optimal_price_constant_elasticity(500, -2)["price_cents"], 1000 )
        self.assertFalse(optimal_price_constant_elasticity(500, -0.5)["reachable"])
        discount = discount_impact(1000, 500, 1000, 100, elasticity=-2)
        self.assertEqual(discount["new_price_cents"], 900)
        self.assertAlmostEqual(discount["volume_change_pct"], 20.0)

    def test_expiry_risk_and_writeoff(self):
        risk = expiry_risk(100, 500, days_to_expiry=10, daily_demand=5)
        self.assertEqual(risk["expected_sellable_units"], 50)
        self.assertEqual(risk["expected_writeoff_units"], 50)
        self.assertEqual(risk["expected_writeoff_cents"], 25000)
        expired = expiry_risk(10, 500, days_to_expiry=-1, daily_demand=5)
        self.assertEqual(expired["risk"], "expired")
        self.assertEqual(expired["expected_writeoff_cents"], 5000)
        undated = expiry_risk(10, 500, days_to_expiry=None, daily_demand=0)
        self.assertEqual(undated["expected_writeoff_units"], 0)

    def test_supplier_reliability(self):
        result = supplier_reliability([ {"lead_days": 5, "promised_days": 7, "fill_rate": 1.0},
            {"lead_days": 9, "promised_days": 7, "fill_rate": 0.8}, ])
        self.assertEqual(result["lead_time_mean_days"], 7)
        self.assertEqual(result["on_time_rate"], 0.5)
        self.assertAlmostEqual(result["fill_rate"], 0.9)
        self.assertEqual(result["average_late_days"], 1.0)
        self.assertIsNotNone(result["reliability_score"])
        self.assertEqual(supplier_reliability([])["grade"], "unrated")

    def test_lost_sales_turnover_and_gmroi(self):
        lost = lost_sales_estimate(5, 10, 900, 500, recovery_rate=0.25)
        self.assertEqual(lost["lost_units"], 50)
        self.assertEqual(lost["unrecovered_units"], 37.5)
        self.assertEqual(lost["lost_revenue_cents"], 33750)
        self.assertEqual(lost["lost_margin_cents"], 15000)
        turnover = inventory_turnover(1200, 100, period_days=365)
        self.assertEqual(turnover["annualised_turnover"], 12)
        self.assertAlmostEqual(turnover["days_inventory"], 30.4167, places=3)
        self.assertEqual(gmroi(500, 1000), 0.5)

    def test_target_variance_directions(self):
        higher = target_variance(120, 100, "higher")
        self.assertTrue(higher["favourable"])
        self.assertEqual(higher["variance_pct"], 20)
        lower = target_variance(80, 100, "lower")
        self.assertTrue(lower["favourable"])
        self.assertEqual(lower["attainment_pct"], 125)
        self.assertFalse(target_variance(120, 100, "lower")["favourable"])

    def test_anomaly_detection(self):
        flags = mad_anomalies([10] * 20 + [100])
        self.assertEqual(flags[-1]["index"], 20)
        spikes = shrinkage_spikes([1, 1, 1, 1, 1, 1, 30])
        self.assertTrue(any(item["index"] == 6 for item in spikes))
        shifts = cusum_shifts([10] * 20 + [30] * 20, threshold=3)
        self.assertTrue(shifts)

    def test_cohort_profitability(self):
        rows = [ {"cohort": "2026-01", "order_id": 1, "customer_id": 1,
             "revenue_cents": 1000, "cogs_cents": 600, "units": 2, "collected_cents": 1000},
            {"cohort": "2026-01", "order_id": 2, "customer_id": 1,
             "revenue_cents": 500, "cogs_cents": 300, "units": 1, "collected_cents": 250},
            {"cohort": "2026-02", "order_id": 3, "customer_id": 2,
             "revenue_cents": 2000, "cogs_cents": 1000, "units": 4, "collected_cents": 2000}, ]
        result = cohort_profitability(rows)
        january = [row for row in result if row["group"] == "2026-01"][0]
        self.assertEqual(january["orders"], 2)
        self.assertEqual(january["repeat_rate"], 1.0)
        self.assertEqual(january["gross_margin_cents"], 600)

    def test_alert_rules_and_dedupe(self):
        self.assertTrue(evaluate_alert_rule(11, "gt", 10))
        self.assertFalse(evaluate_alert_rule(10, "gt", 10))
        self.assertTrue(evaluate_alert_rule(10, "lte", 10))
        fingerprint = alert_fingerprint(1, 2, "revenue_cents")
        self.assertEqual(fingerprint, alert_fingerprint(1, 2, "revenue_cents"))
        self.assertNotEqual(fingerprint, alert_fingerprint(2, 2, "revenue_cents"))
        now_value = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        existing = {"status": "open", "last_seen_at": "2026-12-21 11:00:00"}
        self.assertEqual(alert_dedupe_decision(existing, now_value, 24), "suppress")
        self.assertEqual(alert_dedupe_decision(existing, now_value, 0), "refresh")
        self.assertEqual(alert_dedupe_decision(None, now_value, 24), "create")

    def test_export_helpers_escape_formulas(self):
        csv_text = rows_to_csv([{"sku": "=cmd", "units": 3}, {"sku": "B", "extra": 1}])
        self.assertIn("'=cmd", csv_text)
        self.assertIn("extra", csv_text.splitlines()[0])
        json_text = rows_to_json([{"sku": "A"}], {"kind": "planning"})
        self.assertIn('"kind": "planning"', json_text)


class AnalyticsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(os.path.join(self.tmp.name, "analytics.db"))
        _, data, _ = self.app.register( {"org_name": "Analytics Stores", "name": "Owner",
             "email": "owner@example.com", "password": "StrongPass123", "tax_bps": 0},
            {"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "tests"}, )
        self.ctx = {"user_id": data["user"]["id"], "org_id": data["org"]["id"],
                    "role": "owner", "scopes": ["read", "write", "admin"]}
        self.service = AnalyticsService(self.app)
        warehouse_fields = [("name", "text", True), ("code", "text", True), ("address", "text", False)]
        self.warehouse = self.app.create_simple(
            self.ctx, "warehouses", {"name": "Main", "code": "MAIN"}, warehouse_fields )
        self.supplier = self.app.create_simple( self.ctx, "suppliers", {"name": "Supplier"},
            [("name", "text", True), ("email", "text", False)], )
        self.customer = self.app.create_simple( self.ctx, "customers", {"name": "Clinic"},
            [("name", "text", True), ("email", "text", False)], )
        product_fields = [ ("sku", "text", True), ("name", "text", True),
            ("category", "text", False), ("cost_cents", "int", False),
            ("price_cents", "int", False), ("reorder_level", "int", False), ("track_expiry", "bool", False), ]
        self.product_a = self.app.create_simple( self.ctx, "products",
            {"sku": "MEDA", "name": "Medicine A", "category": "Medicine",
             "cost_cents": 500, "price_cents": 900, "reorder_level": 5, "track_expiry": True}, product_fields, )
        self.product_b = self.app.create_simple( self.ctx, "products",
            {"sku": "FOODB", "name": "Food B", "category": "Food",
             "cost_cents": 100, "price_cents": 150, "reorder_level": 5}, product_fields, )
        expiry = (date.today() + timedelta(days=5)).isoformat()
        self.batch_a = self.app.receive_stock(self.ctx, { "product_id": self.product_a["id"],
            "warehouse_id": self.warehouse["id"], "qty": 100, "lot": "LOTA", "expiry_date": expiry, })
        self.app.receive_stock(self.ctx, { "product_id": self.product_b["id"],
            "warehouse_id": self.warehouse["id"], "qty": 50, "lot": "LOTB", })
        self.sell(self.product_a["id"], 20)
        self.sell(self.product_b["id"], 10)
        po = self.app.create_purchase_order(self.ctx, { "supplier_id": self.supplier["id"],
            "warehouse_id": self.warehouse["id"], "expected_date": (date.today() + timedelta(days=7)).isoformat(),
            "lines": [{"product_id": self.product_a["id"], "qty": 30, "unit_cost_cents": 480}], })
        self.app.receive_purchase_order(self.ctx, po["id"], { "lines": [{"line_id": po["lines"][0]["id"], "qty": 10,
                       "lot": "POLOT", "expiry_date": (date.today() + timedelta(days=90)).isoformat()}]
        })
        self.app.adjust_stock(self.ctx, { "batch_id": self.batch_a["batch_id"], "delta": -2, "reason": "damaged", })

    def tearDown(self):
        self.tmp.cleanup()

    def sell(self, product_id, qty):
        order = self.app.create_sales_order(self.ctx, { "customer_id": self.customer["id"],
            "warehouse_id": self.warehouse["id"], "lines": [{"product_id": product_id, "qty": qty}], })
        shipped = self.app.ship_sales_order(self.ctx, order["id"])
        self.app.record_payment(self.ctx, order["id"], { "amount_cents": shipped["total_cents"], "method": "transfer",
            "reference": "PAY" + str(order["id"]), })
        return shipped

    def call(self, method, path, body=None, query=None, ctx=None):
        return self.service.handle(ctx or self.ctx, method, path, query or {}, body or {})

    def test_schema_is_idempotent(self):
        self.app.db.connect().executescript(SCHEMA)
        AnalyticsService(self.app)
        tables = {row["name"] for row in self.app.db.query( "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        self.assertIn("analytics_alerts", tables)
        self.assertIn("analytics_report_runs", tables)

    def test_demand_history_from_movements(self):
        status, data = self.call("GET", "/api/analytics/demand", query={"days": ["30"]})
        self.assertEqual(status, 200)
        self.assertEqual(data["summary"]["total"], 30)
        self.assertEqual(data["items"][-1]["units"], 30)
        _, product_data = self.call( "GET", "/api/analytics/demand",
            query={"days": ["30"], "product_id": [str(self.product_a["id"])]}, )
        self.assertEqual(product_data["summary"]["total"], 20)

    def test_forecast_save_and_list(self):
        status, data = self.call("POST", "/api/analytics/forecast", {
            "product_id": self.product_a["id"], "days": 30, "horizon": 7,
            "method": "moving_average", "window": 7, "save": True, })
        self.assertEqual(status, 200)
        self.assertEqual(len(data["points"]), 7)
        self.assertIn("forecast_run_id", data)
        _, runs = self.call("GET", "/api/analytics/forecasts")
        self.assertEqual(runs["total"], 1)
        _, explicit = self.call("POST", "/api/analytics/forecast", {
            "series": [10, 12, 14], "method": "exponential_smoothing", "alpha": 0.5, "horizon": 1, })
        self.assertEqual(explicit["forecast"], [12.5])

    def test_planning_params_and_recommendations(self):
        status, params = self.call("POST", "/api/analytics/planning/params", {
            "product_id": self.product_a["id"], "lead_time_days": 5, "lead_time_sigma_days": 1, "service_level": 0.95,
            "order_cost_cents": 5000, "holding_rate_bps": 2500, "pack_size": 10, "minimum_order_qty": 20, })
        self.assertEqual(status, 200)
        self.assertEqual(params["pack_size"], 10)
        _, planning = self.call("GET", "/api/analytics/planning")
        item = [row for row in planning["items"]
                if row["product_id"] == self.product_a["id"]][0]
        self.assertEqual(item["available"], 88)
        self.assertEqual(item["on_order"], 20)
        self.assertEqual(item["lead_time_days"], 5)
        self.assertIn("reorder_point", item)
        self.assertIn("eoq", item)

    def test_classification_and_margin(self):
        _, classified = self.call("GET", "/api/analytics/classification")
        by_sku = {row["sku"]: row for row in classified["items"]}
        self.assertEqual(by_sku["MEDA"]["abc_class"], "A")
        self.assertIn(by_sku["MEDA"]["xyz_class"], ("X", "Y", "Z"))
        self.assertTrue(classified["matrix"])
        _, margin = self.call("GET", "/api/analytics/margin")
        self.assertEqual(margin["summary"]["revenue_cents"], 19500)
        self.assertEqual(margin["summary"]["cogs_cents"], 11000)
        self.assertEqual(margin["summary"]["gross_margin_cents"], 8500)

    def test_price_scenario_endpoint(self):
        _, data = self.call("POST", "/api/analytics/price_scenarios", {
            "product_id": self.product_a["id"], "elasticity": -2, "changes": [-10, 0, 10],
            "observed": {"old_price": 100, "new_price": 110, "old_qty": 100, "new_qty": 80}, })
        self.assertEqual(data["base_units"], 20)
        self.assertEqual(len(data["scenarios"]), 3)
        self.assertAlmostEqual(data["observed_elasticity"]["elasticity"], -2.3333, places=3)

    def test_ageing_expiry_writeoff(self):
        _, data = self.call("GET", "/api/analytics/ageing")
        self.assertGreater(data["summary"]["expected_writeoff_cents"], 0)
        self.assertTrue(data["age_summary"])
        self.assertTrue(data["expiry_summary"])
        lot = [row for row in data["items"] if row["lot"] == "LOTA"][0]
        self.assertEqual(lot["on_hand"], 78)
        self.assertGreater(lot["expected_writeoff_units"], 70)

    def test_supplier_reliability_endpoint(self):
        _, data = self.call("GET", "/api/analytics/suppliers")
        supplier = data["items"][0]
        self.assertEqual(supplier["orders"], 1)
        self.assertAlmostEqual(supplier["fill_rate"], 1 / 3, places=5)
        self.assertEqual(supplier["qty_ordered"], 30)
        self.assertEqual(supplier["qty_received"], 10)

    def test_stockout_estimate_and_list(self):
        _, estimate = self.call("POST", "/api/analytics/stockouts/estimate", {
            "product_id": self.product_a["id"], "stockout_days": 5, "daily_demand": 10, "recovery_rate": 0.25, })
        self.assertEqual(estimate["lost_margin_cents"], 15000)
        _, stockouts = self.call("GET", "/api/analytics/stockouts")
        self.assertIn("summary", stockouts)

    def test_kpis_targets_and_snapshots(self):
        _, report = self.call("GET", "/api/analytics/kpis", query={"days": ["30"]})
        self.assertEqual(report["values"]["revenue_cents"], 19500)
        self.assertEqual(report["values"]["units_sold"], 30)
        self.assertEqual(report["values"]["shrinkage_units"], 2)
        status, _ = self.call("POST", "/api/analytics/kpi_targets", {
            "metric": "revenue_cents", "target_value": 10000, "direction": "higher", })
        self.assertEqual(status, 201)
        _, with_target = self.call("GET", "/api/analytics/kpis", query={"days": ["30"]})
        revenue = [row for row in with_target["metrics"]
                   if row["metric"] == "revenue_cents"][0]
        self.assertTrue(revenue["favourable"])
        self.assertEqual(revenue["variance"], 9500)
        status, snapshot = self.call("POST", "/api/analytics/kpis/snapshots", {"days": 30})
        self.assertEqual(status, 201)
        self.assertGreater(snapshot["captured"], 5)
        _, snapshots = self.call("GET", "/api/analytics/kpis/snapshots")
        self.assertEqual(snapshots["total"], snapshot["captured"])

    def test_alert_lifecycle_and_deduplication(self):
        status, rule = self.call("POST", "/api/analytics/alert_rules", {
            "name": "Revenue watch", "metric": "revenue_cents",
            "operator": "gt", "threshold": 1000, "severity": "warning", "cooldown_hours": 24, })
        self.assertEqual(status, 201)
        _, first = self.call("POST", "/api/analytics/alerts/evaluate", {"days": 30})
        self.assertEqual(first["created"], 1)
        _, second = self.call("POST", "/api/analytics/alerts/evaluate", {"days": 30})
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["suppressed"], 1)
        _, alerts = self.call("GET", "/api/analytics/alerts", query={"status": ["open"]})
        self.assertEqual(alerts["total"], 1)
        alert_id = alerts["items"][0]["id"]
        _, acknowledged = self.call( "POST", "/api/analytics/alerts/" + str(alert_id) + "/acknowledge" )
        self.assertEqual(acknowledged["status"], "acknowledged")
        _, resolved = self.call( "POST", "/api/analytics/alerts/" + str(alert_id) + "/resolve" )
        self.assertEqual(resolved["status"], "resolved")
        _, third = self.call("POST", "/api/analytics/alerts/evaluate", {"days": 30})
        self.assertEqual(third["created"], 1)

    def test_alert_auto_resolves_when_condition_clears(self):
        _, rule = self.call("POST", "/api/analytics/alert_rules", {
            "name": "Shrinkage watch", "metric": "shrinkage_units",
            "operator": "gt", "threshold": 1, "cooldown_hours": 0, })
        self.call("POST", "/api/analytics/alerts/evaluate", {"days": 30})
        self.call("PATCH", "/api/analytics/alert_rules/" + str(rule["id"]), { "threshold": 100, })
        _, result = self.call("POST", "/api/analytics/alerts/evaluate", {"days": 30})
        self.assertEqual(result["resolved"], 1)
        _, alerts = self.call("GET", "/api/analytics/alerts", query={"status": ["resolved"]})
        self.assertEqual(alerts["total"], 1)

    def test_report_definitions_runs_and_exports(self):
        status, definition = self.call("POST", "/api/analytics/reports/definitions", {
            "name": "Planning csv", "kind": "planning", "format": "csv", "params": {"days": 90}, })
        self.assertEqual(status, 201)
        status, run = self.call( "POST", "/api/analytics/reports/definitions/" + str(definition["id"]) + "/run", )
        self.assertEqual(status, 201)
        self.assertEqual(run["format"], "csv")
        self.assertGreaterEqual(run["row_count"], 2)
        _, exported = self.call( "GET", "/api/analytics/reports/runs/" + str(run["id"]) + "/export" )
        self.assertEqual(exported["content_type"], "text/csv")
        self.assertIn("MEDA", exported["csv"])
        _, json_run = self.call("POST", "/api/analytics/reports/run", {
            "kind": "kpis", "format": "json", "params": {"days": 30}, })
        _, json_export = self.call( "GET", "/api/analytics/reports/runs/" + str(json_run["id"]) + "/export" )
        self.assertIn("rows", json_export)
        _, runs = self.call("GET", "/api/analytics/reports/runs")
        self.assertEqual(runs["total"], 2)

    def test_cohorts_customer_and_product(self):
        _, customer = self.call( "GET", "/api/analytics/cohorts", query={"group_by": ["customer"]} )
        self.assertEqual(customer["items"][0]["group"], "Clinic")
        self.assertEqual(customer["items"][0]["orders"], 2)
        self.assertEqual(customer["items"][0]["repeat_rate"], 1.0)
        _, product = self.call( "GET", "/api/analytics/cohorts", query={"group_by": ["product"]} )
        groups = {row["group"] for row in product["items"]}
        self.assertEqual(groups, {"MEDA", "FOODB"})
        _, cohort = self.call("GET", "/api/analytics/cohorts")
        self.assertEqual(cohort["items"][0]["revenue_cents"], 19500)

    def test_anomalies_endpoint(self):
        _, data = self.call("GET", "/api/analytics/anomalies", query={"days": ["30"]})
        self.assertEqual(data["summary"]["shrinkage_units"], 2)
        self.assertGreaterEqual(data["summary"]["shrinkage_spikes"], 1)

    def test_overview_endpoint(self):
        status, data = self.call("GET", "/api/analytics/overview")
        self.assertEqual(status, 200)
        self.assertEqual(data["kpis"]["revenue_cents"], 19500)
        self.assertIn("planning_summary", data)
        self.assertIn("ageing_summary", data)

    def test_tenant_isolation(self):
        _, other, _ = self.app.register( {"org_name": "Other Stores", "name": "Other",
             "email": "other@example.com", "password": "StrongPass123"},
            {"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "tests"}, )
        other_ctx = {"user_id": other["user"]["id"], "org_id": other["org"]["id"],
                     "role": "owner", "scopes": ["read", "write", "admin"]}
        _, planning = self.call("GET", "/api/analytics/planning", ctx=other_ctx)
        self.assertEqual(planning["items"], [])
        with self.assertRaises(ApiError) as raised:
            self.call("POST", "/api/analytics/forecast", {"product_id": self.product_a["id"]}, ctx=other_ctx)
        self.assertEqual(raised.exception.status, 404)
        _, run = self.call("POST", "/api/analytics/reports/run", {"kind": "kpis", "format": "json"})
        with self.assertRaises(ApiError) as raised:
            self.call("GET", "/api/analytics/reports/runs/" + str(run["id"]), ctx=other_ctx)
        self.assertEqual(raised.exception.status, 404)

    def test_rbac_and_token_scope(self):
        viewer = dict(self.ctx, role="viewer", scopes=["read"])
        status, _ = self.call("GET", "/api/analytics/kpis", ctx=viewer)
        self.assertEqual(status, 200)
        with self.assertRaises(ApiError) as raised:
            self.call("POST", "/api/analytics/kpi_targets", {"metric": "orders", "target_value": 10}, ctx=viewer)
        self.assertEqual(raised.exception.status, 403)
        staff = dict(self.ctx, role="staff", scopes=["read", "write"])
        with self.assertRaises(ApiError):
            self.call("POST", "/api/analytics/alerts/evaluate", {}, ctx=staff)
        read_token = dict(self.ctx, role="manager", scopes=["read"])
        with self.assertRaises(ApiError):
            self.call("POST", "/api/analytics/reports/run", {"kind": "kpis"}, ctx=read_token)

    def test_handle_contract_variants(self):
        self.assertIsNone(self.service.handle( self.ctx, "GET", "/api/products", {}, {}
        ))
        self.assertIsNone(self.service.handle(self.ctx, "GET", "/api/analyticsx", {}, {}))
        status, _ = self.service.handle( "GET", "/api/analytics/kpis", {}, {}, self.ctx )
        self.assertEqual(status, 200)
        with self.assertRaises(ApiError) as raised:
            self.call("GET", "/api/analytics/unknown")
        self.assertEqual(raised.exception.status, 404)

    def test_audit_written_for_analytics_writes(self):
        self.call("POST", "/api/analytics/kpi_targets", {"metric": "orders", "target_value": 5})
        self.call("POST", "/api/analytics/reports/run", {"kind": "margin"})
        actions = {row["action"] for row in self.app.db.query(
            "SELECT action FROM audit_log WHERE org_id = ?", (self.ctx["org_id"],)
        )}
        self.assertIn("analytics.kpi_target_created", actions)
        self.assertIn("analytics.report_run_created", actions)
        self.assertTrue(self.app.verify_audit( dict(self.ctx, role="admin")
        )["valid"])

    def test_validation_errors(self):
        with self.assertRaises(ApiError) as raised:
            self.call("POST", "/api/analytics/forecast", {"series": [1, -2], "method": "moving_average"})
        self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(ApiError):
            self.call("POST", "/api/analytics/reports/definitions", {"name": "Bad", "kind": "unknown"})
        with self.assertRaises(ApiError):
            self.call("GET", "/api/analytics/demand", query={"days": ["0"]})


if __name__ == "__main__":
    unittest.main()
