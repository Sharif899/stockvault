"""StockVault analytics.

The module has two layers. Pure functions carry the mathematics and can be
tested against known answers without a database. AnalyticsService reads the
existing StockVault tables, applies tenant scope and role checks through the
host application, writes only analytics owned tables, and audits every write.

Money stays in integer cents at rest. Rates and forecasts are floats because
they are estimates rather than ledger amounts. Demand comes from shipped sale
movements, which is the same immutable ledger that drives stock balances.
"""

import csv
import hashlib
import io
import json
import math
import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from .app import ApiError, clean_int, clean_text


SCHEMA = r"""CREATE TABLE IF NOT EXISTS analytics_planning_params( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE, warehouse_id INTEGER REFERENCES warehouses(id) ON DELETE CASCADE, lead_time_days REAL NOT NULL DEFAULT 7 CHECK(lead_time_days >= 0), lead_time_sigma_days REAL NOT NULL DEFAULT 0 CHECK(lead_time_sigma_days >= 0), service_level REAL NOT NULL DEFAULT 0.95 CHECK(service_level > 0 AND service_level < 1), order_cost_cents INTEGER NOT NULL DEFAULT 0 CHECK(order_cost_cents >= 0), holding_rate_bps INTEGER NOT NULL DEFAULT 2500 CHECK(holding_rate_bps >= 0 AND holding_rate_bps <= 10000), minimum_order_qty INTEGER NOT NULL DEFAULT 0 CHECK(minimum_order_qty >= 0), pack_size INTEGER NOT NULL DEFAULT 1 CHECK(pack_size >= 1), created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, product_id, warehouse_id) );
CREATE TABLE IF NOT EXISTS analytics_kpi_targets( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, metric TEXT NOT NULL, target_value REAL NOT NULL, direction TEXT NOT NULL DEFAULT 'higher' CHECK(direction IN ('higher','lower')), period_label TEXT NOT NULL DEFAULT 'current', active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, metric, period_label) );
CREATE TABLE IF NOT EXISTS analytics_kpi_snapshots( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, metric TEXT NOT NULL, value REAL NOT NULL, target_value REAL, variance_value REAL, variance_pct REAL, favourable INTEGER, period_start TEXT NOT NULL, period_end TEXT NOT NULL, captured_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS analytics_alert_rules( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL, metric TEXT NOT NULL, operator TEXT NOT NULL CHECK(operator IN ('gt','gte','lt','lte','eq','ne')), threshold REAL NOT NULL, severity TEXT NOT NULL DEFAULT 'warning' CHECK(severity IN ('info','warning','critical')), cooldown_hours INTEGER NOT NULL DEFAULT 24 CHECK(cooldown_hours >= 0 AND cooldown_hours <= 8760), active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, name) );
CREATE TABLE IF NOT EXISTS analytics_alerts( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, rule_id INTEGER REFERENCES analytics_alert_rules(id) ON DELETE SET NULL, fingerprint TEXT NOT NULL, metric TEXT NOT NULL, title TEXT NOT NULL, severity TEXT NOT NULL CHECK(severity IN ('info','warning','critical')), status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','acknowledged','resolved')), observed_value REAL, threshold_value REAL, details TEXT NOT NULL DEFAULT '{}', occurrence_count INTEGER NOT NULL DEFAULT 1 CHECK(occurrence_count >= 1), first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, acknowledged_by INTEGER REFERENCES users(id), acknowledged_at TEXT, resolved_by INTEGER REFERENCES users(id), resolved_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE UNIQUE INDEX IF NOT EXISTS idx_analytics_alert_live ON analytics_alerts(org_id, fingerprint) WHERE status IN ('open','acknowledged');
CREATE TABLE IF NOT EXISTS analytics_report_definitions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL, kind TEXT NOT NULL, format TEXT NOT NULL DEFAULT 'json' CHECK(format IN ('json','csv')), params TEXT NOT NULL DEFAULT '{}', active INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, name) );
CREATE TABLE IF NOT EXISTS analytics_report_runs( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, definition_id INTEGER REFERENCES analytics_report_definitions(id) ON DELETE SET NULL, kind TEXT NOT NULL, format TEXT NOT NULL CHECK(format IN ('json','csv')), params TEXT NOT NULL DEFAULT '{}', row_count INTEGER NOT NULL DEFAULT 0 CHECK(row_count >= 0), content TEXT NOT NULL, content_hash TEXT NOT NULL, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS analytics_forecast_runs( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, product_id INTEGER REFERENCES products(id) ON DELETE SET NULL, warehouse_id INTEGER REFERENCES warehouses(id) ON DELETE SET NULL, method TEXT NOT NULL, horizon INTEGER NOT NULL CHECK(horizon >= 1), params TEXT NOT NULL DEFAULT '{}', result TEXT NOT NULL, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE INDEX IF NOT EXISTS idx_analytics_params_org_product ON analytics_planning_params(org_id, product_id, warehouse_id);
CREATE INDEX IF NOT EXISTS idx_analytics_snapshots_org_metric ON analytics_kpi_snapshots(org_id, metric, created_at);
CREATE INDEX IF NOT EXISTS idx_analytics_alerts_org_status ON analytics_alerts(org_id, status, severity, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_analytics_runs_org_created ON analytics_report_runs(org_id, created_at);
CREATE INDEX IF NOT EXISTS idx_analytics_forecasts_org_product ON analytics_forecast_runs(org_id, product_id, created_at);"""


REPORT_KINDS = ( "demand", "planning", "classification", "margin", "ageing", "suppliers", "kpis",
    "cohorts", "anomalies", "stockouts", )

KPI_METRICS = ( "revenue_cents", "cogs_cents", "gross_margin_cents",
    "gross_margin_pct", "inventory_value_cents", "inventory_turnover", "days_inventory",
    "units_sold", "orders", "average_order_value_cents", "collection_rate_pct",
    "outstanding_cents", "shrinkage_units", "shrinkage_value_cents", "shrinkage_rate_pct",
    "stockout_skus", "stockout_rate_pct", "expiring_value_cents", "purchase_cents", "supplier_fill_rate_pct", "gmroi", )

ALERT_OPERATORS = ("gt", "gte", "lt", "lte", "eq", "ne")
SEVERITIES = ("info", "warning", "critical")
FORECAST_METHODS = ( "moving_average", "weighted_moving_average", "exponential_smoothing",
    "holt", "holt_winters", "linear_trend", "seasonal_naive", )


