# Analytics guide

StockVault analytics turns the stock ledger, sales orders, purchase orders and batches into demand forecasts, replenishment decisions, margin insight, expiry exposure, supplier scores, KPI tracking, alerts and saved reports. Money stays in integer cents. Rates, forecasts and probabilities are estimates and are returned as numbers that callers may round for display.

## Integration contract

The module is `stockvault/analytics.py`. It exports `SCHEMA` and `AnalyticsService`. The host application creates one service with the application object, adds `SCHEMA` to its migration path, authenticates the request, then delegates analytics routes to the service.

```python
from stockvault.analytics import AnalyticsService, SCHEMA

analytics = AnalyticsService(app)
result = analytics.handle(ctx, method, path, query, body)
```

`handle` returns a status and data tuple for paths under `/api/analytics`. It returns `None` for other paths so the host router can continue. It also accepts the host order `handle(method, path, query, body, ctx)`. When the context position holds a WSGI environ mapping, the service authenticates through the host application. Validation uses the host `clean_text`, `clean_int` and `ApiError` helpers. Role and token scope checks use `app.require`. Every analytics write is audited through `app.audit` inside the same database transaction.

The service also executes its own schema when constructed. The schema uses `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS`, so construction is safe on a database that already carries the analytics tables.

## Data definitions

1. Demand comes from movements with reason `sale_shipment`. Reserved stock that has not shipped is not counted as demand.
2. Daily demand series fill quiet days with zero. Weekly buckets start on Monday. Monthly buckets use calendar months.
3. Revenue in analytics excludes tax and line discounts. Cost of goods sold for shipped products comes from the batch cost on shipment movements.
4. Available stock is on hand minus active reservations. Inventory position adds units still on order from approved or partly received purchase orders.
5. Supplier lead time runs from purchase order creation to the first receipt movement. Fill rate is received units divided by ordered units.
6. Shrinkage counts negative adjustment and stocktake movements. The shrinkage rate divides shrinkage units by receipt and shipment units handled in the period.
7. Inventory turnover annualises cost of goods sold over the chosen period and uses current inventory value as the average inventory proxy. The KPI response states this limit plainly.
8. Product cohort profit allocates line cost at current catalogue cost. Customer and cohort month profit uses order cost of goods sold recorded at shipment.

## Forecasting

`POST /api/analytics/forecast` accepts a product, a warehouse, a history length, a horizon and a method. A caller may also send an explicit `series` for scenario work. Supported methods are `moving_average`, `weighted_moving_average`, `exponential_smoothing`, `holt`, `holt_winters`, `linear_trend` and `seasonal_naive`.

The response carries history, fitted values where the method produces them, point forecasts, dated forecast points, a confidence band, residual sigma, accuracy measures, trend direction and method detail. The band uses a normal approximation and widens with the square root of the forecast step. When a method needs more history than the series holds, the service falls back to exponential smoothing and names the method actually used in `method_used`. Sending `save` as true stores the run for staff and above. `GET /api/analytics/forecasts` lists saved runs.

Forecast accuracy reports mean absolute error, root mean square error, mean absolute percentage error, symmetric mean absolute percentage error, bias and tracking signal. Percentage error skips zero actuals rather than dividing by zero.

## Replenishment planning

`GET /api/analytics/planning` returns one row per active product with demand mean, demand sigma, lead time, safety stock, reorder point, stockout probability, expected shortage, days of cover, economic order quantity and a recommended order quantity. Urgency runs from critical to low and rows sort with the most urgent first.

Safety stock uses the combined demand and lead time variance formula. Lead time demand variance equals lead time multiplied by daily demand variance, plus squared daily mean multiplied by lead time variance. The service level converts to a normal z value through an inverse normal function. Reorder point equals mean lead time demand plus safety stock. Economic order quantity uses annual demand, order cost and holding cost per unit. Holding cost per unit comes from product cost multiplied by the holding rate.

`POST /api/analytics/planning/params` saves lead time, lead time sigma, service level, order cost, holding rate, minimum order quantity and pack size for a product, optionally for one warehouse. Warehouse specific values win over product wide values. Recommended quantities respect pack size and minimum order quantity, and pipeline stock already on order counts toward inventory position. Pure helpers also cover order up to levels for review period ordering, quantity discount tier choice and fill rate estimation.

## Classification and margin

`GET /api/analytics/classification` builds ABC classes from revenue, cost, units or margin share and XYZ classes from demand coefficient of variation. A items carry the bulk of value. X demand is steady, Y demand varies and Z demand is erratic. Each row carries a combined class and a plain policy suggestion. The response includes the full matrix counts and values.

`GET /api/analytics/margin` returns catalogue margin, markup, actual revenue, actual cost, gross profit, actual margin percent and gross margin return on inventory per product. Pure helpers cover target margin pricing, break even units, discount impact and contribution.

## Price elasticity scenarios

`POST /api/analytics/price_scenarios` takes a product or explicit price and cost, base units, elasticity and a list of price change percentages. Demand responds under a constant elasticity model. Each scenario returns new price, new units, revenue, gross profit and change against the current position. The response names the best profit and best revenue scenarios in the grid and gives the constant elasticity optimal price when demand is elastic enough for a finite optimum. Callers may send observed old and new price and quantity values to compute arc or simple elasticity from real trading history.

## Ageing and expiry exposure

`GET /api/analytics/ageing` lists every batch with stock on hand. Each batch carries age in days, an age bucket, expiry date, days to expiry, an expiry bucket and expected writeoff exposure. Expected sellable units equal daily demand multiplied by days left before expiry, capped at batch quantity. Expected writeoff units are the remainder. Expired batches are fully exposed. Undated batches carry no expiry exposure in this model and still appear in age summaries. Summaries total value, expired value, expected writeoff units and expected writeoff cents.

## Suppliers and stockouts

`GET /api/analytics/suppliers` scores each supplier from punctuality, fill rate and lead time consistency. Missing promised dates drop the punctuality component and the remaining weights renormalise, so a supplier is not punished for data the business never recorded. Grades run from excellent to poor, with unrated for suppliers without usable orders.

`GET /api/analytics/stockouts` lists out of stock and low stock products with estimated lost revenue and lost margin over an assumed stockout length. `POST /api/analytics/stockouts/estimate` runs the same estimate for one product or explicit inputs. A recovery rate models demand recaptured through substitution or later purchase.

## KPIs, targets and snapshots

`GET /api/analytics/kpis` computes revenue, cost, gross margin, margin percent, inventory value, turnover, days inventory, units sold, orders, average order value, collection rate, outstanding balance, shrinkage, stockout rate, expiring value, purchases, supplier fill rate and gross margin return on inventory.

`POST /api/analytics/kpi_targets` saves a target with a higher or lower direction for a period label. KPI responses then carry variance, variance percent, attainment and a favourable flag that respects direction. `POST /api/analytics/kpis/snapshots` captures current values with their targets for later comparison. `GET /api/analytics/kpis/snapshots` lists captures, optionally filtered by metric. Target deletion needs admin.

## Alerts

`POST /api/analytics/alert_rules` creates a rule over a named metric with an operator, threshold, severity and cooldown. `GET /api/analytics/alert_rules` lists rules and the metric names currently available for rules. Alert metrics include every KPI plus low stock count, critical stock count, recommended order units, writeoff exposure, expired value and maximum stockout probability.

`POST /api/analytics/alerts/evaluate` checks every active rule. A triggered rule creates one live alert per fingerprint. Re evaluation inside the cooldown suppresses duplicates. Re evaluation after the cooldown refreshes the same alert and raises its occurrence count. When the condition clears, evaluation resolves the live alert. `GET /api/analytics/alerts` lists alerts by severity and recency with status and severity filters. Acknowledgement and resolution endpoints need manager. Acknowledged alerts still deduplicate against the same fingerprint until resolved.

## Cohorts and anomalies