def _finite_number(value, field):
    """Return value as a float or raise the host validation error."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(422, field + " must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ApiError(422, field + " must be finite")
    return number


def clean_number(value, field, minimum=None, maximum=None):
    number = _finite_number(value, field)
    if minimum is not None and number < minimum:
        raise ApiError(422, field + " is below the allowed minimum")
    if maximum is not None and number > maximum:
        raise ApiError(422, field + " is too large")
    return number


def clean_series(value, field="series", minimum=0.0, maximum=1_000_000_000.0, max_len=5000):
    if not isinstance(value, list) or not value:
        raise ApiError(422, field + " must be a nonempty list")
    if len(value) > max_len:
        raise ApiError(422, field + " is too long")
    return [clean_number(item, field, minimum, maximum) for item in value]


def _series(values, field="series"):
    if values is None:
        raise ValueError(field + " is required")
    series = [float(item) for item in values]
    if not series:
        raise ValueError(field + " must not be empty")
    if any(not math.isfinite(item) for item in series):
        raise ValueError(field + " must contain finite numbers")
    return series


def mean(values):
    series = _series(values)
    return sum(series) / len(series)


def median(values):
    series = sorted(_series(values))
    middle = len(series) // 2
    if len(series) % 2:
        return series[middle]
    return (series[middle - 1] + series[middle]) / 2.0


def quantile(values, probability):
    """Linear interpolated quantile, matching the common type 7 method."""
    if probability < 0 or probability > 1:
        raise ValueError("probability must be between 0 and 1")
    series = sorted(_series(values))
    if len(series) == 1:
        return series[0]
    position = probability * (len(series) - 1)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return series[lower]
    weight = position - lower
    return series[lower] * (1.0 - weight) + series[upper] * weight


def variance(values, sample=False):
    series = _series(values)
    if sample and len(series) < 2:
        return 0.0
    centre = mean(series)
    divisor = len(series) - 1 if sample else len(series)
    return sum((item - centre) ** 2 for item in series) / divisor


def stdev(values, sample=False):
    return math.sqrt(variance(values, sample=sample))


def coefficient_of_variation(values):
    series = _series(values)
    centre = mean(series)
    if centre == 0:
        return 0.0 if stdev(series) == 0 else math.inf
    return stdev(series) / abs(centre)


def series_summary(values):
    series = _series(values)
    centre = mean(series)
    deviation = stdev(series)
    return { "count": len(series), "total": sum(series), "mean": centre,
        "median": median(series), "minimum": min(series), "maximum": max(series), "variance": variance(series),
        "stdev": deviation, "sample_stdev": stdev(series, sample=True),
        "coefficient_of_variation": coefficient_of_variation(series), "zero_periods": sum(1 for item in series if item == 0),
        "zero_share": sum(1 for item in series if item == 0) / len(series), "q1": quantile(series, 0.25),
        "q3": quantile(series, 0.75), }


def moving_average(values, window):
    series = _series(values)
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window must be a positive whole number")
    if window > len(series):
        raise ValueError("window cannot exceed the series length")
    output = []
    running = sum(series[:window])
    output.append(running / window)
    for index in range(window, len(series)):
        running += series[index] - series[index - window]
        output.append(running / window)
    return output


def weighted_moving_average(values, weights):
    """Weights run oldest to newest and apply to the trailing window."""
    series = _series(values)
    clean_weights = _series(weights, "weights")
    if any(weight < 0 for weight in clean_weights):
        raise ValueError("weights must not be negative")
    total_weight = sum(clean_weights)
    if total_weight <= 0:
        raise ValueError("weights must sum above zero")
    window = len(clean_weights)
    if window > len(series):
        raise ValueError("weights cannot exceed the series length")
    output = []
    for end in range(window, len(series) + 1):
        chunk = series[end - window:end]
        output.append( sum(value * weight for value, weight in zip(chunk, clean_weights))
            / total_weight )
    return output


def exponential_smoothing(values, alpha=0.3, horizon=1):
    """Simple exponential smoothing with the first value as opening level."""
    series = _series(values)
    if not 0 < alpha <= 1:
        raise ValueError("alpha must be above 0 and at most 1")
    if horizon < 1:
        raise ValueError("horizon must be positive")
    level = series[0]
    fitted = [level]
    residuals = []
    for value in series[1:]:
        fitted.append(level)
        residuals.append(value - level)
        level = alpha * value + (1.0 - alpha) * level
    return { "level": level, "fitted": fitted, "residuals": residuals, "forecast": [level for _ in range(horizon)], }


def holt_forecast(values, alpha=0.4, beta=0.2, horizon=1):
    """Holt linear trend method. Beta smooths the trend component."""
    series = _series(values)
    if len(series) < 2:
        raise ValueError("holt needs at least two points")
    if not 0 < alpha <= 1 or not 0 <= beta <= 1:
        raise ValueError("alpha and beta are out of range")
    if horizon < 1:
        raise ValueError("horizon must be positive")
    level = series[0]
    trend = series[1] - series[0]
    fitted = [level]
    residuals = []
    for value in series[1:]:
        prediction = level + trend
        fitted.append(prediction)
        residuals.append(value - prediction)
        previous_level = level
        level = alpha * value + (1.0 - alpha) * prediction
        trend = beta * (level - previous_level) + (1.0 - beta) * trend
    return { "level": level, "trend": trend, "fitted": fitted,
        "residuals": residuals, "forecast": [max(0.0, level + trend * step) for step in range(1, horizon + 1)], }


def linear_trend(values):
    """Ordinary least squares against period index starting at zero."""
    series = _series(values)
    count = len(series)
    if count == 1:
        return {"slope": 0.0, "intercept": series[0], "r_squared": 1.0, "fitted": series[:], "residuals": [0.0]}
    x_mean = (count - 1) / 2.0
    y_mean = mean(series)
    denominator = sum((index - x_mean) ** 2 for index in range(count))
    slope = sum( (index - x_mean) * (value - y_mean)
        for index, value in enumerate(series)
    ) / denominator
    intercept = y_mean - slope * x_mean
    fitted = [intercept + slope * index for index in range(count)]
    residuals = [value - fit for value, fit in zip(series, fitted)]
    total_ss = sum((value - y_mean) ** 2 for value in series)
    residual_ss = sum(item * item for item in residuals)
    r_squared = 1.0 if total_ss == 0 else max(0.0, 1.0 - residual_ss / total_ss)
    return { "slope": slope, "intercept": intercept, "r_squared": r_squared, "fitted": fitted, "residuals": residuals, }


def trend_direction(values, flat_tolerance=0.01):
    """Classify slope relative to the series mean."""
    series = _series(values)
    slope = linear_trend(series)["slope"]
    scale = abs(mean(series))
    relative = slope / scale if scale else slope
    if abs(relative) <= flat_tolerance:
        return "flat"
    return "rising" if slope > 0 else "falling"


def seasonal_indices(values, period):
    """Multiplicative seasonal indices normalised to average one."""
    series = _series(values)
    if isinstance(period, bool) or not isinstance(period, int) or period < 2:
        raise ValueError("period must be a whole number of at least 2")
    if len(series) < period:
        raise ValueError("series is shorter than one season")
    overall = mean(series)
    if overall == 0:
        return [1.0 for _ in range(period)]
    buckets = [[] for _ in range(period)]
    for index, value in enumerate(series):
        buckets[index % period].append(value)
    indices = [mean(bucket) / overall if bucket else 1.0 for bucket in buckets]
    normaliser = mean(indices)
    if normaliser:
        indices = [item / normaliser for item in indices]
    return indices


def deseasonalise(values, period):
    series = _series(values)
    indices = seasonal_indices(series, period)
    return [ value / indices[index % period] if indices[index % period] else value
        for index, value in enumerate(series) ]


def seasonal_naive_forecast(values, period, horizon):
    series = _series(values)
    if period < 1 or horizon < 1:
        raise ValueError("period and horizon must be positive")
    if len(series) < period:
        raise ValueError("series is shorter than one season")
    season = series[-period:]
    return [season[index % period] for index in range(horizon)]


def holt_winters_forecast(values, period=7, alpha=0.3, beta=0.1, gamma=0.2, horizon=7):
    """Additive Holt Winters for series holding at least two full seasons."""
    series = _series(values)
    if period < 2:
        raise ValueError("period must be at least 2")
    if len(series) < 2 * period:
        raise ValueError("holt winters needs two full seasons")
    if not 0 < alpha <= 1 or not 0 <= beta <= 1 or not 0 <= gamma <= 1:
        raise ValueError("smoothing factors are out of range")
    first = mean(series[:period])
    second = mean(series[period:2 * period])
    level = first
    trend = (second - first) / period
    seasonal = [series[index] - first for index in range(period)]
    fitted = []
    residuals = []
    for index, value in enumerate(series):
        slot = index % period
        prediction = level + trend + seasonal[slot]
        fitted.append(prediction)
        residuals.append(value - prediction)
        previous_level = level
        level = alpha * (value - seasonal[slot]) + (1.0 - alpha) * (level + trend)
        trend = beta * (level - previous_level) + (1.0 - beta) * trend
        seasonal[slot] = gamma * (value - level) + (1.0 - gamma) * seasonal[slot]
    forecast = []
    for step in range(1, horizon + 1):
        slot = (len(series) + step - 1) % period
        forecast.append(max(0.0, level + trend * step + seasonal[slot]))
    return { "level": level, "trend": trend, "seasonal": seasonal, "fitted": fitted, "residuals": residuals, "forecast": forecast, }


def normal_cdf(value):
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def normal_pdf(value):
    return math.exp(-0.5 * value * value) / math.sqrt(2.0 * math.pi)


def inverse_normal(probability):
    """Acklam approximation refined by one Newton step."""
    if not 0 < probability < 1:
        raise ValueError("probability must be between 0 and 1")
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285984469534e+02, 1.383577518672690e+02,
         -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00,
         4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00)
    low = 0.02425
    high = 1.0 - low
    if probability < low:
        q = math.sqrt(-2.0 * math.log(probability))
        estimate = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    elif probability <= high:
        q = probability - 0.5
        r = q * q
        estimate = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
            (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - probability))
        estimate = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    error = normal_cdf(estimate) - probability
    density = normal_pdf(estimate)
    if density:
        estimate -= error / density
    return estimate


def service_level_z(service_level):
    if not 0 < service_level < 1:
        raise ValueError("service level must be between 0 and 1")
    return inverse_normal(service_level)


def forecast_accuracy(actual, forecast):
    actual_series = _series(actual, "actual")
    forecast_series = _series(forecast, "forecast")
    if len(actual_series) != len(forecast_series):
        raise ValueError("actual and forecast must have the same length")
    errors = [a - f for a, f in zip(actual_series, forecast_series)]
    absolute = [abs(item) for item in errors]
    mae = mean(absolute)
    rmse = math.sqrt(mean([item * item for item in errors]))
    percentage = [ abs(error) / abs(value) * 100.0
        for value, error in zip(actual_series, errors) if value != 0 ]
    symmetric = [ 200.0 * abs(error) / (abs(value) + abs(prediction))
        for value, prediction, error in zip(actual_series, forecast_series, errors)
        if abs(value) + abs(prediction) > 0 ]
    bias = mean(errors)
    return { "count": len(errors), "mae": mae, "rmse": rmse,
        "mape_pct": mean(percentage) if percentage else None, "smape_pct": mean(symmetric) if symmetric else 0.0,
        "bias": bias, "tracking_signal": (sum(errors) / mae) if mae else 0.0, }


def residual_sigma(residuals):
    if not residuals:
        return 0.0
    values = [float(item) for item in residuals]
    if len(values) == 1:
        return abs(values[0])
    return stdev(values, sample=True)


def confidence_band(forecast, sigma, confidence=0.9):
    """Symmetric normal band widening with the square root of step."""
    points = _series(forecast, "forecast")
    if sigma < 0:
        raise ValueError("sigma must not be negative")
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    z_value = inverse_normal(0.5 + confidence / 2.0)
    lower = []
    upper = []
    for step, point in enumerate(points, start=1):
        margin = z_value * sigma * math.sqrt(step)
        lower.append(max(0.0, point - margin))
        upper.append(point + margin)
    return {"lower": lower, "upper": upper, "z": z_value, "sigma": sigma}


def forecast_series(values, horizon=7, method="exponential_smoothing",
                    window=7, alpha=0.3, beta=0.1, gamma=0.2, period=7, confidence=0.9):
    """Forecast one nonnegative demand series with a confidence band.

    Short histories degrade honestly. Holt Winters falls back to exponential
    smoothing when two seasons are absent, and the response names the method
    actually used so a caller never mistakes a fallback for the request.
    """
    series = _series(values)
    if any(item < 0 for item in series):
        raise ValueError("demand must not be negative")
    if horizon < 1 or horizon > 366:
        raise ValueError("horizon must be between 1 and 366")
    if method not in FORECAST_METHODS:
        raise ValueError("forecast method is not supported")
    used = method
    fitted = []
    residuals = []
    detail = {}
    if method == "moving_average":
        effective = max(1, min(window, len(series)))
        averages = moving_average(series, effective)
        point = averages[-1]
        forecast = [point for _ in range(horizon)]
        fitted = [None] * (effective - 1) + averages
        residuals = [ series[index] - averages[index - effective]
            for index in range(effective, len(series)) ]
        detail = {"window": effective}
    elif method == "weighted_moving_average":
        effective = max(1, min(window, len(series)))
        weights = list(range(1, effective + 1))
        averages = weighted_moving_average(series, weights)
        forecast = [averages[-1] for _ in range(horizon)]
        fitted = [None] * (effective - 1) + averages
        residuals = [ series[index] - averages[index - effective]
            for index in range(effective, len(series)) ]
        detail = {"window": effective, "weights": weights}
    elif method == "holt" and len(series) >= 2:
        result = holt_forecast(series, alpha, beta, horizon)
        forecast, fitted, residuals = result["forecast"], result["fitted"], result["residuals"]
        detail = {"level": result["level"], "trend": result["trend"]}
    elif method == "holt_winters" and len(series) >= 2 * period:
        result = holt_winters_forecast(series, period, alpha, beta, gamma, horizon)
        forecast, fitted, residuals = result["forecast"], result["fitted"], result["residuals"]
        detail = {"level": result["level"], "trend": result["trend"], "seasonal": result["seasonal"], "period": period}
    elif method == "linear_trend":
        result = linear_trend(series)
        forecast = [ max(0.0, result["intercept"] + result["slope"] * (len(series) + step))
            for step in range(horizon) ]
        fitted, residuals = result["fitted"], result["residuals"]
        detail = {"slope": result["slope"], "intercept": result["intercept"], "r_squared": result["r_squared"]}
    elif method == "seasonal_naive" and len(series) >= period:
        forecast = seasonal_naive_forecast(series, period, horizon)
        fitted = [None] * period + series[:-period]
        residuals = [ series[index] - series[index - period]
            for index in range(period, len(series)) ]
        detail = {"period": period, "seasonal_indices": seasonal_indices(series, period)}
    else:
        if method != "exponential_smoothing":
            used = "exponential_smoothing"
        result = exponential_smoothing(series, alpha, horizon)
        forecast, fitted, residuals = result["forecast"], result["fitted"], result["residuals"]
        detail = {"level": result["level"], "alpha": alpha}
    forecast = [max(0.0, float(item)) for item in forecast]
    sigma = residual_sigma(residuals)
    if sigma == 0 and len(series) > 1:
        sigma = stdev(series)
    band = confidence_band(forecast, sigma, confidence)
    accuracy = None
    paired_actual = []
    paired_fitted = []
    for value, fit in zip(series, fitted):
        if fit is not None:
            paired_actual.append(value)
            paired_fitted.append(fit)
    if paired_actual:
        accuracy = forecast_accuracy(paired_actual, paired_fitted)
    return { "method_requested": method, "method_used": used, "horizon": horizon,
        "forecast": forecast, "lower": band["lower"], "upper": band["upper"], "confidence": confidence,
        "residual_sigma": sigma, "fitted": fitted, "accuracy": accuracy, "detail": detail,
        "history": series_summary(series), "trend_direction": trend_direction(series), }


def lead_time_demand(daily_mean, daily_sigma, lead_mean, lead_sigma=0.0):
    if min(daily_mean, daily_sigma, lead_mean, lead_sigma) < 0:
        raise ValueError("demand and lead time inputs must not be negative")
    mean_demand = daily_mean * lead_mean
    variance_demand = lead_mean * daily_sigma ** 2 + (daily_mean ** 2) * (lead_sigma ** 2)
    return {"mean": mean_demand, "sigma": math.sqrt(variance_demand), "variance": variance_demand}


def safety_stock(daily_mean, daily_sigma, lead_mean, lead_sigma=0.0, service_level=0.95):
    demand = lead_time_demand(daily_mean, daily_sigma, lead_mean, lead_sigma)
    z_value = service_level_z(service_level)
    return { "safety_stock": max(0.0, z_value * demand["sigma"]), "z": z_value, "lead_time_demand_mean": demand["mean"],
        "lead_time_demand_sigma": demand["sigma"], "service_level": service_level, }


def reorder_point(daily_mean, daily_sigma, lead_mean, lead_sigma=0.0, service_level=0.95):
    safety = safety_stock(daily_mean, daily_sigma, lead_mean, lead_sigma, service_level)
    return { "reorder_point": safety["lead_time_demand_mean"] + safety["safety_stock"],
        "safety_stock": safety["safety_stock"], "lead_time_demand_mean": safety["lead_time_demand_mean"],
        "lead_time_demand_sigma": safety["lead_time_demand_sigma"], "z": safety["z"], "service_level": service_level, }


def order_up_to_level(daily_mean, daily_sigma, lead_mean, review_days, lead_sigma=0.0, service_level=0.95):
    if review_days < 0:
        raise ValueError("review days must not be negative")
    protection = lead_mean + review_days
    safety = safety_stock(daily_mean, daily_sigma, protection, lead_sigma, service_level)
    return { "order_up_to": safety["lead_time_demand_mean"] + safety["safety_stock"],
        "protection_days": protection, "safety_stock": safety["safety_stock"], }


def days_of_cover(available, daily_mean):
    if available < 0 or daily_mean < 0:
        raise ValueError("stock and demand must not be negative")
    if daily_mean == 0:
        return None
    return available / daily_mean


def stockout_probability(available, daily_mean, daily_sigma, lead_mean, lead_sigma=0.0):
    demand = lead_time_demand(daily_mean, daily_sigma, lead_mean, lead_sigma)
    if demand["sigma"] == 0:
        return 1.0 if available < demand["mean"] else 0.0
    z_value = (available - demand["mean"]) / demand["sigma"]
    return 1.0 - normal_cdf(z_value)


def expected_shortage(available, daily_mean, daily_sigma, lead_mean, lead_sigma=0.0):
    """Normal loss function estimate of units short over one lead time."""
    demand = lead_time_demand(daily_mean, daily_sigma, lead_mean, lead_sigma)
    if demand["sigma"] == 0:
        return max(0.0, demand["mean"] - available)
    z_value = (available - demand["mean"]) / demand["sigma"]
    loss = normal_pdf(z_value) - z_value * (1.0 - normal_cdf(z_value))
    return demand["sigma"] * max(0.0, loss)


def fill_rate_estimate(order_qty, available, daily_mean, daily_sigma, lead_mean, lead_sigma=0.0):
    if order_qty <= 0:
        raise ValueError("order quantity must be positive")
    shortage = expected_shortage(available, daily_mean, daily_sigma, lead_mean, lead_sigma)
    return max(0.0, min(1.0, 1.0 - shortage / order_qty))


def economic_order_quantity(annual_demand, order_cost_cents, holding_cost_per_unit_cents):
    if annual_demand < 0 or order_cost_cents < 0 or holding_cost_per_unit_cents < 0:
        raise ValueError("eoq inputs must not be negative")
    if annual_demand == 0 or order_cost_cents == 0 or holding_cost_per_unit_cents == 0:
        return { "eoq": 0.0, "orders_per_year": 0.0, "cycle_days": None,
            "annual_ordering_cost_cents": 0.0, "annual_holding_cost_cents": 0.0, "annual_total_cost_cents": 0.0, }
    eoq = math.sqrt( 2.0 * annual_demand * order_cost_cents / holding_cost_per_unit_cents )
    ordering = annual_demand / eoq * order_cost_cents
    holding = eoq / 2.0 * holding_cost_per_unit_cents
    return { "eoq": eoq, "orders_per_year": annual_demand / eoq, "cycle_days": 365.0 * eoq / annual_demand,
        "annual_ordering_cost_cents": ordering, "annual_holding_cost_cents": holding,
        "annual_total_cost_cents": ordering + holding, }


def total_cost_for_quantity(annual_demand, quantity, order_cost_cents, holding_cost_per_unit_cents, unit_cost_cents=0):
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    ordering = annual_demand / quantity * order_cost_cents
    holding = quantity / 2.0 * holding_cost_per_unit_cents
    purchase = annual_demand * unit_cost_cents
    return { "quantity": quantity, "unit_cost_cents": unit_cost_cents, "annual_ordering_cost_cents": ordering,
        "annual_holding_cost_cents": holding, "annual_purchase_cost_cents": purchase,
        "annual_total_cost_cents": ordering + holding + purchase, }


def quantity_discount_choice(annual_demand, order_cost_cents, holding_rate, tiers):
    """Choose the cheapest feasible tier.

    Each tier is a mapping with minimum_qty and unit_cost_cents. Holding cost
    is holding_rate multiplied by the tier unit cost. A tier candidate is its
    unconstrained EOQ lifted to the tier minimum when needed.
    """
    if annual_demand < 0 or order_cost_cents < 0 or holding_rate < 0:
        raise ValueError("discount inputs must not be negative")
    if not tiers:
        raise ValueError("at least one price tier is required")
    candidates = []
    ordered = sorted(tiers, key=lambda item: item["minimum_qty"])
    for index, tier in enumerate(ordered):
        minimum = float(tier["minimum_qty"])
        unit_cost = float(tier["unit_cost_cents"])
        if minimum <= 0 or unit_cost < 0:
            raise ValueError("price tiers need a positive minimum and valid cost")
        holding = holding_rate * unit_cost
        unconstrained = economic_order_quantity( annual_demand, order_cost_cents, holding
        )["eoq"]
        quantity = max(minimum, unconstrained)
        next_minimum = ( float(ordered[index + 1]["minimum_qty"])
            if index + 1 < len(ordered) else None )
        if next_minimum is not None and quantity >= next_minimum:
            quantity = max(minimum, next_minimum - 1)
        candidate = total_cost_for_quantity( annual_demand, quantity, order_cost_cents, holding, unit_cost )
        candidate["tier_minimum_qty"] = minimum
        candidate["holding_cost_per_unit_cents"] = holding
        candidates.append(candidate)
    best = min(candidates, key=lambda item: item["annual_total_cost_cents"])
    return {"best": best, "candidates": candidates}


def round_order_quantity(quantity, pack_size=1, minimum_order_qty=0):
    if quantity <= 0:
        return 0
    if pack_size < 1:
        raise ValueError("pack size must be at least 1")
    target = max(float(quantity), float(minimum_order_qty))
    return int(math.ceil(target / pack_size) * pack_size)


def reorder_recommendation(available, on_order, daily_mean, daily_sigma,
                           lead_mean, lead_sigma=0.0, service_level=0.95, annual_demand=None, order_cost_cents=0,
                           holding_cost_per_unit_cents=0, pack_size=1, minimum_order_qty=0, review_days=0):
    """Combine reorder point, pipeline stock and EOQ into one decision."""
    point = reorder_point(daily_mean, daily_sigma, lead_mean, lead_sigma, service_level)
    inventory_position = available + on_order
    needs_order = inventory_position <= point["reorder_point"]
    if annual_demand is None:
        annual_demand = daily_mean * 365.0
    eoq = economic_order_quantity( annual_demand, order_cost_cents, holding_cost_per_unit_cents )
    gap = max(0.0, point["reorder_point"] - inventory_position)
    if review_days:
        target = order_up_to_level( daily_mean, daily_sigma, lead_mean, review_days, lead_sigma, service_level, )["order_up_to"]
        gap = max(gap, target - inventory_position)
    raw_quantity = max(gap, eoq["eoq"]) if needs_order else 0.0
    recommended = round_order_quantity( raw_quantity, pack_size, minimum_order_qty
    ) if needs_order else 0
    probability = stockout_probability( inventory_position, daily_mean, daily_sigma, lead_mean, lead_sigma )
    if available <= 0 and daily_mean > 0:
        urgency = "critical"
    elif probability >= 0.5:
        urgency = "high"
    elif needs_order:
        urgency = "medium"
    else:
        urgency = "low"
    return { "needs_order": needs_order, "urgency": urgency, "available": available,
        "on_order": on_order, "inventory_position": inventory_position, "daily_mean": daily_mean, "daily_sigma": daily_sigma,
        "days_of_cover": days_of_cover(max(available, 0), daily_mean), "reorder_point": point["reorder_point"],
        "safety_stock": point["safety_stock"], "lead_time_demand_mean": point["lead_time_demand_mean"],
        "stockout_probability": probability, "expected_shortage_units": expected_shortage(
            inventory_position, daily_mean, daily_sigma, lead_mean, lead_sigma ),
        "eoq": eoq["eoq"], "recommended_order_qty": recommended, "annual_demand": annual_demand, "eoq_detail": eoq, }


def abc_classification(items, a_share=0.80, b_share=0.95):
    """Pareto classes by cumulative share before each item.

    Items are mappings carrying at least key and value. Sorting is descending
    by value with key as a stable tie break. The item that crosses a boundary
    belongs to the class it started in, which is the usual Pareto reading.
    """
    if not 0 < a_share < b_share <= 1:
        raise ValueError("abc shares must rise toward 1")
    rows = []
    for item in items:
        value = float(item.get("value", 0))
        if value < 0:
            raise ValueError("abc values must not be negative")
        rows.append(dict(item, value=value))
    rows.sort(key=lambda item: (-item["value"], str(item.get("key", ""))))
    total = sum(item["value"] for item in rows)
    cumulative = 0.0
    for rank, item in enumerate(rows, start=1):
        share = item["value"] / total if total else 0.0
        before = cumulative / total if total else 0.0
        cumulative += item["value"]
        if total == 0:
            klass = "C"
        elif before < a_share:
            klass = "A"
        elif before < b_share:
            klass = "B"
        else:
            klass = "C"
        item.update({ "rank": rank, "share": share, "cumulative_share": cumulative / total if total else 0.0, "abc_class": klass, })
    return rows


def xyz_classification(values, x_limit=0.5, y_limit=1.0):
    if not 0 < x_limit < y_limit:
        raise ValueError("xyz limits must rise")
    cv = coefficient_of_variation(values)
    if cv <= x_limit:
        klass = "X"
    elif cv <= y_limit:
        klass = "Y"
    else:
        klass = "Z"
    return {"xyz_class": klass, "coefficient_of_variation": cv, "mean": mean(values), "stdev": stdev(values)}


def abc_xyz_matrix(rows):
    matrix = {}
    for row in rows:
        cell = str(row.get("abc_class", "C")) + str(row.get("xyz_class", "Z"))
        bucket = matrix.setdefault(cell, {"cell": cell, "count": 0, "value": 0.0})
        bucket["count"] += 1
        bucket["value"] += float(row.get("value", 0))
    return [matrix[key] for key in sorted(matrix)]


def margin_analysis(price_cents, cost_cents, units=1):
    if price_cents < 0 or cost_cents < 0 or units < 0:
        raise ValueError("margin inputs must not be negative")
    unit_margin = price_cents - cost_cents
    return { "price_cents": price_cents, "cost_cents": cost_cents, "units": units,
        "unit_margin_cents": unit_margin, "margin_pct": (unit_margin / price_cents * 100.0) if price_cents else None,
        "markup_pct": (unit_margin / cost_cents * 100.0) if cost_cents else None,
        "revenue_cents": price_cents * units, "cogs_cents": cost_cents * units, "gross_profit_cents": unit_margin * units, }


def price_for_target_margin(cost_cents, target_margin_pct):
    if cost_cents < 0:
        raise ValueError("cost must not be negative")
    if target_margin_pct >= 100:
        raise ValueError("target margin must be below 100 percent")
    if target_margin_pct < 0:
        raise ValueError("target margin must not be negative")
    return cost_cents / (1.0 - target_margin_pct / 100.0)


def break_even(price_cents, variable_cost_cents, fixed_cost_cents):
    if min(price_cents, variable_cost_cents, fixed_cost_cents) < 0:
        raise ValueError("break even inputs must not be negative")
    contribution = price_cents - variable_cost_cents
    if contribution <= 0:
        return {"contribution_cents": contribution, "units": None, "revenue_cents": None, "reachable": False}
    units = fixed_cost_cents / contribution
    return { "contribution_cents": contribution, "units": units, "units_rounded_up": int(math.ceil(units)),
        "revenue_cents": units * price_cents, "reachable": True, }


def discount_impact(price_cents, cost_cents, discount_bps, base_units, elasticity=None):
    if not 0 <= discount_bps <= 10000:
        raise ValueError("discount bps is out of range")
    new_price = price_cents * (1.0 - discount_bps / 10000.0)
    before = margin_analysis(price_cents, cost_cents, base_units)
    volume_change_pct = None
    new_units = base_units
    if elasticity is not None and price_cents:
        price_change_pct = (new_price - price_cents) / price_cents * 100.0
        volume_change_pct = elasticity * price_change_pct
        new_units = max(0.0, base_units * (1.0 + volume_change_pct / 100.0))
    after = margin_analysis(new_price, cost_cents, new_units)
    return { "new_price_cents": new_price, "volume_change_pct": volume_change_pct, "before": before,
        "after": after, "profit_change_cents": after["gross_profit_cents"] - before["gross_profit_cents"], }


def price_elasticity(old_price, new_price, old_qty, new_qty, method="arc"):
    if min(old_price, new_price, old_qty, new_qty) < 0:
        raise ValueError("elasticity inputs must not be negative")
    if method == "simple":
        if old_price == 0 or old_qty == 0:
            raise ValueError("simple elasticity needs nonzero bases")
        price_change = (new_price - old_price) / old_price
        qty_change = (new_qty - old_qty) / old_qty
    elif method == "arc":
        price_base = (old_price + new_price) / 2.0
        qty_base = (old_qty + new_qty) / 2.0
        if price_base == 0 or qty_base == 0:
            raise ValueError("arc elasticity needs nonzero midpoints")
        price_change = (new_price - old_price) / price_base
        qty_change = (new_qty - old_qty) / qty_base
    else:
        raise ValueError("elasticity method is not supported")
    if price_change == 0:
        raise ValueError("price did not change")
    elasticity = qty_change / price_change
    magnitude = abs(elasticity)
    if magnitude > 1:
        label = "elastic"
    elif magnitude < 1:
        label = "inelastic"
    else:
        label = "unit elastic"
    return { "elasticity": elasticity, "price_change_pct": price_change * 100.0, "quantity_change_pct": qty_change * 100.0,
        "label": label, "method": method, }


def price_scenario(price_cents, cost_cents, base_units, elasticity, price_change_pct):
    """Constant elasticity demand response to one price move."""
    if price_cents <= 0 or cost_cents < 0 or base_units < 0:
        raise ValueError("scenario inputs are out of range")
    if price_change_pct <= -100:
        raise ValueError("price change must stay above minus 100 percent")
    new_price = price_cents * (1.0 + price_change_pct / 100.0)
    ratio = new_price / price_cents
    new_units = base_units * (ratio ** elasticity)
    before = margin_analysis(price_cents, cost_cents, base_units)
    after = margin_analysis(new_price, cost_cents, new_units)
    return { "price_change_pct": price_change_pct, "new_price_cents": new_price, "new_units": new_units,
        "unit_change_pct": ((new_units / base_units - 1.0) * 100.0) if base_units else None,
        "revenue_cents": after["revenue_cents"], "gross_profit_cents": after["gross_profit_cents"],
        "revenue_change_cents": after["revenue_cents"] - before["revenue_cents"],
        "profit_change_cents": after["gross_profit_cents"] - before["gross_profit_cents"], "margin_pct": after["margin_pct"], }


def price_scenario_grid(price_cents, cost_cents, base_units, elasticity, changes):
    rows = [ price_scenario(price_cents, cost_cents, base_units, elasticity, change)
        for change in changes ]
    best_profit = max(rows, key=lambda item: item["gross_profit_cents"]) if rows else None
    best_revenue = max(rows, key=lambda item: item["revenue_cents"]) if rows else None
    return {"scenarios": rows, "best_profit": best_profit, "best_revenue": best_revenue, "elasticity": elasticity}


def optimal_price_constant_elasticity(cost_cents, elasticity):
    """Markup rule. It only yields a finite optimum when demand is elastic."""
    if cost_cents < 0:
        raise ValueError("cost must not be negative")
    if elasticity >= -1:
        return {"price_cents": None, "reachable": False, "reason": "demand is not elastic enough for a finite optimum"}
    price = cost_cents * elasticity / (elasticity + 1.0)
    return {"price_cents": price, "reachable": True, "margin_pct": (price - cost_cents) / price * 100.0 if price else None}


def ageing_bucket(age_days):
    if age_days < 0:
        raise ValueError("age must not be negative")
    if age_days <= 30:
        return "0 to 30 days"
    if age_days <= 60:
        return "31 to 60 days"
    if age_days <= 90:
        return "61 to 90 days"
    if age_days <= 180:
        return "91 to 180 days"
    return "over 180 days"


def expiry_bucket(days_to_expiry):
    if days_to_expiry is None:
        return "no expiry date"
    if days_to_expiry < 0:
        return "expired"
    if days_to_expiry <= 7:
        return "within 7 days"
    if days_to_expiry <= 30:
        return "within 30 days"
    if days_to_expiry <= 90:
        return "within 90 days"
    return "over 90 days"


def expiry_risk(qty, cost_cents, days_to_expiry, daily_demand):
    """Expected unsold units if demand continues at the observed rate.

    Expired stock is fully exposed. Dated stock can sell through only the
    demand expected before expiry. Undated stock carries no expiry exposure
    in this model, although ageing analysis still reports its age.
    """
    if qty < 0 or cost_cents < 0 or daily_demand < 0:
        raise ValueError("expiry inputs must not be negative")
    if days_to_expiry is None:
        expected_unsold = 0.0
        sellable = float(qty)
        risk = "none"
    elif days_to_expiry < 0:
        expected_unsold = float(qty)
        sellable = 0.0
        risk = "expired"
    else:
        sellable = min(float(qty), daily_demand * days_to_expiry)
        expected_unsold = max(0.0, qty - sellable)
        share = expected_unsold / qty if qty else 0.0
        if share >= 0.75:
            risk = "critical"
        elif share >= 0.4:
            risk = "high"
        elif share > 0:
            risk = "medium"
        else:
            risk = "low"
    return { "qty": qty, "value_cents": qty * cost_cents, "days_to_expiry": days_to_expiry,
        "daily_demand": daily_demand, "expected_sellable_units": sellable,
        "expected_writeoff_units": expected_unsold, "expected_writeoff_cents": expected_unsold * cost_cents,
        "risk": risk, "bucket": expiry_bucket(days_to_expiry), }


def supplier_reliability(orders):
    """Score supplier orders from lead time, fill and punctuality.

    Each order may carry lead_days, promised_days and fill_rate. Missing
    promises simply drop the punctuality component and weights renormalise,
    so a supplier is never punished for data the business did not record.
    """
    if not orders:
        return {"orders": 0, "lead_time_mean_days": None, "lead_time_sigma_days": None, "on_time_rate": None,
                "fill_rate": None, "reliability_score": None, "grade": "unrated"}
    leads = [float(item["lead_days"]) for item in orders
             if item.get("lead_days") is not None]
    promised = [ item for item in orders
        if item.get("lead_days") is not None and item.get("promised_days") is not None ]
    fills = [float(item["fill_rate"]) for item in orders
             if item.get("fill_rate") is not None]
    on_time = None
    if promised:
        on_time = sum( 1 for item in promised
            if float(item["lead_days"]) <= float(item["promised_days"])
        ) / len(promised)
    fill = mean(fills) if fills else None
    lead_mean = mean(leads) if leads else None
    lead_sigma = stdev(leads) if leads else None
    components = []
    if on_time is not None:
        components.append((on_time * 100.0, 0.45))
    if fill is not None:
        components.append((fill * 100.0, 0.40))
    if lead_mean:
        consistency = max(0.0, 1.0 - (lead_sigma / lead_mean))
        components.append((consistency * 100.0, 0.15))
    score = None
    if components:
        score = sum(value * weight for value, weight in components) / sum( weight for _, weight in components )
    if score is None:
        grade = "unrated"
    elif score >= 90:
        grade = "excellent"
    elif score >= 75:
        grade = "good"
    elif score >= 60:
        grade = "watch"
    else:
        grade = "poor"
    late_days = [ max(0.0, float(item["lead_days"]) - float(item["promised_days"]))
        for item in promised ]
    return { "orders": len(orders), "lead_time_mean_days": lead_mean, "lead_time_sigma_days": lead_sigma,
        "on_time_rate": on_time, "fill_rate": fill,
        "average_late_days": mean(late_days) if late_days else None, "reliability_score": score, "grade": grade, }


def lost_sales_estimate(stockout_days, daily_demand, price_cents, cost_cents, recovery_rate=0.0):
    if stockout_days < 0 or daily_demand < 0 or price_cents < 0 or cost_cents < 0:
        raise ValueError("lost sales inputs must not be negative")
    if not 0 <= recovery_rate <= 1:
        raise ValueError("recovery rate must be between 0 and 1")
    lost_units = stockout_days * daily_demand
    unrecovered = lost_units * (1.0 - recovery_rate)
    return { "stockout_days": stockout_days, "daily_demand": daily_demand, "lost_units": lost_units,
        "recovered_units": lost_units * recovery_rate, "unrecovered_units": unrecovered,
        "lost_revenue_cents": unrecovered * price_cents,
        "lost_margin_cents": unrecovered * max(price_cents - cost_cents, 0), "recovery_rate": recovery_rate, }


def inventory_turnover(cogs_cents, average_inventory_cents, period_days=365):
    if cogs_cents < 0 or average_inventory_cents < 0 or period_days <= 0:
        raise ValueError("turnover inputs are out of range")
    if average_inventory_cents == 0:
        return {"turnover": None, "annualised_turnover": None, "days_inventory": None}
    turnover = cogs_cents / average_inventory_cents
    annualised = turnover * 365.0 / period_days
    return { "turnover": turnover,
        "annualised_turnover": annualised, "days_inventory": 365.0 / annualised if annualised else None, }


def gmroi(gross_margin_cents, average_inventory_cents):
    if average_inventory_cents <= 0:
        return None
    return gross_margin_cents / average_inventory_cents


def sell_through(units_sold, units_received):
    if units_sold < 0 or units_received < 0:
        raise ValueError("sell through inputs must not be negative")
    if units_received == 0:
        return None
    return units_sold / units_received


def carrying_cost(average_inventory_cents, holding_rate_bps, period_days=365):
    if average_inventory_cents < 0 or holding_rate_bps < 0 or period_days <= 0:
        raise ValueError("carrying cost inputs are out of range")
    return average_inventory_cents * holding_rate_bps / 10000.0 * period_days / 365.0


def target_variance(value, target, direction="higher"):
    if direction not in ("higher", "lower"):
        raise ValueError("direction must be higher or lower")
    variance_value = value - target
    variance_pct = (variance_value / abs(target) * 100.0) if target else None
    if variance_value == 0:
        favourable = True
    elif direction == "higher":
        favourable = variance_value > 0
    else:
        favourable = variance_value < 0
    attainment = None
    if target:
        attainment = value / target * 100.0 if direction == "higher" else ( target / value * 100.0 if value else None )
    return { "value": value, "target": target, "variance": variance_value,
        "variance_pct": variance_pct, "attainment_pct": attainment, "direction": direction, "favourable": favourable, }


def shrinkage_rate(shrinkage_units, units_handled):
    if shrinkage_units < 0 or units_handled < 0:
        raise ValueError("shrinkage inputs must not be negative")
    if units_handled == 0:
        return None
    return shrinkage_units / units_handled * 100.0


def zscore_anomalies(values, threshold=3.0):
    series = _series(values)
    centre = mean(series)
    deviation = stdev(series)
    output = []
    for index, value in enumerate(series):
        score = (value - centre) / deviation if deviation else 0.0
        if abs(score) >= threshold:
            output.append({"index": index, "value": value, "z_score": score, "direction": "spike" if score > 0 else "drop"})
    return output


def mad_anomalies(values, threshold=3.5):
    """Modified z scores from the median absolute deviation."""
    series = _series(values)
    centre = median(series)
    deviations = [abs(item - centre) for item in series]
    mad = median(deviations)
    output = []
    for index, value in enumerate(series):
        if mad == 0:
            score = 0.0 if value == centre else math.inf
        else:
            score = 0.6745 * (value - centre) / mad
        if abs(score) >= threshold:
            output.append({"index": index, "value": value, "modified_z_score": score,
                           "direction": "spike" if value > centre else "drop"})
    return output


def iqr_anomalies(values, factor=1.5):
    series = _series(values)
    q1 = quantile(series, 0.25)
    q3 = quantile(series, 0.75)
    spread = q3 - q1
    lower = q1 - factor * spread
    upper = q3 + factor * spread
    return [ {"index": index, "value": value,
         "direction": "spike" if value > upper else "drop", "lower_fence": lower, "upper_fence": upper}
        for index, value in enumerate(series)
        if value < lower or value > upper ]


def shrinkage_spikes(daily_shrinkage, threshold=3.5):
    """Flag shrinkage days that stand out from the warehouse own pattern."""
    series = _series(daily_shrinkage)
    flags = {item["index"]: item for item in mad_anomalies(series, threshold)}
    for item in iqr_anomalies(series):
        if item["value"] > median(series):
            flags.setdefault(item["index"], item)
    output = []
    for index in sorted(flags):
        if series[index] <= 0:
            continue
        output.append({ "index": index, "shrinkage_units": series[index], "baseline_median": median(series),
            "multiple_of_median": ( series[index] / median(series) if median(series) else None
            ), "detail": flags[index], })
    return output


def cusum_shifts(values, drift=0.5, threshold=4.0):
    """Two sided CUSUM in standard deviation units for level shifts."""
    series = _series(values)
    centre = mean(series)
    deviation = stdev(series)
    if deviation == 0:
        return []
    upper = 0.0
    lower = 0.0
    output = []
    for index, value in enumerate(series):
        score = (value - centre) / deviation
        upper = max(0.0, upper + score - drift)
        lower = min(0.0, lower + score + drift)
        if upper >= threshold:
            output.append({"index": index, "value": value, "direction": "up", "cusum": upper})
            upper = 0.0
        elif lower <= -threshold:
            output.append({"index": index, "value": value, "direction": "down", "cusum": lower})
            lower = 0.0
    return output


def cohort_profitability(rows, group_key="cohort"):
    """Aggregate order like rows into cohort or customer profitability.

    Rows carry revenue_cents, cogs_cents and optionally customer_id and
    order_id. Repeat rate counts customers with more than one distinct order
    inside the group, so the same function serves cohorts and segments.
    """
    groups = {}
    for row in rows:
        key = row.get(group_key)
        if key is None:
            key = "unknown"
        bucket = groups.setdefault(key, { "group": key, "orders": 0, "order_ids": set(),
            "customers": set(), "customer_orders": defaultdict(set), "revenue_cents": 0.0, "cogs_cents": 0.0,
            "units": 0.0, "collected_cents": 0.0, })
        order_id = row.get("order_id", row.get("id"))
        customer_id = row.get("customer_id")
        if order_id is not None:
            bucket["order_ids"].add(order_id)
            if customer_id is not None:
                bucket["customer_orders"][customer_id].add(order_id)
        else:
            bucket["orders"] += 1
        if customer_id is not None:
            bucket["customers"].add(customer_id)
        bucket["revenue_cents"] += float(row.get("revenue_cents", 0) or 0)
        bucket["cogs_cents"] += float(row.get("cogs_cents", 0) or 0)
        bucket["units"] += float(row.get("units", 0) or 0)
        bucket["collected_cents"] += float(row.get("collected_cents", 0) or 0)
    output = []
    for bucket in groups.values():
        orders = len(bucket["order_ids"]) + bucket["orders"]
        customers = len(bucket["customers"])
        repeat_customers = sum( 1 for order_set in bucket["customer_orders"].values()
            if len(order_set) > 1 )
        revenue = bucket["revenue_cents"]
        margin = revenue - bucket["cogs_cents"]
        output.append({ "group": bucket["group"], "orders": orders, "customers": customers,
            "repeat_customers": repeat_customers, "repeat_rate": repeat_customers / customers if customers else None,
            "revenue_cents": revenue, "cogs_cents": bucket["cogs_cents"],
            "gross_margin_cents": margin, "margin_pct": margin / revenue * 100.0 if revenue else None,
            "units": bucket["units"], "average_order_value_cents": revenue / orders if orders else None,
            "revenue_per_customer_cents": revenue / customers if customers else None,
            "collected_cents": bucket["collected_cents"], "collection_rate_pct": (
                bucket["collected_cents"] / revenue * 100.0 if revenue else None ), })
    output.sort(key=lambda item: (-item["gross_margin_cents"], str(item["group"])))
    return output


def evaluate_alert_rule(value, operator, threshold):
    if operator not in ALERT_OPERATORS:
        raise ValueError("alert operator is not supported")
    if value is None:
        return False
    if operator == "gt":
        return value > threshold
    if operator == "gte":
        return value >= threshold
    if operator == "lt":
        return value < threshold
    if operator == "lte":
        return value <= threshold
    if operator == "eq":
        return value == threshold
    return value != threshold


def alert_fingerprint(org_id, rule_id, metric, entity_key=""):
    raw = json.dumps( {"org": org_id, "rule": rule_id, "metric": metric, "entity": entity_key}, sort_keys=True, )
    return hashlib.sha256(raw.encode()).hexdigest()


def alert_dedupe_decision(existing, now_value, cooldown_hours):
    """Decide create, refresh or suppress for one alert fingerprint."""
    if existing is None:
        return "create"
    if existing.get("status") == "resolved":
        return "create"
    last_seen = existing.get("last_seen_at")
    if isinstance(last_seen, str):
        try:
            last_seen = datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S").replace( tzinfo=timezone.utc )
        except ValueError:
            last_seen = None
    if last_seen is not None and cooldown_hours > 0:
        if now_value - last_seen < timedelta(hours=cooldown_hours):
            return "suppress"
    return "refresh"


def _csv_safe(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, sort_keys=True)
    text = str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    return text


def rows_to_csv(rows):
    rows = list(rows)
    if not rows:
        return ""
    fields = []
    for row in rows:
        for key in row.keys():
            if key not in fields:
                fields.append(key)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: _csv_safe(row.get(key)) for key in fields})
    return buffer.getvalue()


def rows_to_json(rows, meta=None):
    payload = {"meta": meta or {}, "rows": list(rows)}
    return json.dumps(payload, sort_keys=True, indent=2)


def flatten_for_export(data):
    """Pick the row list out of a service payload for CSV or JSON export."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "rows", "products", "suppliers", "cohorts", "alerts", "batches", "scenarios"):
            value = data.get(key)
            if isinstance(value, list):
                return value
        if "metrics" in data and isinstance(data["metrics"], list):
            return data["metrics"]
        return [data]
    return [{"value": data}]