`GET /api/analytics/cohorts` groups profitability by cohort month, customer, product, category or warehouse. Cohort month is the month of the customer first order. Rows carry orders, customers, repeat customers, repeat rate, revenue, cost, gross margin, margin percent, units, average order value, revenue per customer and collection rate.

`GET /api/analytics/anomalies` flags shrinkage spikes through median absolute deviation and interquartile range fences, demand spikes per product through the same robust methods, and demand level shifts through a two sided cumulative sum. Robust methods are used because a single huge day should not inflate the baseline enough to hide itself.

## Saved reports and export

Report kinds are `demand`, `planning`, `classification`, `margin`, `ageing`, `suppliers`, `kpis`, `cohorts`, `anomalies` and `stockouts`. `POST /api/analytics/reports/definitions` saves a named definition with kind, format and simple parameters. Definitions can be updated by manager and deleted by admin. `POST /api/analytics/reports/definitions/ID/run` runs a saved definition. `POST /api/analytics/reports/run` runs an ad hoc report. Running a report needs staff because it writes a stored run.

Each run stores row count, parameters, content and a SHA256 content hash. `GET /api/analytics/reports/runs` lists runs. `GET /api/analytics/reports/runs/ID` returns one run with content. `GET /api/analytics/reports/runs/ID/export` returns stored CSV in the host CSV response shape, or parsed JSON with run id and content hash. CSV export escapes leading formula characters so spreadsheet applications treat cell text as text. Exports above two megabytes are rejected with status 413.

## Route summary

```text
GET  /api/analytics/overview
GET  /api/analytics/demand
POST /api/analytics/forecast
GET  /api/analytics/forecasts
GET  /api/analytics/planning
POST /api/analytics/planning/params
GET  /api/analytics/classification
GET  /api/analytics/margin
POST /api/analytics/price_scenarios
GET  /api/analytics/ageing
GET  /api/analytics/suppliers
GET  /api/analytics/stockouts
POST /api/analytics/stockouts/estimate
GET  /api/analytics/kpis
GET  /api/analytics/kpi_targets
POST /api/analytics/kpi_targets
DELETE /api/analytics/kpi_targets/ID
POST /api/analytics/kpis/snapshots
GET  /api/analytics/kpis/snapshots
GET  /api/analytics/alert_rules
POST /api/analytics/alert_rules
PATCH /api/analytics/alert_rules/ID
POST /api/analytics/alerts/evaluate
GET  /api/analytics/alerts
POST /api/analytics/alerts/ID/acknowledge
POST /api/analytics/alerts/ID/resolve
GET  /api/analytics/cohorts
GET  /api/analytics/anomalies
GET  /api/analytics/reports/definitions
POST /api/analytics/reports/definitions
PATCH /api/analytics/reports/definitions/ID
DELETE /api/analytics/reports/definitions/ID
POST /api/analytics/reports/definitions/ID/run
POST /api/analytics/reports/run
GET  /api/analytics/reports/runs
GET  /api/analytics/reports/runs/ID
GET  /api/analytics/reports/runs/ID/export
```

## Roles and tenant safety

Viewer reads analytics. Staff saves forecast runs and runs reports. Manager saves planning parameters, KPI targets, snapshots, alert rules and report definitions, and evaluates, acknowledges and resolves alerts. Admin deletes targets and report definitions. Token scopes apply on top of role through the host require helper, so a read scope token cannot write even when the member role is manager.

Every query scopes by organisation. Product and warehouse references resolve inside the caller organisation and return 404 for records owned by another organisation. Analytics tables carry organisation foreign keys with cascade delete. Alert fingerprints include the organisation id. Report runs, snapshots, targets, rules and forecast runs are only readable inside their own organisation.

## Limits worth knowing

Forecasts assume the recent demand pattern continues. Promotions, price changes, seasonality shifts and supply shocks are not inferred from outside data. Safety stock assumes demand and lead time are roughly normal and independent. Writeoff exposure assumes demand continues at the observed daily rate and that expiry first picking holds. Elasticity scenarios are only as honest as the elasticity supplied. These limits are stated so decisions rest on measured numbers rather than false precision.