def _today():
    return datetime.now(timezone.utc).date()


def _parse_day(value):
    if value is None:
        return None
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_timestamp(value):
    if not value:
        return None
    text = str(value).replace("T", " ")[:19]
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace( tzinfo=timezone.utc )
    except ValueError:
        day = _parse_day(value)
        if day is None:
            return None
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _round_floats(value, places=6):
    if isinstance(value, float):
        if math.isinf(value):
            return None
        return round(value, places)
    if isinstance(value, dict):
        return {key: _round_floats(item, places) for key, item in value.items()}
    if isinstance(value, list):
        return [_round_floats(item, places) for item in value]
    return value


class AnalyticsService:
    """Tenant scoped analytics over the existing StockVault ledger.

    The host application owns authentication. This service receives the
    authenticated context, calls app.require for role and token scope, scopes
    every query by org_id, and calls app.audit inside the same transaction as
    each analytics write.
    """

    def __init__(self, app):
        self.app = app
        self.db = app.db
        self.db.connect().executescript(SCHEMA)

    # ---------- request helpers ----------
    def _require(self, ctx, role="viewer", scope="read"):
        self.app.require(ctx, role, scope)

    def _query_int(self, query, name, default, minimum, maximum):
        raw = query.get(name, [None])[0] if isinstance(query, dict) else None
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ApiError(422, name + " must be a whole number")
        if value < minimum or value > maximum:
            raise ApiError(422, name + " is out of range")
        return value

    def _query_number(self, query, name, default, minimum=None, maximum=None):
        raw = query.get(name, [None])[0] if isinstance(query, dict) else None
        if raw is None or raw == "":
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ApiError(422, name + " must be a number")
        return clean_number(value, name, minimum, maximum)

    def _query_text(self, query, name, default=""):
        raw = query.get(name, [default])[0] if isinstance(query, dict) else default
        return str(raw or default).strip()

    def _optional_id(self, body, field):
        value = body.get(field)
        if value is None or value == "":
            return None
        return clean_int(value, field, 1)

    def _check_product(self, ctx, product_id):
        if product_id is None:
            return None
        return self.app.get_org_row("products", ctx["org_id"], product_id)

    def _check_warehouse(self, ctx, warehouse_id):
        if warehouse_id is None:
            return None
        return self.app.get_org_row("warehouses", ctx["org_id"], warehouse_id)

    def _pagination(self, query):
        if hasattr(self.app, "pagination"):
            return self.app.pagination(query)
        limit = self._query_int(query, "limit", 50, 1, 200)
        offset = self._query_int(query, "offset", 0, 0, 1000000)
        return limit, offset

    # ---------- demand history ----------
    def _demand_rows(self, org_id, start_day, product_id=None, warehouse_id=None):
        sql = """SELECT substr(m.created_at, 1, 10) AS day, m.product_id AS product_id, SUM(CASE WHEN m.delta < 0 THEN -m.delta ELSE 0 END) AS units FROM movements m WHERE m.org_id = ? AND m.reason = 'sale_shipment' AND substr(m.created_at, 1, 10) >= ?"""
        params = [org_id, start_day.isoformat()]
        if product_id is not None:
            sql += " AND m.product_id = ?"
            params.append(product_id)
        if warehouse_id is not None:
            sql += " AND m.warehouse_id = ?"
            params.append(warehouse_id)
        sql += " GROUP BY day, m.product_id ORDER BY day"
        return self.db.query(sql, params)

    def _daily_series(self, org_id, days, product_id=None, warehouse_id=None, end_day=None):
        end_day = end_day or _today()
        start_day = end_day - timedelta(days=days - 1)
        totals = defaultdict(float)
        for row in self._demand_rows(org_id, start_day, product_id, warehouse_id):
            day = _parse_day(row["day"])
            if day is not None and start_day <= day <= end_day:
                totals[day] += float(row["units"] or 0)
        dates = [start_day + timedelta(days=index) for index in range(days)]
        return dates, [totals[day] for day in dates]

    def demand_history(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 90, 1, 730)
        granularity = self._query_text(query, "granularity", "day")
        if granularity not in ("day", "week", "month"):
            raise ApiError(422, "granularity must be day week or month")
        product_id = self._query_int(query, "product_id", 0, 0, 1000000000) or None
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        self._check_product(ctx, product_id)
        self._check_warehouse(ctx, warehouse_id)
        dates, series = self._daily_series( ctx["org_id"], days, product_id, warehouse_id )
        buckets = {}
        order = []
        for day, units in zip(dates, series):
            if granularity == "day":
                key = day.isoformat()
            elif granularity == "week":
                monday = day - timedelta(days=day.weekday())
                key = monday.isoformat()
            else:
                key = day.strftime("%Y-%m")
            if key not in buckets:
                buckets[key] = {"period": key, "units": 0.0, "days": 0}
                order.append(key)
            buckets[key]["units"] += units
            buckets[key]["days"] += 1
        items = [buckets[key] for key in order]
        summary = series_summary(series)
        return _round_floats({ "days": days, "granularity": granularity, "product_id": product_id,
            "warehouse_id": warehouse_id, "items": items, "daily_series": series, "summary": summary,
            "trend_direction": trend_direction(series), "seasonal_indices_7": (
                seasonal_indices(series, 7) if len(series) >= 7 else None ), "source": "sale shipment movements", })

    def _product_daily_map(self, org_id, days, warehouse_id=None):
        end_day = _today()
        start_day = end_day - timedelta(days=days - 1)
        dates = [start_day + timedelta(days=index) for index in range(days)]
        index_by_day = {day: index for index, day in enumerate(dates)}
        series_by_product = defaultdict(lambda: [0.0 for _ in range(days)])
        for row in self._demand_rows(org_id, start_day, None, warehouse_id):
            day = _parse_day(row["day"])
            if day in index_by_day:
                series_by_product[row["product_id"]][index_by_day[day]] += float( row["units"] or 0 )
        return dates, dict(series_by_product)

    # ---------- stock positions and planning ----------
    def _positions(self, ctx, warehouse_id=None):
        conn = self.db.connect()
        batches = self.app.batch_balances( conn, ctx["org_id"], warehouse_id=warehouse_id )
        positions = {}
        products = self.db.query( "SELECT * FROM products WHERE org_id = ? AND active = 1 ORDER BY name", (ctx["org_id"],), )
        for product in products:
            positions[product["id"]] = { "product_id": product["id"], "sku": product["sku"], "name": product["name"],
                "category": product["category"], "unit": product["unit"],
                "cost_cents": product["cost_cents"], "price_cents": product["price_cents"],
                "reorder_level": product["reorder_level"], "track_expiry": product["track_expiry"],
                "on_hand": 0, "reserved": 0, "available": 0, "value_cents": 0, "on_order": 0, "batches": [], }
        for batch in batches:
            position = positions.get(batch["product_id"])
            if position is None:
                continue
            position["on_hand"] += batch["on_hand"]
            position["reserved"] += batch["reserved"]
            position["available"] += batch["available"]
            position["value_cents"] += batch["value_cents"]
            position["batches"].append(batch)
        sql = """SELECT l.product_id AS product_id, SUM(l.qty_ordered - l.qty_received) AS on_order FROM purchase_lines l JOIN purchase_orders p ON p.id = l.purchase_order_id WHERE l.org_id = ? AND p.status IN ('approved','partly_received')"""
        params = [ctx["org_id"]]
        if warehouse_id is not None:
            sql += " AND p.warehouse_id = ?"
            params.append(warehouse_id)
        sql += " GROUP BY l.product_id"
        for row in self.db.query(sql, params):
            if row["product_id"] in positions:
                positions[row["product_id"]]["on_order"] = int(row["on_order"] or 0)
        return positions

    def _planning_params(self, org_id, product_id, warehouse_id=None):
        rows = self.db.query(
            """SELECT * FROM analytics_planning_params WHERE org_id = ? AND product_id = ? AND (warehouse_id = ? OR warehouse_id IS NULL) ORDER BY (warehouse_id IS NULL), id DESC""",
            (org_id, product_id, warehouse_id), )
        if rows:
            return rows[0]
        return { "lead_time_days": 7.0, "lead_time_sigma_days": 1.0, "service_level": 0.95,
            "order_cost_cents": 0, "holding_rate_bps": 2500, "minimum_order_qty": 0, "pack_size": 1, }

    def save_planning_params(self, ctx, body):
        self._require(ctx, "manager", "write")
        product_id = clean_int(body.get("product_id"), "product_id", 1)
        warehouse_id = self._optional_id(body, "warehouse_id")
        self._check_product(ctx, product_id)
        self._check_warehouse(ctx, warehouse_id)
        values = { "lead_time_days": clean_number( body.get("lead_time_days", 7), "lead_time_days", 0, 365 ),
            "lead_time_sigma_days": clean_number( body.get("lead_time_sigma_days", 0), "lead_time_sigma_days", 0, 365
            ), "service_level": clean_number( body.get("service_level", 0.95), "service_level", 0.5, 0.999 ),
            "order_cost_cents": clean_int( body.get("order_cost_cents", 0), "order_cost_cents", 0
            ), "holding_rate_bps": clean_int( body.get("holding_rate_bps", 2500), "holding_rate_bps", 0, 10000 ),
            "minimum_order_qty": clean_int( body.get("minimum_order_qty", 0), "minimum_order_qty", 0, 1000000
            ), "pack_size": clean_int(body.get("pack_size", 1), "pack_size", 1, 1000000), }
        with self.db.tx() as conn:
            if warehouse_id is None:
                existing = conn.execute(
                    """SELECT id FROM analytics_planning_params WHERE org_id = ? AND product_id = ? AND warehouse_id IS NULL""",
                    (ctx["org_id"], product_id), ).fetchone()
            else:
                existing = conn.execute(
                    """SELECT id FROM analytics_planning_params WHERE org_id = ? AND product_id = ? AND warehouse_id = ?""",
                    (ctx["org_id"], product_id, warehouse_id), ).fetchone()
            if existing:
                row_id = existing[0]
                conn.execute(
                    """UPDATE analytics_planning_params SET lead_time_days = ?, lead_time_sigma_days = ?, service_level = ?, order_cost_cents = ?, holding_rate_bps = ?, minimum_order_qty = ?, pack_size = ?, updated_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                    ( values["lead_time_days"], values["lead_time_sigma_days"], values["service_level"], values["order_cost_cents"],
                        values["holding_rate_bps"], values["minimum_order_qty"], values["pack_size"], ctx["org_id"], row_id, ), )
                action = "analytics.planning_params_updated"
            else:
                row_id = conn.execute(
                    """INSERT INTO analytics_planning_params( org_id, product_id, warehouse_id, lead_time_days, lead_time_sigma_days, service_level, order_cost_cents, holding_rate_bps, minimum_order_qty, pack_size, created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    ( ctx["org_id"], product_id, warehouse_id, values["lead_time_days"], values["lead_time_sigma_days"],
                        values["service_level"], values["order_cost_cents"],
                        values["holding_rate_bps"], values["minimum_order_qty"], values["pack_size"], ctx["user_id"], ), ).lastrowid
                action = "analytics.planning_params_created"
            self.app.audit( conn, ctx["org_id"], ctx["user_id"], action,
                "analytics_planning_params", row_id, {"product_id": product_id, "warehouse_id": warehouse_id}, )
        row = self.db.one( "SELECT * FROM analytics_planning_params WHERE org_id = ? AND id = ?", (ctx["org_id"], row_id), )
        return row

    def planning(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 90, 7, 730)
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        self._check_warehouse(ctx, warehouse_id)
        lead_override = self._query_number(query, "lead_time_days", None, 0, 365)
        service_override = self._query_number(query, "service_level", None, 0.5, 0.999)
        review_days = self._query_number(query, "review_days", 0, 0, 365)
        positions = self._positions(ctx, warehouse_id)
        _, series_map = self._product_daily_map(ctx["org_id"], days, warehouse_id)
        items = []
        for product_id, position in positions.items():
            series = series_map.get(product_id, [0.0 for _ in range(days)])
            daily_mean = mean(series)
            daily_sigma = stdev(series)
            params = self._planning_params(ctx["org_id"], product_id, warehouse_id)
            lead_mean = ( lead_override if lead_override is not None
                else float(params["lead_time_days"]) )
            service_level = ( service_override if service_override is not None
                else float(params["service_level"]) )
            holding_per_unit = ( position["cost_cents"] * int(params["holding_rate_bps"]) / 10000.0 )
            recommendation = reorder_recommendation( available=position["available"],
                on_order=position["on_order"], daily_mean=daily_mean, daily_sigma=daily_sigma, lead_mean=lead_mean,
                lead_sigma=float(params["lead_time_sigma_days"]), service_level=service_level,
                order_cost_cents=int(params["order_cost_cents"]), holding_cost_per_unit_cents=holding_per_unit,
                pack_size=int(params["pack_size"]), minimum_order_qty=int(params["minimum_order_qty"]), review_days=review_days, )
            forecast = forecast_series( series, horizon=14, method="exponential_smoothing" )
            items.append({ "product_id": product_id, "sku": position["sku"], "name": position["name"],
                "category": position["category"], "on_hand": position["on_hand"],
                "reserved": position["reserved"], "available": position["available"],
                "on_order": position["on_order"], "value_cents": position["value_cents"],
                "reorder_level": position["reorder_level"], "demand_days": days,
                "units_sold": sum(series), "lead_time_days": lead_mean,
                "lead_time_sigma_days": float(params["lead_time_sigma_days"]), "service_level": service_level,
                "order_cost_cents": int(params["order_cost_cents"]), "holding_cost_per_unit_cents": holding_per_unit,
                "forecast_14_days": sum(forecast["forecast"]), "trend_direction": trend_direction(series), **recommendation, })
        urgency_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        items.sort(key=lambda item: ( urgency_rank.get(item["urgency"], 4), -item["stockout_probability"], item["name"].lower(), ))
        return _round_floats({ "days": days, "warehouse_id": warehouse_id, "items": items,
            "summary": { "products": len(items), "needs_order": sum(1 for item in items if item["needs_order"]),
                "critical": sum(1 for item in items if item["urgency"] == "critical"), "recommended_units": sum(
                    item["recommended_order_qty"] for item in items ),
                "inventory_value_cents": sum(item["value_cents"] for item in items), }, })

    # ---------- forecasting ----------
    def forecast(self, ctx, body):
        self._require(ctx, "viewer", "read")
        if not isinstance(body, dict):
            raise ApiError(422, "body must be a json object")
        product_id = self._optional_id(body, "product_id")
        warehouse_id = self._optional_id(body, "warehouse_id")
        product = self._check_product(ctx, product_id)
        self._check_warehouse(ctx, warehouse_id)
        days = clean_int(body.get("days", 90), "days", 1, 730)
        horizon = clean_int(body.get("horizon", 14), "horizon", 1, 366)
        method = clean_text( body.get("method") or "exponential_smoothing", "method", max_len=60 )
        if method not in FORECAST_METHODS:
            raise ApiError(422, "forecast method is not supported")
        window = clean_int(body.get("window", 7), "window", 1, 365)
        period = clean_int(body.get("period", 7), "period", 2, 366)
        alpha = clean_number(body.get("alpha", 0.3), "alpha", 0.01, 1)
        beta = clean_number(body.get("beta", 0.1), "beta", 0, 1)
        gamma = clean_number(body.get("gamma", 0.2), "gamma", 0, 1)
        confidence = clean_number(body.get("confidence", 0.9), "confidence", 0.5, 0.999)
        if body.get("series") is not None:
            series = clean_series(body.get("series"), "series")
            dates = []
        else:
            dates, series = self._daily_series( ctx["org_id"], days, product_id, warehouse_id )
        try:
            result = forecast_series( series, horizon=horizon, method=method, window=window,
                alpha=alpha, beta=beta, gamma=gamma, period=period, confidence=confidence, )
        except ValueError as exc:
            raise ApiError(422, str(exc))
        start = _today() + timedelta(days=1)
        points = []
        for index in range(horizon):
            points.append({ "date": (start + timedelta(days=index)).isoformat(),
                "forecast": result["forecast"][index], "lower": result["lower"][index], "upper": result["upper"][index], })
        payload = { "product_id": product_id, "sku": product["sku"] if product else None, "warehouse_id": warehouse_id,
            "history_days": len(series), "history_dates": [day.isoformat() for day in dates],
            "history": series, "points": points, "total_forecast": sum(result["forecast"]), **result, }
        payload = _round_floats(payload)
        if body.get("save"):
            self._require(ctx, "staff", "write")
            params = { "days": days, "window": window, "period": period,
                "alpha": alpha, "beta": beta, "gamma": gamma, "confidence": confidence, }
            with self.db.tx() as conn:
                run_id = conn.execute(
                    """INSERT INTO analytics_forecast_runs( org_id, product_id, warehouse_id, method, horizon, params, result, created_by) VALUES(?,?,?,?,?,?,?,?)""",
                    ( ctx["org_id"], product_id, warehouse_id, result["method_used"], horizon, json.dumps(params, sort_keys=True),
                        json.dumps(payload, sort_keys=True), ctx["user_id"], ), ).lastrowid
                self.app.audit( conn, ctx["org_id"], ctx["user_id"], "analytics.forecast_saved", "analytics_forecast_run",
                    run_id, {"product_id": product_id, "method": method}, )
            payload["forecast_run_id"] = run_id
        return payload

    def forecast_runs(self, ctx, query):
        self._require(ctx, "viewer", "read")
        limit, offset = self._pagination(query)
        rows = self.db.query(
            """SELECT id, product_id, warehouse_id, method, horizon, params, created_by, created_at FROM analytics_forecast_runs WHERE org_id = ? ORDER BY id DESC LIMIT ? OFFSET ?""",
            (ctx["org_id"], limit, offset), )
        for row in rows:
            row["params"] = json.loads(row["params"] or "{}")
        total = self.db.one( "SELECT COUNT(*) AS c FROM analytics_forecast_runs WHERE org_id = ?", (ctx["org_id"],), )["c"]
        return {"items": rows, "total": total, "limit": limit, "offset": offset}


    # ---------- classification and margin ----------
    def _sales_product_totals(self, org_id, days, warehouse_id=None):
        start = (_today() - timedelta(days=days - 1)).isoformat()
        sql = """SELECT l.product_id AS product_id, SUM(l.qty) AS units, SUM(l.line_total_cents) AS revenue_cents, COUNT(DISTINCT l.sales_order_id) AS orders FROM sales_lines l JOIN sales_orders s ON s.id = l.sales_order_id WHERE l.org_id = ? AND s.status = 'shipped' AND substr(COALESCE(s.shipped_at, s.created_at), 1, 10) >= ?"""
        params = [org_id, start]
        if warehouse_id is not None:
            sql += " AND s.warehouse_id = ?"
            params.append(warehouse_id)
        sql += " GROUP BY l.product_id"
        totals = {}
        for row in self.db.query(sql, params):
            totals[row["product_id"]] = { "units": int(row["units"] or 0),
                "revenue_cents": int(row["revenue_cents"] or 0), "orders": int(row["orders"] or 0), "cogs_cents": 0, }
        cogs_sql = """SELECT m.product_id AS product_id, SUM(-m.delta * b.cost_cents) AS cogs_cents FROM movements m JOIN batches b ON b.id = m.batch_id WHERE m.org_id = ? AND m.reason = 'sale_shipment' AND substr(m.created_at, 1, 10) >= ?"""
        cogs_params = [org_id, start]
        if warehouse_id is not None:
            cogs_sql += " AND m.warehouse_id = ?"
            cogs_params.append(warehouse_id)
        cogs_sql += " GROUP BY m.product_id"
        for row in self.db.query(cogs_sql, cogs_params):
            entry = totals.setdefault(row["product_id"], { "units": 0, "revenue_cents": 0, "orders": 0, "cogs_cents": 0, })
            entry["cogs_cents"] = int(row["cogs_cents"] or 0)
        return totals

    def classification(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 90, 7, 730)
        basis = self._query_text(query, "basis", "revenue")
        if basis not in ("revenue", "cogs", "units", "margin"):
            raise ApiError(422, "basis must be revenue cogs units or margin")
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        self._check_warehouse(ctx, warehouse_id)
        positions = self._positions(ctx, warehouse_id)
        totals = self._sales_product_totals(ctx["org_id"], days, warehouse_id)
        _, series_map = self._product_daily_map(ctx["org_id"], days, warehouse_id)
        items = []
        for product_id, position in positions.items():
            total = totals.get(product_id, { "units": 0, "revenue_cents": 0, "orders": 0, "cogs_cents": 0, })
            margin = total["revenue_cents"] - total["cogs_cents"]
            value_map = { "revenue": total["revenue_cents"], "cogs": total["cogs_cents"], "units": total["units"],
                "margin": max(margin, 0), }
            series = series_map.get(product_id, [0.0 for _ in range(days)])
            xyz = xyz_classification(series)
            items.append({ "key": position["sku"], "product_id": product_id, "sku": position["sku"],
                "name": position["name"], "category": position["category"],
                "value": float(value_map[basis]), "units": total["units"],
                "revenue_cents": total["revenue_cents"], "cogs_cents": total["cogs_cents"],
                "gross_margin_cents": margin, "available": position["available"],
                "inventory_value_cents": position["value_cents"], **xyz, })
        classified = abc_classification(items)
        for item in classified:
            item["combined_class"] = item["abc_class"] + item["xyz_class"]
            if item["combined_class"] in ("AX", "AY", "BX"):
                item["policy"] = "tight control with frequent review"
            elif item["combined_class"] in ("AZ", "BZ", "CZ"):
                item["policy"] = "buffer carefully because demand is erratic"
            elif item["abc_class"] == "C":
                item["policy"] = "simple periodic review"
            else:
                item["policy"] = "standard review"
        return _round_floats({ "days": days, "basis": basis, "warehouse_id": warehouse_id,
            "items": classified, "matrix": abc_xyz_matrix(classified),
            "summary": { klass: sum(1 for item in classified if item["abc_class"] == klass)
                for klass in ("A", "B", "C") }, })

    def margin(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 90, 1, 730)
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        self._check_warehouse(ctx, warehouse_id)
        positions = self._positions(ctx, warehouse_id)
        totals = self._sales_product_totals(ctx["org_id"], days, warehouse_id)
        items = []
        for product_id, position in positions.items():
            catalogue = margin_analysis( position["price_cents"], position["cost_cents"], 1 )
            total = totals.get(product_id, { "units": 0, "revenue_cents": 0, "orders": 0, "cogs_cents": 0, })
            actual_margin = total["revenue_cents"] - total["cogs_cents"]
            items.append({ "product_id": product_id, "sku": position["sku"], "name": position["name"],
                "category": position["category"], "price_cents": position["price_cents"],
                "cost_cents": position["cost_cents"], "unit_margin_cents": catalogue["unit_margin_cents"],
                "margin_pct": catalogue["margin_pct"], "markup_pct": catalogue["markup_pct"],
                "units_sold": total["units"], "orders": total["orders"],
                "revenue_cents": total["revenue_cents"], "cogs_cents": total["cogs_cents"],
                "gross_margin_cents": actual_margin, "actual_margin_pct": ( actual_margin / total["revenue_cents"] * 100.0
                    if total["revenue_cents"] else None ), "inventory_value_cents": position["value_cents"],
                "gmroi": gmroi(actual_margin, position["value_cents"]), "available": position["available"], })
        items.sort(key=lambda item: -item["gross_margin_cents"])
        revenue = sum(item["revenue_cents"] for item in items)
        cogs = sum(item["cogs_cents"] for item in items)
        inventory = sum(item["inventory_value_cents"] for item in items)
        return _round_floats({ "days": days, "warehouse_id": warehouse_id, "items": items,
            "summary": { "revenue_cents": revenue, "cogs_cents": cogs, "gross_margin_cents": revenue - cogs,
                "margin_pct": (revenue - cogs) / revenue * 100.0 if revenue else None,
                "inventory_value_cents": inventory, "gmroi": gmroi(revenue - cogs, inventory), }, })

    def price_scenarios(self, ctx, body):
        self._require(ctx, "viewer", "read")
        if not isinstance(body, dict):
            raise ApiError(422, "body must be a json object")
        product_id = self._optional_id(body, "product_id")
        product = self._check_product(ctx, product_id)
        days = clean_int(body.get("days", 90), "days", 1, 730)
        price = body.get("price_cents")
        cost = body.get("cost_cents")
        base_units = body.get("base_units")
        if product is not None:
            price = product["price_cents"] if price is None else price
            cost = product["cost_cents"] if cost is None else cost
            if base_units is None:
                _, series = self._daily_series(ctx["org_id"], days, product_id)
                base_units = sum(series)
        price = clean_int(price, "price_cents", 1)
        cost = clean_int(cost if cost is not None else 0, "cost_cents", 0)
        base_units = clean_number( base_units if base_units is not None else 0, "base_units", 0, 100000000 )
        elasticity = clean_number(body.get("elasticity", -1.5), "elasticity", -20, 20)
        changes = body.get("changes")
        if changes is None:
            changes = [-20, -10, -5, 0, 5, 10, 20]
        if not isinstance(changes, list) or not changes or len(changes) > 50:
            raise ApiError(422, "changes must be a nonempty list")
        clean_changes = [ clean_number(change, "changes", -99, 1000) for change in changes ]
        grid = price_scenario_grid(price, cost, base_units, elasticity, clean_changes)
        result = { "product_id": product_id, "sku": product["sku"] if product else None, "price_cents": price,
            "cost_cents": cost, "base_units": base_units,
            "base_period_days": days, "current_margin": margin_analysis(price, cost, base_units),
            "optimal_price": optimal_price_constant_elasticity(cost, elasticity), **grid, }
        if body.get("observed"):
            observed = body["observed"]
            if not isinstance(observed, dict):
                raise ApiError(422, "observed must be an object")
            result["observed_elasticity"] = price_elasticity( clean_number(observed.get("old_price"), "old_price", 0),
                clean_number(observed.get("new_price"), "new_price", 0), clean_number(observed.get("old_qty"), "old_qty", 0),
                clean_number(observed.get("new_qty"), "new_qty", 0),
                clean_text(observed.get("method") or "arc", "method", max_len=20), )
        return _round_floats(result)

    # ---------- ageing, expiry and writeoff exposure ----------
    def ageing(self, ctx, query):
        self._require(ctx, "viewer", "read")
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        demand_days = self._query_int(query, "demand_days", 90, 7, 730)
        self._check_warehouse(ctx, warehouse_id)
        positions = self._positions(ctx, warehouse_id)
        _, series_map = self._product_daily_map( ctx["org_id"], demand_days, warehouse_id )
        today = _today()
        items = []
        age_summary = defaultdict(lambda: {"bucket": "", "batches": 0, "units": 0, "value_cents": 0})
        expiry_summary = defaultdict(lambda: {"bucket": "", "batches": 0, "units": 0, "value_cents": 0, "writeoff_cents": 0.0})
        for product_id, position in positions.items():
            series = series_map.get(product_id, [0.0 for _ in range(demand_days)])
            daily_demand = mean(series)
            for batch in position["batches"]:
                if batch["on_hand"] <= 0:
                    continue
                created = _parse_day(batch.get("created_at")) or today
                age_days = max(0, (today - created).days)
                expiry_day = _parse_day(batch.get("expiry_date"))
                days_to_expiry = ( (expiry_day - today).days if expiry_day is not None else None )
                risk = expiry_risk( batch["on_hand"], batch["cost_cents"], days_to_expiry, daily_demand, )
                item = { "batch_id": batch["id"], "product_id": product_id, "sku": position["sku"],
                    "name": position["name"], "warehouse_id": batch["warehouse_id"],
                    "warehouse_name": batch.get("warehouse_name"), "lot": batch["lot"],
                    "on_hand": batch["on_hand"], "reserved": batch["reserved"],
                    "available": batch["available"], "cost_cents": batch["cost_cents"],
                    "value_cents": batch["value_cents"], "received_date": created.isoformat(),
                    "age_days": age_days, "age_bucket": ageing_bucket(age_days), "expiry_date": batch.get("expiry_date"), **risk, }
                items.append(item)
                age_bucket = age_summary[item["age_bucket"]]
                age_bucket["bucket"] = item["age_bucket"]
                age_bucket["batches"] += 1
                age_bucket["units"] += item["on_hand"]
                age_bucket["value_cents"] += item["value_cents"]
                expiry_bucket_row = expiry_summary[item["bucket"]]
                expiry_bucket_row["bucket"] = item["bucket"]
                expiry_bucket_row["batches"] += 1
                expiry_bucket_row["units"] += item["on_hand"]
                expiry_bucket_row["value_cents"] += item["value_cents"]
                expiry_bucket_row["writeoff_cents"] += item["expected_writeoff_cents"]
        items.sort(key=lambda item: ( -item["expected_writeoff_cents"], -item["age_days"], item["sku"]
        ))
        return _round_floats({ "warehouse_id": warehouse_id, "demand_days": demand_days, "items": items,
            "age_summary": list(age_summary.values()), "expiry_summary": list(expiry_summary.values()),
            "summary": { "batches": len(items), "units": sum(item["on_hand"] for item in items),
                "value_cents": sum(item["value_cents"] for item in items), "expired_value_cents": sum(
                    item["value_cents"] for item in items if item["risk"] == "expired" ),
                "expected_writeoff_units": sum( item["expected_writeoff_units"] for item in items
                ), "expected_writeoff_cents": sum( item["expected_writeoff_cents"] for item in items ),
                "critical_batches": sum( 1 for item in items if item["risk"] in ("critical", "expired")
                ), }, })

    # ---------- supplier reliability ----------
    def suppliers(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 365, 1, 1825)
        start = (_today() - timedelta(days=days - 1)).isoformat()
        orders = self.db.query(
            """SELECT p.id, p.supplier_id, s.name AS supplier_name, p.status, p.total_cents, p.expected_date, p.created_at, COALESCE(SUM(l.qty_ordered), 0) AS qty_ordered, COALESCE(SUM(l.qty_received), 0) AS qty_received FROM purchase_orders p JOIN suppliers s ON s.id = p.supplier_id LEFT JOIN purchase_lines l ON l.purchase_order_id = p.id WHERE p.org_id = ? AND p.status <> 'cancelled' AND substr(p.created_at, 1, 10) >= ? GROUP BY p.id ORDER BY p.id""",
            (ctx["org_id"], start), )
        receipts = self.db.query(
            """SELECT ref_id AS purchase_order_id, MIN(substr(created_at, 1, 10)) AS first_receipt, MAX(substr(created_at, 1, 10)) AS last_receipt FROM movements WHERE org_id = ? AND reason = 'purchase_receipt' AND ref_type = 'purchase_order' AND ref_id IS NOT NULL GROUP BY ref_id""",
            (ctx["org_id"],), )
        receipt_map = {row["purchase_order_id"]: row for row in receipts}
        by_supplier = {}
        for order in orders:
            created = _parse_day(order["created_at"])
            expected = _parse_day(order["expected_date"])
            receipt = receipt_map.get(order["id"], {})
            first_receipt = _parse_day(receipt.get("first_receipt"))
            last_receipt = _parse_day(receipt.get("last_receipt"))
            lead_days = None
            if created is not None and first_receipt is not None:
                lead_days = max(0, (first_receipt - created).days)
            promised_days = None
            if created is not None and expected is not None:
                promised_days = max(0, (expected - created).days)
            ordered = int(order["qty_ordered"] or 0)
            received = int(order["qty_received"] or 0)
            entry = by_supplier.setdefault(order["supplier_id"], { "supplier_id": order["supplier_id"],
                "supplier_name": order["supplier_name"], "spend_cents": 0, "qty_ordered": 0, "qty_received": 0,
                "open_orders": 0, "order_rows": [], "orders_detail": [], })
            entry["spend_cents"] += int(order["total_cents"] or 0)
            entry["qty_ordered"] += ordered
            entry["qty_received"] += received
            if order["status"] in ("approved", "partly_received", "draft"):
                entry["open_orders"] += 1
            detail = { "purchase_order_id": order["id"],
                "status": order["status"], "created_date": created.isoformat() if created else None,
                "expected_date": order["expected_date"], "first_receipt_date": (
                    first_receipt.isoformat() if first_receipt else None ),
                "last_receipt_date": ( last_receipt.isoformat() if last_receipt else None
                ), "lead_days": lead_days, "promised_days": promised_days, "qty_ordered": ordered,
                "qty_received": received, "fill_rate": received / ordered if ordered else None,
                "total_cents": order["total_cents"], }
            entry["orders_detail"].append(detail)
            entry["order_rows"].append({ "lead_days": lead_days,
                "promised_days": promised_days, "fill_rate": detail["fill_rate"], })
        items = []
        for entry in by_supplier.values():
            reliability = supplier_reliability(entry.pop("order_rows"))
            items.append({**entry, **reliability})
        items.sort(key=lambda item: ( item["reliability_score"] is None,
            -(item["reliability_score"] or 0), item["supplier_name"].lower(), ))
        return _round_floats({ "days": days, "items": items, "summary": {
                "suppliers": len(items), "orders": sum(item["orders"] for item in items),
                "spend_cents": sum(item["spend_cents"] for item in items),
                "open_orders": sum(item["open_orders"] for item in items), }, })

    # ---------- stockout lost sales ----------
    def stockout_estimate(self, ctx, body):
        self._require(ctx, "viewer", "read")
        if not isinstance(body, dict):
            raise ApiError(422, "body must be a json object")
        product_id = self._optional_id(body, "product_id")
        product = self._check_product(ctx, product_id)
        days = clean_int(body.get("days", 90), "days", 1, 730)
        daily_demand = body.get("daily_demand")
        if daily_demand is None and product_id is not None:
            _, series = self._daily_series(ctx["org_id"], days, product_id)
            daily_demand = mean(series)
        price = body.get("price_cents")
        cost = body.get("cost_cents")
        if product is not None:
            price = product["price_cents"] if price is None else price
            cost = product["cost_cents"] if cost is None else cost
        estimate = lost_sales_estimate( clean_number(body.get("stockout_days", 1), "stockout_days", 0, 365),
            clean_number( daily_demand if daily_demand is not None else 0, "daily_demand", 0, 1000000, ),
            clean_int(price if price is not None else 0, "price_cents", 0),
            clean_int(cost if cost is not None else 0, "cost_cents", 0),
            clean_number(body.get("recovery_rate", 0), "recovery_rate", 0, 1), )
        return _round_floats({ "product_id": product_id, "sku": product["sku"] if product else None, **estimate, })

    def stockouts(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 90, 7, 730)
        assumed_days = self._query_number(query, "stockout_days", 7, 0, 365)
        recovery = self._query_number(query, "recovery_rate", 0, 0, 1)
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        self._check_warehouse(ctx, warehouse_id)
        positions = self._positions(ctx, warehouse_id)
        _, series_map = self._product_daily_map(ctx["org_id"], days, warehouse_id)
        items = []
        for product_id, position in positions.items():
            series = series_map.get(product_id, [0.0 for _ in range(days)])
            daily_demand = mean(series)
            if position["available"] > position["reorder_level"] and position["available"] > 0:
                continue
            estimate = lost_sales_estimate( assumed_days, daily_demand, position["price_cents"], position["cost_cents"], recovery, )
            items.append({ "product_id": product_id, "sku": position["sku"], "name": position["name"],
                "available": position["available"], "on_hand": position["on_hand"],
                "reserved": position["reserved"], "on_order": position["on_order"], "reorder_level": position["reorder_level"],
                "status": "out of stock" if position["available"] <= 0 else "low stock", **estimate, })
        items.sort(key=lambda item: -item["lost_margin_cents"])
        return _round_floats({ "days": days, "assumed_stockout_days": assumed_days, "warehouse_id": warehouse_id,
            "items": items, "summary": { "at_risk_skus": len(items), "out_of_stock_skus": sum(
                    1 for item in items if item["status"] == "out of stock" ),
                "estimated_lost_revenue_cents": sum( item["lost_revenue_cents"] for item in items
                ), "estimated_lost_margin_cents": sum( item["lost_margin_cents"] for item in items ), }, })


    # ---------- KPI snapshots and targets ----------
    def _kpi_values(self, ctx, days):
        org_id = ctx["org_id"]
        start = (_today() - timedelta(days=days - 1)).isoformat()
        sales = self.db.one(
            """SELECT COUNT(*) AS orders, COALESCE(SUM(subtotal_cents - discount_cents), 0) AS revenue, COALESCE(SUM(total_cents), 0) AS invoiced, COALESCE(SUM(paid_cents), 0) AS collected, COALESCE(SUM(cogs_cents), 0) AS cogs FROM sales_orders WHERE org_id = ? AND status <> 'cancelled' AND substr(created_at, 1, 10) >= ?""",
            (org_id, start), )
        units = self.db.one(
            """SELECT COALESCE(SUM(l.qty), 0) AS units FROM sales_lines l JOIN sales_orders s ON s.id = l.sales_order_id WHERE l.org_id = ? AND s.status <> 'cancelled' AND substr(s.created_at, 1, 10) >= ?""",
            (org_id, start), )
        purchases = self.db.one(
            """SELECT COALESCE(SUM(total_cents), 0) AS total, COUNT(*) AS orders FROM purchase_orders WHERE org_id = ? AND status <> 'cancelled' AND substr(created_at, 1, 10) >= ?""",
            (org_id, start), )
        shrinkage = self.db.one(
            """SELECT COALESCE(SUM(-m.delta), 0) AS units, COALESCE(SUM(-m.delta * b.cost_cents), 0) AS value_cents FROM movements m JOIN batches b ON b.id = m.batch_id WHERE m.org_id = ? AND m.delta < 0 AND m.reason IN ('adjustment','stocktake') AND substr(m.created_at, 1, 10) >= ?""",
            (org_id, start), )
        handled = self.db.one(
            """SELECT COALESCE(SUM(ABS(delta)), 0) AS units FROM movements WHERE org_id = ? AND reason IN ('receipt','purchase_receipt','sale_shipment') AND substr(created_at, 1, 10) >= ?""",
            (org_id, start), )
        supplier_fill = self.db.one(
            """SELECT COALESCE(SUM(l.qty_ordered), 0) AS ordered, COALESCE(SUM(l.qty_received), 0) AS received FROM purchase_lines l JOIN purchase_orders p ON p.id = l.purchase_order_id WHERE l.org_id = ? AND p.status <> 'cancelled' AND substr(p.created_at, 1, 10) >= ?""",
            (org_id, start), )
        positions = self._positions(ctx)
        inventory_value = sum(item["value_cents"] for item in positions.values())
        product_count = len(positions)
        stockout_skus = sum( 1 for item in positions.values() if item["available"] <= 0 )
        expiry_limit = (_today() + timedelta(days=30)).isoformat()
        expiring_value = 0
        for position in positions.values():
            for batch in position["batches"]:
                if ( batch["expiry_date"]
                    and batch["expiry_date"] <= expiry_limit
                    and batch["on_hand"] > 0
                ):
                    expiring_value += batch["value_cents"]
        revenue = int(sales["revenue"] or 0)
        cogs = int(sales["cogs"] or 0)
        gross_margin = revenue - cogs
        orders = int(sales["orders"] or 0)
        collected = int(sales["collected"] or 0)
        invoiced = int(sales["invoiced"] or 0)
        turnover = inventory_turnover(cogs, inventory_value, days)
        values = { "revenue_cents": float(revenue), "cogs_cents": float(cogs), "gross_margin_cents": float(gross_margin),
            "gross_margin_pct": gross_margin / revenue * 100.0 if revenue else None,
            "inventory_value_cents": float(inventory_value), "inventory_turnover": turnover["annualised_turnover"],
            "days_inventory": turnover["days_inventory"], "units_sold": float(units["units"] or 0),
            "orders": float(orders), "average_order_value_cents": revenue / orders if orders else None,
            "collection_rate_pct": collected / invoiced * 100.0 if invoiced else None,
            "outstanding_cents": float(max(invoiced - collected, 0)), "shrinkage_units": float(shrinkage["units"] or 0),
            "shrinkage_value_cents": float(shrinkage["value_cents"] or 0), "shrinkage_rate_pct": shrinkage_rate(
                float(shrinkage["units"] or 0), float(handled["units"] or 0) ),
            "stockout_skus": float(stockout_skus), "stockout_rate_pct": (
                stockout_skus / product_count * 100.0 if product_count else None ),
            "expiring_value_cents": float(expiring_value), "purchase_cents": float(purchases["total"] or 0),
            "supplier_fill_rate_pct": ( float(supplier_fill["received"] or 0)
                / float(supplier_fill["ordered"]) * 100.0
                if supplier_fill["ordered"] else None ), "gmroi": gmroi(gross_margin, inventory_value), }
        return values

    def kpis(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 30, 1, 730)
        period_label = self._query_text(query, "period_label", "current")
        values = self._kpi_values(ctx, days)
        targets = { row["metric"]: row
            for row in self.db.query(
                """SELECT * FROM analytics_kpi_targets WHERE org_id = ? AND period_label = ? AND active = 1""",
                (ctx["org_id"], period_label), ) }
        metrics = []
        for metric in KPI_METRICS:
            value = values.get(metric)
            target = targets.get(metric)
            row = {"metric": metric, "value": value, "target": None, "variance": None, "variance_pct": None,
                   "attainment_pct": None, "favourable": None, "direction": target["direction"] if target else None}
            if target is not None and value is not None:
                variance = target_variance( value, float(target["target_value"]), target["direction"] )
                row.update({ "target": variance["target"],
                    "variance": variance["variance"], "variance_pct": variance["variance_pct"],
                    "attainment_pct": variance["attainment_pct"], "favourable": variance["favourable"], })
            elif target is not None:
                row["target"] = float(target["target_value"])
            metrics.append(row)
        end_day = _today()
        return _round_floats({ "days": days,
            "period_start": (end_day - timedelta(days=days - 1)).isoformat(), "period_end": end_day.isoformat(),
            "period_label": period_label, "metrics": metrics, "values": values, "notes": [ "Revenue excludes tax and discounts.",
                "Inventory turnover uses current inventory value as the average proxy.", ], })

    def list_kpi_targets(self, ctx, query):
        self._require(ctx, "viewer", "read")
        rows = self.db.query(
            """SELECT * FROM analytics_kpi_targets WHERE org_id = ? ORDER BY period_label, metric""",
            (ctx["org_id"],), )
        return {"items": rows, "total": len(rows)}

    def save_kpi_target(self, ctx, body):
        self._require(ctx, "manager", "write")
        metric = clean_text(body.get("metric"), "metric", max_len=80)
        if metric not in KPI_METRICS:
            raise ApiError(422, "metric is not a known kpi")
        target_value = clean_number(body.get("target_value"), "target_value")
        direction = clean_text(body.get("direction") or "higher", "direction", max_len=20)
        if direction not in ("higher", "lower"):
            raise ApiError(422, "direction must be higher or lower")
        period_label = clean_text( body.get("period_label") or "current", "period_label", max_len=60 )
        active = 0 if body.get("active") is False else 1
        with self.db.tx() as conn:
            existing = conn.execute(
                """SELECT id FROM analytics_kpi_targets WHERE org_id = ? AND metric = ? AND period_label = ?""",
                (ctx["org_id"], metric, period_label), ).fetchone()
            if existing:
                row_id = existing[0]
                conn.execute(
                    """UPDATE analytics_kpi_targets SET target_value = ?, direction = ?, active = ?, updated_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                    (target_value, direction, active, ctx["org_id"], row_id), )
                action = "analytics.kpi_target_updated"
            else:
                row_id = conn.execute(
                    """INSERT INTO analytics_kpi_targets( org_id, metric, target_value, direction, period_label, active, created_by) VALUES(?,?,?,?,?,?,?)""",
                    (ctx["org_id"], metric, target_value, direction, period_label, active, ctx["user_id"]), ).lastrowid
                action = "analytics.kpi_target_created"
            self.app.audit( conn, ctx["org_id"], ctx["user_id"], action,
                "analytics_kpi_target", row_id, {"metric": metric, "period_label": period_label}, )
        return self.db.one( "SELECT * FROM analytics_kpi_targets WHERE org_id = ? AND id = ?", (ctx["org_id"], row_id), )

    def delete_kpi_target(self, ctx, target_id):
        self._require(ctx, "admin", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( "DELETE FROM analytics_kpi_targets WHERE org_id = ? AND id = ?", (ctx["org_id"], target_id), )
            if not cursor.rowcount:
                raise ApiError(404, "record not found")
            self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                "analytics.kpi_target_deleted", "analytics_kpi_target", target_id, {}, )
        return {"deleted": True, "id": target_id}

    def capture_kpi_snapshot(self, ctx, body):
        self._require(ctx, "manager", "write")
        days = clean_int(body.get("days", 30), "days", 1, 730)
        period_label = clean_text( body.get("period_label") or "current", "period_label", max_len=60 )
        requested = body.get("metric")
        if requested is not None and requested not in KPI_METRICS:
            raise ApiError(422, "metric is not a known kpi")
        report = self.kpis(ctx, {"days": [str(days)], "period_label": [period_label]})
        rows = [ row for row in report["metrics"]
            if requested is None or row["metric"] == requested ]
        captured = []
        with self.db.tx() as conn:
            for row in rows:
                if row["value"] is None:
                    continue
                snapshot_id = conn.execute(
                    """INSERT INTO analytics_kpi_snapshots( org_id, metric, value, target_value, variance_value, variance_pct, favourable, period_start, period_end, captured_by) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    ( ctx["org_id"], row["metric"], row["value"], row["target"], row["variance"], row["variance_pct"],
                        None if row["favourable"] is None else int(row["favourable"]),
                        report["period_start"], report["period_end"], ctx["user_id"], ), ).lastrowid
                captured.append(snapshot_id)
            self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                "analytics.kpi_snapshot_captured", "analytics_kpi_snapshot", captured[0] if captured else None,
                {"days": days, "metrics": len(captured)}, )
        return { "captured": len(captured), "snapshot_ids": captured, "period_start": report["period_start"],
            "period_end": report["period_end"], "metrics": rows, }

    def list_kpi_snapshots(self, ctx, query):
        self._require(ctx, "viewer", "read")
        limit, offset = self._pagination(query)
        metric = self._query_text(query, "metric", "")
        where = ["org_id = ?"]
        params = [ctx["org_id"]]
        if metric:
            if metric not in KPI_METRICS:
                raise ApiError(422, "metric is not a known kpi")
            where.append("metric = ?")
            params.append(metric)
        total = self.db.one( "SELECT COUNT(*) AS c FROM analytics_kpi_snapshots WHERE "
            + " AND ".join(where), params, )["c"]
        rows = self.db.query( "SELECT * FROM analytics_kpi_snapshots WHERE "
            + " AND ".join(where)
            + " ORDER BY id DESC LIMIT ? OFFSET ?", params + [limit, offset], )
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    # ---------- alert rules and alerts ----------
    def _alert_metric_values(self, ctx, days=30):
        values = dict(self._kpi_values(ctx, days))
        planning = self.planning(ctx, {"days": ["90"]})
        ageing = self.ageing(ctx, {})
        values.update({ "low_stock_skus": float(planning["summary"]["needs_order"]),
            "critical_stock_skus": float(planning["summary"]["critical"]), "recommended_order_units": float(
                planning["summary"]["recommended_units"] ),
            "writeoff_exposure_cents": float( ageing["summary"]["expected_writeoff_cents"]
            ), "expired_value_cents": float(ageing["summary"]["expired_value_cents"]),
            "max_stockout_probability": max( [item["stockout_probability"] for item in planning["items"]]
                or [0.0] ), })
        return {key: value for key, value in values.items() if value is not None}

    def list_alert_rules(self, ctx, query):
        self._require(ctx, "viewer", "read")
        rows = self.db.query( "SELECT * FROM analytics_alert_rules WHERE org_id = ? ORDER BY name", (ctx["org_id"],), )
        return {"items": rows, "total": len(rows), "metrics": sorted(self._alert_metric_values(ctx).keys())}

    def _clean_alert_rule(self, body, existing=None):
        existing = existing or {}
        name = clean_text(body.get("name", existing.get("name")), "name", max_len=120)
        metric = clean_text( body.get("metric", existing.get("metric")), "metric", max_len=80 )
        if not re.match(r"^[a-z][a-z0-9_]*$", metric):
            raise ApiError(422, "metric must use lowercase letters and underscores")
        operator = clean_text( body.get("operator", existing.get("operator") or "gt"), "operator", max_len=10, )
        if operator not in ALERT_OPERATORS:
            raise ApiError(422, "operator is not supported")
        threshold = clean_number( body.get("threshold", existing.get("threshold")), "threshold" )
        severity = clean_text( body.get("severity", existing.get("severity") or "warning"), "severity", max_len=20, )
        if severity not in SEVERITIES:
            raise ApiError(422, "severity is not supported")
        cooldown = clean_int( body.get("cooldown_hours", existing.get("cooldown_hours", 24)), "cooldown_hours", 0, 8760, )
        active_value = body.get("active", existing.get("active", 1))
        return { "name": name, "metric": metric, "operator": operator, "threshold": threshold, "severity": severity,
            "cooldown_hours": cooldown, "active": 1 if active_value else 0, }

    def create_alert_rule(self, ctx, body):
        self._require(ctx, "manager", "write")
        values = self._clean_alert_rule(body)
        try:
            with self.db.tx() as conn:
                row_id = conn.execute(
                    """INSERT INTO analytics_alert_rules( org_id, name, metric, operator, threshold, severity, cooldown_hours, active, created_by) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (ctx["org_id"], values["name"], values["metric"], values["operator"], values["threshold"], values["severity"],
                     values["cooldown_hours"], values["active"], ctx["user_id"]), ).lastrowid
                self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                    "analytics.alert_rule_created", "analytics_alert_rule", row_id, {"metric": values["metric"]}, )
        except sqlite3.IntegrityError:
            raise ApiError(409, "that record already exists")
        return self.db.one( "SELECT * FROM analytics_alert_rules WHERE org_id = ? AND id = ?", (ctx["org_id"], row_id), )

    def update_alert_rule(self, ctx, rule_id, body):
        self._require(ctx, "manager", "write")
        existing = self.db.one( "SELECT * FROM analytics_alert_rules WHERE org_id = ? AND id = ?", (ctx["org_id"], rule_id), )
        if not existing:
            raise ApiError(404, "record not found")
        values = self._clean_alert_rule(body, existing)
        try:
            with self.db.tx() as conn:
                conn.execute(
                    """UPDATE analytics_alert_rules SET name = ?, metric = ?, operator = ?, threshold = ?, severity = ?, cooldown_hours = ?, active = ?, updated_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                    (values["name"], values["metric"], values["operator"], values["threshold"], values["severity"],
                     values["cooldown_hours"], values["active"], ctx["org_id"], rule_id), )
                self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                    "analytics.alert_rule_updated", "analytics_alert_rule", rule_id, {"metric": values["metric"]}, )
        except sqlite3.IntegrityError:
            raise ApiError(409, "that record already exists")
        return self.db.one( "SELECT * FROM analytics_alert_rules WHERE org_id = ? AND id = ?", (ctx["org_id"], rule_id), )

    def evaluate_alerts(self, ctx, body=None):
        self._require(ctx, "manager", "write")
        body = body or {}
        days = clean_int(body.get("days", 30), "days", 1, 730)
        values = self._alert_metric_values(ctx, days)
        rules = self.db.query(
            """SELECT * FROM analytics_alert_rules WHERE org_id = ? AND active = 1 ORDER BY id""",
            (ctx["org_id"],), )
        now_value = datetime.now(timezone.utc)
        created = refreshed = suppressed = resolved = skipped = 0
        triggered = []
        with self.db.tx() as conn:
            for rule in rules:
                if rule["metric"] not in values:
                    skipped += 1
                    continue
                observed = float(values[rule["metric"]])
                fingerprint = alert_fingerprint( ctx["org_id"], rule["id"], rule["metric"] )
                existing_row = conn.execute(
                    """SELECT * FROM analytics_alerts WHERE org_id = ? AND fingerprint = ? AND status IN ('open','acknowledged') ORDER BY id DESC LIMIT 1""",
                    (ctx["org_id"], fingerprint), ).fetchone()
                existing = dict(existing_row) if existing_row else None
                if evaluate_alert_rule(observed, rule["operator"], rule["threshold"]):
                    triggered.append(rule["id"])
                    decision = alert_dedupe_decision( existing, now_value, int(rule["cooldown_hours"]) )
                    details = json.dumps({ "rule_name": rule["name"], "operator": rule["operator"], "days": days, }, sort_keys=True)
                    title = rule["name"]
                    if decision == "create":
                        conn.execute(
                            """INSERT INTO analytics_alerts( org_id, rule_id, fingerprint, metric, title, severity, observed_value, threshold_value, details) VALUES(?,?,?,?,?,?,?,?,?)""",
                            (ctx["org_id"], rule["id"], fingerprint,
                             rule["metric"], title, rule["severity"], observed, rule["threshold"], details), )
                        created += 1
                    elif decision == "refresh":
                        conn.execute(
                            """UPDATE analytics_alerts SET observed_value = ?, threshold_value = ?, details = ?, occurrence_count = occurrence_count + 1, last_seen_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                            (observed, rule["threshold"], details, ctx["org_id"], existing["id"]), )
                        refreshed += 1
                    else:
                        suppressed += 1
                elif existing is not None:
                    conn.execute(
                        """UPDATE analytics_alerts SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                        (ctx["org_id"], existing["id"]), )
                    resolved += 1
            self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                "analytics.alerts_evaluated", "analytics_alert", None, {"created": created, "refreshed": refreshed,
                 "suppressed": suppressed, "resolved": resolved}, )
        return { "rules_checked": len(rules), "triggered_rule_ids": triggered, "created": created,
            "refreshed": refreshed, "suppressed": suppressed, "resolved": resolved, "skipped_unknown_metric": skipped,
            "values": _round_floats(values), }

    def list_alerts(self, ctx, query):
        self._require(ctx, "viewer", "read")
        limit, offset = self._pagination(query)
        status = self._query_text(query, "status", "")
        severity = self._query_text(query, "severity", "")
        where = ["org_id = ?"]
        params = [ctx["org_id"]]
        if status:
            if status not in ("open", "acknowledged", "resolved"):
                raise ApiError(422, "status is not supported")
            where.append("status = ?")
            params.append(status)
        if severity:
            if severity not in SEVERITIES:
                raise ApiError(422, "severity is not supported")
            where.append("severity = ?")
            params.append(severity)
        total = self.db.one( "SELECT COUNT(*) AS c FROM analytics_alerts WHERE "
            + " AND ".join(where), params, )["c"]
        rows = self.db.query( "SELECT * FROM analytics_alerts WHERE " + " AND ".join(where)
            + " ORDER BY CASE severity WHEN 'critical' THEN 0 "
              "WHEN 'warning' THEN 1 ELSE 2 END, last_seen_at DESC, id DESC "
              "LIMIT ? OFFSET ?", params + [limit, offset], )
        for row in rows:
            row["details"] = json.loads(row["details"] or "{}")
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def acknowledge_alert(self, ctx, alert_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            row = conn.execute( "SELECT * FROM analytics_alerts WHERE org_id = ? AND id = ?",
                (ctx["org_id"], alert_id), ).fetchone()
            if not row:
                raise ApiError(404, "record not found")
            if row["status"] == "resolved":
                raise ApiError(409, "resolved alert cannot be acknowledged")
            conn.execute(
                """UPDATE analytics_alerts SET status = 'acknowledged', acknowledged_by = ?, acknowledged_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                (ctx["user_id"], ctx["org_id"], alert_id), )
            self.app.audit( conn, ctx["org_id"], ctx["user_id"], "analytics.alert_acknowledged", "analytics_alert", alert_id, {}, )
        return self.db.one( "SELECT * FROM analytics_alerts WHERE org_id = ? AND id = ?", (ctx["org_id"], alert_id), )

    def resolve_alert(self, ctx, alert_id):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            row = conn.execute( "SELECT * FROM analytics_alerts WHERE org_id = ? AND id = ?",
                (ctx["org_id"], alert_id), ).fetchone()
            if not row:
                raise ApiError(404, "record not found")
            if row["status"] != "resolved":
                conn.execute(
                    """UPDATE analytics_alerts SET status = 'resolved', resolved_by = ?, resolved_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                    (ctx["user_id"], ctx["org_id"], alert_id), )
                self.app.audit( conn, ctx["org_id"], ctx["user_id"], "analytics.alert_resolved", "analytics_alert", alert_id, {}, )
        return self.db.one( "SELECT * FROM analytics_alerts WHERE org_id = ? AND id = ?", (ctx["org_id"], alert_id), )


    # ---------- cohorts and product profitability ----------
    def cohorts(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 365, 1, 1825)
        group_by = self._query_text(query, "group_by", "cohort_month")
        allowed = ("cohort_month", "customer", "product", "category", "warehouse")
        if group_by not in allowed:
            raise ApiError(422, "group_by is not supported")
        start = (_today() - timedelta(days=days - 1)).isoformat()
        if group_by in ("product", "category"):
            rows = self.db.query(
                """SELECT l.sales_order_id AS order_id, s.customer_id AS customer_id, p.sku AS product_group, p.category AS category_group, l.qty AS units, l.line_total_cents AS revenue_cents, l.qty * p.cost_cents AS cogs_cents, 0 AS collected_cents FROM sales_lines l JOIN sales_orders s ON s.id = l.sales_order_id JOIN products p ON p.id = l.product_id WHERE l.org_id = ? AND s.status = 'shipped' AND substr(COALESCE(s.shipped_at, s.created_at), 1, 10) >= ?""",
                (ctx["org_id"], start), )
            key = "product_group" if group_by == "product" else "category_group"
            for row in rows:
                row["cohort"] = row[key] or "uncategorised"
            note = "Product cost uses current catalogue cost for line allocation."
        else:
            rows = self.db.query(
                """SELECT s.id AS order_id, s.customer_id AS customer_id, COALESCE(c.name, 'walk in customer') AS customer_group, w.name AS warehouse_group, substr(first_orders.first_at, 1, 7) AS cohort_group, s.subtotal_cents - s.discount_cents AS revenue_cents, s.cogs_cents AS cogs_cents, s.paid_cents AS collected_cents, COALESCE((SELECT SUM(qty) FROM sales_lines WHERE sales_order_id = s.id), 0) AS units FROM sales_orders s LEFT JOIN customers c ON c.id = s.customer_id JOIN warehouses w ON w.id = s.warehouse_id LEFT JOIN ( SELECT customer_id, MIN(created_at) AS first_at FROM sales_orders WHERE org_id = ? AND status <> 'cancelled' AND customer_id IS NOT NULL GROUP BY customer_id ) first_orders ON first_orders.customer_id = s.customer_id WHERE s.org_id = ? AND s.status <> 'cancelled' AND substr(s.created_at, 1, 10) >= ?""",
                (ctx["org_id"], ctx["org_id"], start), )
            key_map = { "cohort_month": "cohort_group", "customer": "customer_group", "warehouse": "warehouse_group", }
            for row in rows:
                row["cohort"] = row[key_map[group_by]] or "walk in customer"
            note = "Cohort month is the month of the customer first order."
        items = cohort_profitability(rows, "cohort")
        return _round_floats({ "days": days, "group_by": group_by, "items": items, "summary": { "groups": len(items),
                "revenue_cents": sum(item["revenue_cents"] for item in items), "gross_margin_cents": sum(
                    item["gross_margin_cents"] for item in items ), }, "note": note, })

    # ---------- anomaly detection ----------
    def anomalies(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 90, 14, 730)
        warehouse_id = self._query_int(query, "warehouse_id", 0, 0, 1000000000) or None
        self._check_warehouse(ctx, warehouse_id)
        start_day = _today() - timedelta(days=days - 1)
        dates = [start_day + timedelta(days=index) for index in range(days)]
        shrinkage = [0.0 for _ in range(days)]
        sql = """SELECT substr(created_at, 1, 10) AS day, SUM(-delta) AS units FROM movements WHERE org_id = ? AND delta < 0 AND reason IN ('adjustment','stocktake') AND substr(created_at, 1, 10) >= ?"""
        params = [ctx["org_id"], start_day.isoformat()]
        if warehouse_id is not None:
            sql += " AND warehouse_id = ?"
            params.append(warehouse_id)
        sql += " GROUP BY day"
        index_by_day = {day: index for index, day in enumerate(dates)}
        for row in self.db.query(sql, params):
            day = _parse_day(row["day"])
            if day in index_by_day:
                shrinkage[index_by_day[day]] = float(row["units"] or 0)
        items = []
        for flag in shrinkage_spikes(shrinkage):
            items.append({ "type": "shrinkage_spike", "date": dates[flag["index"]].isoformat(), "product_id": None,
                "sku": None, "value": flag["shrinkage_units"],
                "baseline_median": flag["baseline_median"], "multiple_of_median": flag["multiple_of_median"],
                "severity": ( "critical"
                    if flag["multiple_of_median"] and flag["multiple_of_median"] >= 5
                    else "warning" ), })
        positions = self._positions(ctx, warehouse_id)
        _, series_map = self._product_daily_map(ctx["org_id"], days, warehouse_id)
        for product_id, series in series_map.items():
            if sum(series) <= 0:
                continue
            flags = {}
            for flag in mad_anomalies(series):
                flags[flag["index"]] = flag
            for flag in iqr_anomalies(series):
                flags.setdefault(flag["index"], flag)
            for index, flag in flags.items():
                if series[index] <= median(series):
                    continue
                position = positions.get(product_id, {})
                items.append({ "type": "demand_spike", "date": dates[index].isoformat(), "product_id": product_id,
                    "sku": position.get("sku"), "name": position.get("name"),
                    "value": series[index], "baseline_median": median(series),
                    "multiple_of_median": ( series[index] / median(series) if median(series) else None
                    ), "severity": "warning", "detail": flag, })
            for shift in cusum_shifts(series):
                position = positions.get(product_id, {})
                items.append({ "type": "demand_level_shift", "date": dates[shift["index"]].isoformat(), "product_id": product_id,
                    "sku": position.get("sku"), "name": position.get("name"),
                    "value": shift["value"], "direction": shift["direction"], "severity": "info", })
        items.sort(key=lambda item: (item["date"], item["type"]), reverse=True)
        return _round_floats({ "days": days, "warehouse_id": warehouse_id, "items": items,
            "shrinkage_series": shrinkage, "summary": { "anomalies": len(items), "shrinkage_spikes": sum(
                    1 for item in items if item["type"] == "shrinkage_spike" ),
                "demand_spikes": sum( 1 for item in items if item["type"] == "demand_spike"
                ), "shrinkage_units": sum(shrinkage), }, })

    # ---------- report definitions, runs and export ----------
    def _clean_report_params(self, params):
        if params is None:
            return {}
        if not isinstance(params, dict):
            raise ApiError(422, "params must be an object")
        if len(params) > 30:
            raise ApiError(422, "params has too many fields")
        cleaned = {}
        for key, value in params.items():
            if not re.match(r"^[a-z][a-z0-9_]*$", str(key)):
                raise ApiError(422, "params field name is not valid")
            if isinstance(value, bool) or value is None:
                cleaned[key] = value
            elif isinstance(value, int):
                cleaned[key] = clean_int(value, str(key), -1000000000, 1000000000)
            elif isinstance(value, float):
                cleaned[key] = clean_number(value, str(key))
            elif isinstance(value, str):
                cleaned[key] = clean_text(value, str(key), required=False, max_len=200)
            else:
                raise ApiError(422, "params values must be simple values")
        return cleaned

    def _report_query(self, params):
        query = {}
        for key, value in params.items():
            if value is None or isinstance(value, bool):
                continue
            query[key] = [str(value)]
        return query

    def _run_report_data(self, ctx, kind, params):
        query = self._report_query(params)
        if kind == "demand":
            return self.demand_history(ctx, query)
        if kind == "planning":
            return self.planning(ctx, query)
        if kind == "classification":
            return self.classification(ctx, query)
        if kind == "margin":
            return self.margin(ctx, query)
        if kind == "ageing":
            return self.ageing(ctx, query)
        if kind == "suppliers":
            return self.suppliers(ctx, query)
        if kind == "kpis":
            return self.kpis(ctx, query)
        if kind == "cohorts":
            return self.cohorts(ctx, query)
        if kind == "anomalies":
            return self.anomalies(ctx, query)
        if kind == "stockouts":
            return self.stockouts(ctx, query)
        raise ApiError(422, "report kind is not supported")

    def list_report_definitions(self, ctx, query):
        self._require(ctx, "viewer", "read")
        rows = self.db.query(
            """SELECT * FROM analytics_report_definitions WHERE org_id = ? ORDER BY name""",
            (ctx["org_id"],), )
        for row in rows:
            row["params"] = json.loads(row["params"] or "{}")
        return {"items": rows, "total": len(rows), "kinds": list(REPORT_KINDS)}

    def create_report_definition(self, ctx, body):
        self._require(ctx, "manager", "write")
        name = clean_text(body.get("name"), "name", max_len=120)
        kind = clean_text(body.get("kind"), "kind", max_len=60)
        if kind not in REPORT_KINDS:
            raise ApiError(422, "report kind is not supported")
        report_format = clean_text(body.get("format") or "json", "format", max_len=10)
        if report_format not in ("json", "csv"):
            raise ApiError(422, "format must be json or csv")
        params = self._clean_report_params(body.get("params"))
        try:
            with self.db.tx() as conn:
                row_id = conn.execute(
                    """INSERT INTO analytics_report_definitions( org_id, name, kind, format, params, created_by) VALUES(?,?,?,?,?,?)""",
                    (ctx["org_id"], name, kind, report_format, json.dumps(params, sort_keys=True), ctx["user_id"]), ).lastrowid
                self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                    "analytics.report_definition_created", "analytics_report_definition", row_id, {"kind": kind}, )
        except sqlite3.IntegrityError:
            raise ApiError(409, "that record already exists")
        row = self.db.one( "SELECT * FROM analytics_report_definitions WHERE org_id = ? AND id = ?", (ctx["org_id"], row_id), )
        row["params"] = json.loads(row["params"] or "{}")
        return row

    def update_report_definition(self, ctx, definition_id, body):
        self._require(ctx, "manager", "write")
        existing = self.db.one( "SELECT * FROM analytics_report_definitions WHERE org_id = ? AND id = ?",
            (ctx["org_id"], definition_id), )
        if not existing:
            raise ApiError(404, "record not found")
        name = clean_text(body.get("name", existing["name"]), "name", max_len=120)
        kind = clean_text(body.get("kind", existing["kind"]), "kind", max_len=60)
        if kind not in REPORT_KINDS:
            raise ApiError(422, "report kind is not supported")
        report_format = clean_text( body.get("format", existing["format"]), "format", max_len=10 )
        if report_format not in ("json", "csv"):
            raise ApiError(422, "format must be json or csv")
        params = self._clean_report_params( body.get("params", json.loads(existing["params"] or "{}")) )
        active = 1 if body.get("active", existing["active"]) else 0
        try:
            with self.db.tx() as conn:
                conn.execute(
                    """UPDATE analytics_report_definitions SET name = ?, kind = ?, format = ?, params = ?, active = ?, updated_at = CURRENT_TIMESTAMP WHERE org_id = ? AND id = ?""",
                    (name, kind, report_format, json.dumps(params, sort_keys=True), active, ctx["org_id"], definition_id), )
                self.app.audit( conn, ctx["org_id"], ctx["user_id"], "analytics.report_definition_updated",
                    "analytics_report_definition", definition_id, {"kind": kind}, )
        except sqlite3.IntegrityError:
            raise ApiError(409, "that record already exists")
        row = self.db.one( "SELECT * FROM analytics_report_definitions WHERE org_id = ? AND id = ?",
            (ctx["org_id"], definition_id), )
        row["params"] = json.loads(row["params"] or "{}")
        return row

    def delete_report_definition(self, ctx, definition_id):
        self._require(ctx, "admin", "write")
        with self.db.tx() as conn:
            cursor = conn.execute( "DELETE FROM analytics_report_definitions WHERE org_id = ? AND id = ?",
                (ctx["org_id"], definition_id), )
            if not cursor.rowcount:
                raise ApiError(404, "record not found")
            self.app.audit( conn, ctx["org_id"], ctx["user_id"],
                "analytics.report_definition_deleted", "analytics_report_definition", definition_id, {}, )
        return {"deleted": True, "id": definition_id}

    def run_report(self, ctx, body, definition_id=None):
        self._require(ctx, "staff", "write")
        body = body or {}
        definition = None
        if definition_id is not None:
            definition = self.db.one(
                """SELECT * FROM analytics_report_definitions WHERE org_id = ? AND id = ? AND active = 1""",
                (ctx["org_id"], definition_id), )
            if not definition:
                raise ApiError(404, "record not found")
            kind = definition["kind"]
            report_format = body.get("format") or definition["format"]
            params = self._clean_report_params( body.get("params", json.loads(definition["params"] or "{}")) )
        else:
            kind = clean_text(body.get("kind"), "kind", max_len=60)
            report_format = body.get("format") or "json"
            params = self._clean_report_params(body.get("params"))
        if kind not in REPORT_KINDS:
            raise ApiError(422, "report kind is not supported")
        report_format = clean_text(report_format, "format", max_len=10)
        if report_format not in ("json", "csv"):
            raise ApiError(422, "format must be json or csv")
        data = self._run_report_data(ctx, kind, params)
        rows = flatten_for_export(data)
        meta = { "kind": kind, "format": report_format, "params": params,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "summary": data.get("summary") if isinstance(data, dict) else None, }
        if report_format == "csv":
            content = rows_to_csv(rows)
        else:
            content = rows_to_json(rows, meta)
        if len(content.encode()) > 2_000_000:
            raise ApiError(413, "report export is too large")
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        with self.db.tx() as conn:
            run_id = conn.execute(
                """INSERT INTO analytics_report_runs( org_id, definition_id, kind, format, params, row_count, content, content_hash, created_by) VALUES(?,?,?,?,?,?,?,?,?)""",
                (ctx["org_id"], definition_id, kind, report_format,
                 json.dumps(params, sort_keys=True), len(rows), content, content_hash, ctx["user_id"]), ).lastrowid
            self.app.audit( conn, ctx["org_id"], ctx["user_id"], "analytics.report_run_created", "analytics_report_run",
                run_id, {"kind": kind, "format": report_format, "rows": len(rows)}, )
        return { "id": run_id, "definition_id": definition_id, "kind": kind,
            "format": report_format, "params": params, "row_count": len(rows), "content_hash": content_hash,
            "rows": rows, "summary": meta["summary"], "export_path": "/api/analytics/reports/runs/" + str(run_id) + "/export", }

    def list_report_runs(self, ctx, query):
        self._require(ctx, "viewer", "read")
        limit, offset = self._pagination(query)
        rows = self.db.query(
            """SELECT id, definition_id, kind, format, params, row_count, content_hash, created_by, created_at FROM analytics_report_runs WHERE org_id = ? ORDER BY id DESC LIMIT ? OFFSET ?""",
            (ctx["org_id"], limit, offset), )
        for row in rows:
            row["params"] = json.loads(row["params"] or "{}")
        total = self.db.one( "SELECT COUNT(*) AS c FROM analytics_report_runs WHERE org_id = ?", (ctx["org_id"],), )["c"]
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    def report_run_detail(self, ctx, run_id):
        self._require(ctx, "viewer", "read")
        row = self.db.one( "SELECT * FROM analytics_report_runs WHERE org_id = ? AND id = ?", (ctx["org_id"], run_id), )
        if not row:
            raise ApiError(404, "record not found")
        row["params"] = json.loads(row["params"] or "{}")
        return row

    def export_report_run(self, ctx, run_id):
        row = self.report_run_detail(ctx, run_id)
        if row["format"] == "csv":
            return {"csv": row["content"], "content_type": "text/csv", "filename": "stockvault analytics " + str(run_id) + ".csv"}
        try:
            payload = json.loads(row["content"])
        except ValueError:
            payload = {"rows": []}
        payload["run_id"] = run_id
        payload["content_hash"] = row["content_hash"]
        return payload

    # ---------- overview ----------
    def overview(self, ctx, query):
        self._require(ctx, "viewer", "read")
        days = self._query_int(query, "days", 30, 1, 730)
        kpi_report = self.kpis(ctx, {"days": [str(days)]})
        planning = self.planning(ctx, {"days": ["90"]})
        ageing = self.ageing(ctx, {})
        classification = self.classification(ctx, {"days": ["90"]})
        open_alerts = self.db.one(
            """SELECT COUNT(*) AS c FROM analytics_alerts WHERE org_id = ? AND status IN ('open','acknowledged')""",
            (ctx["org_id"],), )["c"]
        return _round_floats({ "days": days, "kpis": kpi_report["values"], "planning_summary": planning["summary"],
            "urgent_products": planning["items"][:10], "ageing_summary": ageing["summary"],
            "classification_summary": classification["summary"], "open_alerts": open_alerts, })

    # ---------- HTTP routing ----------
    def handle(self, *args, **kwargs):
        """Route one analytics request.

        Primary contract: handle(ctx, method, path, query, body) returns a
        status and data tuple, or None when the path is not an analytics
        route. The host order handle(method, path, query, body, ctx) is also
        accepted, and an environ mapping in the context position is
        authenticated through the host application.
        """
        ctx = kwargs.get("ctx")
        method = kwargs.get("method")
        path = kwargs.get("path")
        query = kwargs.get("query") or {}
        body = kwargs.get("body") or {}
        if args:
            if isinstance(args[0], dict) and len(args) >= 3:
                ctx = args[0]
                method = args[1]
                path = args[2]
                query = args[3] if len(args) > 3 else {}
                body = args[4] if len(args) > 4 else {}
            elif isinstance(args[0], str):
                method = args[0]
                path = args[1] if len(args) > 1 else ""
                query = args[2] if len(args) > 2 else {}
                body = args[3] if len(args) > 3 else {}
                ctx = args[4] if len(args) > 4 else ctx
        if not path or not (str(path) == "/api/analytics" or str(path).startswith("/api/analytics/")):
            return None
        if ctx is None:
            raise ApiError(401, "sign in required")
        if isinstance(ctx, dict) and "org_id" not in ctx:
            ctx = self.app.authenticate(ctx)
        method = str(method or "GET").upper()
        path = str(path).rstrip("/") or "/api/analytics"
        query = query or {}
        body = body or {}
        if not isinstance(body, dict):
            raise ApiError(422, "body must be a json object")
        prefix = "/api/analytics"
        route = path[len(prefix):] or "/overview"

        if method == "GET" and route in ("/overview", ""):
            return 200, self.overview(ctx, query)
        if method == "GET" and route == "/demand":
            return 200, self.demand_history(ctx, query)
        if method == "POST" and route == "/forecast":
            return 200, self.forecast(ctx, body)
        if method == "GET" and route == "/forecasts":
            return 200, self.forecast_runs(ctx, query)
        if method == "GET" and route == "/planning":
            return 200, self.planning(ctx, query)
        if method == "POST" and route == "/planning/params":
            return 200, self.save_planning_params(ctx, body)
        if method == "GET" and route == "/classification":
            return 200, self.classification(ctx, query)
        if method == "GET" and route == "/margin":
            return 200, self.margin(ctx, query)
        if method == "POST" and route == "/price_scenarios":
            return 200, self.price_scenarios(ctx, body)
        if method == "GET" and route == "/ageing":
            return 200, self.ageing(ctx, query)
        if method == "GET" and route == "/suppliers":
            return 200, self.suppliers(ctx, query)
        if method == "GET" and route == "/stockouts":
            return 200, self.stockouts(ctx, query)
        if method == "POST" and route == "/stockouts/estimate":
            return 200, self.stockout_estimate(ctx, body)
        if method == "GET" and route == "/kpis":
            return 200, self.kpis(ctx, query)
        if method == "GET" and route == "/kpi_targets":
            return 200, self.list_kpi_targets(ctx, query)
        if method == "POST" and route == "/kpi_targets":
            return 201, self.save_kpi_target(ctx, body)
        match = re.match(r"^/kpi_targets/(\d+)$", route)
        if match and method == "DELETE":
            return 200, self.delete_kpi_target(ctx, int(match.group(1)))
        if method == "POST" and route == "/kpis/snapshots":
            return 201, self.capture_kpi_snapshot(ctx, body)
        if method == "GET" and route == "/kpis/snapshots":
            return 200, self.list_kpi_snapshots(ctx, query)
        if method == "GET" and route == "/alert_rules":
            return 200, self.list_alert_rules(ctx, query)
        if method == "POST" and route == "/alert_rules":
            return 201, self.create_alert_rule(ctx, body)
        match = re.match(r"^/alert_rules/(\d+)$", route)
        if match and method in ("PATCH", "PUT"):
            return 200, self.update_alert_rule(ctx, int(match.group(1)), body)
        if method == "POST" and route == "/alerts/evaluate":
            return 200, self.evaluate_alerts(ctx, body)
        if method == "GET" and route == "/alerts":
            return 200, self.list_alerts(ctx, query)
        match = re.match(r"^/alerts/(\d+)/(acknowledge|resolve)$", route)
        if match and method == "POST":
            alert_id = int(match.group(1))
            if match.group(2) == "acknowledge":
                return 200, self.acknowledge_alert(ctx, alert_id)
            return 200, self.resolve_alert(ctx, alert_id)
        if method == "GET" and route == "/cohorts":
            return 200, self.cohorts(ctx, query)
        if method == "GET" and route == "/anomalies":
            return 200, self.anomalies(ctx, query)
        if method == "GET" and route == "/reports/definitions":
            return 200, self.list_report_definitions(ctx, query)
        if method == "POST" and route == "/reports/definitions":
            return 201, self.create_report_definition(ctx, body)
        match = re.match(r"^/reports/definitions/(\d+)$", route)
        if match and method in ("PATCH", "PUT"):
            return 200, self.update_report_definition( ctx, int(match.group(1)), body )
        if match and method == "DELETE":
            return 200, self.delete_report_definition(ctx, int(match.group(1)))
        match = re.match(r"^/reports/definitions/(\d+)/run$", route)
        if match and method == "POST":
            return 201, self.run_report(ctx, body, int(match.group(1)))
        if method == "POST" and route == "/reports/run":
            return 201, self.run_report(ctx, body)
        if method == "GET" and route == "/reports/runs":
            return 200, self.list_report_runs(ctx, query)
        match = re.match(r"^/reports/runs/(\d+)/export$", route)
        if match and method == "GET":
            return 200, self.export_report_run(ctx, int(match.group(1)))
        match = re.match(r"^/reports/runs/(\d+)$", route)
        if match and method == "GET":
            return 200, self.report_run_detail(ctx, int(match.group(1)))
        raise ApiError(404, "route not found")
