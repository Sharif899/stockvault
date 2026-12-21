"""Warehouse operations for StockVault.

The service owns warehouse execution state while the core application remains
the source of truth for organisations, warehouses, products, batches, the
immutable stock ledger, sales orders and reservations.  Every public route is
tenant scoped, role checked and audited.  Stock changing operations run in a
single database transaction and write core movements through the application
helpers supplied by the parent integration.
"""

import re
import secrets
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone


SCHEMA = r"""
CREATE TABLE IF NOT EXISTS wo_zones ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), code TEXT NOT NULL, name TEXT NOT NULL, zone_type TEXT NOT NULL DEFAULT 'storage' CHECK(zone_type IN (
    'receiving','storage','pick','reserve','bulk','quarantine', 'chilled','frozen','dispatch','returns')), temp_min_c INTEGER, temp_max_c INTEGER, hazmat_allowed INTEGER
    NOT NULL DEFAULT 0 CHECK(hazmat_allowed IN (0,1)), priority INTEGER NOT NULL DEFAULT 100 CHECK(priority BETWEEN 1 AND 1000), active INTEGER NOT NULL DEFAULT 1
    CHECK(active IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at
    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, warehouse_id, code) );
CREATE TABLE IF NOT EXISTS wo_bins ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), zone_id INTEGER NOT NULL REFERENCES wo_zones(id), code TEXT NOT NULL, aisle TEXT NOT NULL DEFAULT '', bay TEXT NOT NULL DEFAULT '', level TEXT NOT
    NULL DEFAULT '', position TEXT NOT NULL DEFAULT '', bin_type TEXT NOT NULL DEFAULT 'storage' CHECK(bin_type IN (
    'receiving','storage','pick_face','reserve','bulk','quarantine', 'dispatch','returns','damaged')), status TEXT NOT NULL DEFAULT 'available' CHECK(status IN (
    'available','blocked','maintenance','full','inactive')), capacity_units INTEGER NOT NULL DEFAULT 0 CHECK(capacity_units >= 0), capacity_weight_grams INTEGER NOT NULL
    DEFAULT 0 CHECK(capacity_weight_grams >= 0), capacity_volume_cm3 INTEGER NOT NULL DEFAULT 0 CHECK(capacity_volume_cm3 >= 0), length_mm INTEGER NOT NULL DEFAULT 0
    CHECK(length_mm >= 0), width_mm INTEGER NOT NULL DEFAULT 0 CHECK(width_mm >= 0), height_mm INTEGER NOT NULL DEFAULT 0 CHECK(height_mm >= 0), pick_sequence INTEGER NOT
    NULL DEFAULT 1000000 CHECK(pick_sequence >= 0), mixed_products INTEGER NOT NULL DEFAULT 1 CHECK(mixed_products IN (0,1)), mixed_lots INTEGER NOT NULL DEFAULT 1
    CHECK(mixed_lots IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, warehouse_id, code) );
CREATE TABLE IF NOT EXISTS wo_bin_stock ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), bin_id INTEGER NOT NULL REFERENCES wo_bins(id), product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES batches(id),
    qty INTEGER NOT NULL DEFAULT 0 CHECK(qty >= 0), unit_weight_grams INTEGER NOT NULL DEFAULT 0 CHECK(unit_weight_grams >= 0), unit_volume_cm3 INTEGER NOT NULL DEFAULT 0
    CHECK(unit_volume_cm3 >= 0), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, UNIQUE(org_id, bin_id, batch_id) );
CREATE TABLE IF NOT EXISTS wo_bin_movements ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL
    REFERENCES warehouses(id), bin_id INTEGER NOT NULL REFERENCES wo_bins(id), product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES
    batches(id), delta INTEGER NOT NULL CHECK(delta <> 0), reason TEXT NOT NULL, ref_type TEXT NOT NULL DEFAULT '', ref_id INTEGER, user_id INTEGER REFERENCES users(id),
    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_putaway_rules ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER REFERENCES
    warehouses(id), product_id INTEGER REFERENCES products(id), category TEXT NOT NULL DEFAULT '', zone_id INTEGER REFERENCES wo_zones(id), bin_type TEXT NOT NULL DEFAULT
    '', priority INTEGER NOT NULL DEFAULT 100 CHECK(priority BETWEEN 1 AND 1000), require_empty_bin INTEGER NOT NULL DEFAULT 0 CHECK(require_empty_bin IN (0,1)),
    allow_mixed_lots INTEGER NOT NULL DEFAULT 1 CHECK(allow_mixed_lots IN (0,1)), max_qty_per_bin INTEGER NOT NULL DEFAULT 0 CHECK(max_qty_per_bin >= 0), active INTEGER
    NOT NULL DEFAULT 1 CHECK(active IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_putaway_tasks ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL
    REFERENCES warehouses(id), product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES batches(id), suggested_bin_id INTEGER REFERENCES
    wo_bins(id), bin_id INTEGER REFERENCES wo_bins(id), qty_planned INTEGER NOT NULL CHECK(qty_planned > 0), qty_done INTEGER NOT NULL DEFAULT 0 CHECK(qty_done >= 0),
    unit_weight_grams INTEGER NOT NULL DEFAULT 0 CHECK(unit_weight_grams >= 0), unit_volume_cm3 INTEGER NOT NULL DEFAULT 0 CHECK(unit_volume_cm3 >= 0), status TEXT NOT
    NULL DEFAULT 'open' CHECK(status IN ( 'open','in_progress','completed','partly_completed','cancelled')), priority INTEGER NOT NULL DEFAULT 100 CHECK(priority BETWEEN
    1 AND 1000), assigned_to INTEGER REFERENCES users(id), source_ref TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT, completed_by INTEGER REFERENCES users(id) );
CREATE TABLE IF NOT EXISTS wo_waves ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), code TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN (
    'draft','released','picking','picked','partly_picked','packing', 'packed','shipped','cancelled')), priority INTEGER NOT NULL DEFAULT 100 CHECK(priority BETWEEN 1 AND
    1000), cut_off_at TEXT, assigned_to INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT
    NULL DEFAULT CURRENT_TIMESTAMP, released_at TEXT, completed_at TEXT, UNIQUE(org_id, code) );
CREATE TABLE IF NOT EXISTS wo_wave_orders ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, wave_id INTEGER NOT NULL REFERENCES
    wo_waves(id) ON DELETE CASCADE, sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), sequence INTEGER NOT NULL DEFAULT 1 CHECK(sequence > 0), status TEXT NOT
    NULL DEFAULT 'pending' CHECK(status IN ( 'pending','allocated','picking','picked','short','packed','shipped','cancelled')), created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, UNIQUE(org_id, wave_id, sales_order_id) );
CREATE TABLE IF NOT EXISTS wo_pick_allocations ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, wave_id INTEGER NOT NULL
    REFERENCES wo_waves(id) ON DELETE CASCADE, sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), sales_line_id INTEGER NOT NULL REFERENCES sales_lines(id),
    product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES batches(id), bin_id INTEGER REFERENCES wo_bins(id), reservation_id INTEGER
    REFERENCES reservations(id), reservation_created INTEGER NOT NULL DEFAULT 0 CHECK(reservation_created IN (0,1)), qty_allocated INTEGER NOT NULL CHECK(qty_allocated >
    0), qty_picked INTEGER NOT NULL DEFAULT 0 CHECK(qty_picked >= 0), route_sequence INTEGER NOT NULL DEFAULT 1000000, status TEXT NOT NULL DEFAULT 'allocated'
    CHECK(status IN ( 'allocated','picking','picked','short','cancelled')), short_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_pick_tasks ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, wave_id INTEGER NOT NULL REFERENCES
    wo_waves(id) ON DELETE CASCADE, allocation_id INTEGER NOT NULL REFERENCES wo_pick_allocations(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), assigned_to INTEGER REFERENCES users(id), route_sequence INTEGER NOT NULL DEFAULT 1000000, status TEXT NOT NULL DEFAULT 'open' CHECK(status IN (
    'open','in_progress','completed','short','cancelled')), qty_planned INTEGER NOT NULL CHECK(qty_planned > 0), qty_picked INTEGER NOT NULL DEFAULT 0 CHECK(qty_picked >=
    0), started_at TEXT, completed_at TEXT, completed_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_cartons ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), sales_order_id INTEGER REFERENCES sales_orders(id), wave_id INTEGER REFERENCES wo_waves(id), code TEXT NOT NULL, carton_type TEXT NOT NULL DEFAULT
    'box', status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ( 'open','closed','shipped','delivered','returned','void')), tare_weight_grams INTEGER NOT NULL DEFAULT 0
    CHECK(tare_weight_grams >= 0), max_weight_grams INTEGER NOT NULL DEFAULT 0 CHECK(max_weight_grams >= 0), max_volume_cm3 INTEGER NOT NULL DEFAULT 0
    CHECK(max_volume_cm3 >= 0), length_mm INTEGER NOT NULL DEFAULT 0 CHECK(length_mm >= 0), width_mm INTEGER NOT NULL DEFAULT 0 CHECK(width_mm >= 0), height_mm INTEGER
    NOT NULL DEFAULT 0 CHECK(height_mm >= 0), gross_weight_grams INTEGER NOT NULL DEFAULT 0 CHECK(gross_weight_grams >= 0), dimensional_weight_grams INTEGER NOT NULL
    DEFAULT 0 CHECK(dimensional_weight_grams >= 0), billable_weight_grams INTEGER NOT NULL DEFAULT 0 CHECK(billable_weight_grams >= 0), packed_by INTEGER REFERENCES
    users(id), packed_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(org_id, code) );
CREATE TABLE IF NOT EXISTS wo_carton_items ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, carton_id INTEGER NOT NULL REFERENCES
    wo_cartons(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER REFERENCES batches(id), sales_line_id INTEGER REFERENCES
    sales_lines(id), qty INTEGER NOT NULL CHECK(qty > 0), unit_weight_grams INTEGER NOT NULL DEFAULT 0 CHECK(unit_weight_grams >= 0), unit_volume_cm3 INTEGER NOT NULL
    DEFAULT 0 CHECK(unit_volume_cm3 >= 0), created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_carriers ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, code TEXT NOT NULL, name TEXT NOT NULL,
    service_levels TEXT NOT NULL DEFAULT '', tracking_url_template TEXT NOT NULL DEFAULT '', contact_email TEXT NOT NULL DEFAULT '', contact_phone TEXT NOT NULL DEFAULT
    '', active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL
    DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, code) );
CREATE TABLE IF NOT EXISTS wo_shipments ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES
    warehouses(id), sales_order_id INTEGER NOT NULL REFERENCES sales_orders(id), carrier_id INTEGER REFERENCES wo_carriers(id), service_level TEXT NOT NULL DEFAULT '',
    tracking_number TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'created' CHECK(status IN ( 'created','dispatched','in_transit','out_for_delivery','delivered',
    'exception','returned','cancelled')), recipient_name TEXT NOT NULL DEFAULT '', recipient_phone TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT '', city TEXT
    NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '', postal_code TEXT NOT NULL DEFAULT '', country TEXT NOT NULL DEFAULT '', freight_cents INTEGER NOT NULL DEFAULT 0
    CHECK(freight_cents >= 0), declared_value_cents INTEGER NOT NULL DEFAULT 0 CHECK(declared_value_cents >= 0), promised_date TEXT, dispatched_at TEXT, delivered_at
    TEXT, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL
    DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, tracking_number) );
CREATE TABLE IF NOT EXISTS wo_shipment_cartons ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, shipment_id INTEGER NOT NULL
    REFERENCES wo_shipments(id) ON DELETE CASCADE, carton_id INTEGER NOT NULL REFERENCES wo_cartons(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(org_id, carton_id) );
CREATE TABLE IF NOT EXISTS wo_tracking_events ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, shipment_id INTEGER NOT NULL
    REFERENCES wo_shipments(id) ON DELETE CASCADE, status TEXT NOT NULL, location TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT
    NULL DEFAULT CURRENT_TIMESTAMP, source TEXT NOT NULL DEFAULT 'manual', created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_delivery_exceptions ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, shipment_id INTEGER NOT NULL
    REFERENCES wo_shipments(id) ON DELETE CASCADE, exception_type TEXT NOT NULL CHECK(exception_type IN (
    'address','damaged','lost','refused','delayed','customs','other')), severity TEXT NOT NULL DEFAULT 'medium' CHECK(severity IN ('low','medium','high','critical')),
    description TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','investigating','resolved','closed')), resolution TEXT NOT NULL DEFAULT '',
    opened_by INTEGER REFERENCES users(id), resolved_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resolved_at TEXT );
CREATE TABLE IF NOT EXISTS wo_serials ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES
    products(id), batch_id INTEGER REFERENCES batches(id), warehouse_id INTEGER REFERENCES warehouses(id), bin_id INTEGER REFERENCES wo_bins(id), sales_order_id INTEGER
    REFERENCES sales_orders(id), customer_id INTEGER REFERENCES customers(id), shipment_id INTEGER REFERENCES wo_shipments(id), serial_number TEXT NOT NULL, status TEXT
    NOT NULL DEFAULT 'in_stock' CHECK(status IN ( 'received','in_stock','quarantine','reserved','picked','packed', 'shipped','delivered','returned','scrapped','lost')),
    warranty_until TEXT, note TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT
    CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, serial_number) );
CREATE TABLE IF NOT EXISTS wo_serial_events ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, serial_id INTEGER NOT NULL REFERENCES
    wo_serials(id) ON DELETE CASCADE, from_status TEXT NOT NULL DEFAULT '', to_status TEXT NOT NULL, warehouse_id INTEGER REFERENCES warehouses(id), bin_id INTEGER
    REFERENCES wo_bins(id), sales_order_id INTEGER REFERENCES sales_orders(id), customer_id INTEGER REFERENCES customers(id), shipment_id INTEGER REFERENCES
    wo_shipments(id), note TEXT NOT NULL DEFAULT '', user_id INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_kits ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, finished_product_id INTEGER NOT NULL
    REFERENCES products(id), code TEXT NOT NULL, name TEXT NOT NULL, yield_qty INTEGER NOT NULL DEFAULT 1 CHECK(yield_qty > 0), active INTEGER NOT NULL DEFAULT 1
    CHECK(active IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at
    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id, code) );
CREATE TABLE IF NOT EXISTS wo_kit_components ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, kit_id INTEGER NOT NULL REFERENCES
    wo_kits(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK(qty > 0), scrap_bps INTEGER NOT NULL DEFAULT 0
    CHECK(scrap_bps BETWEEN 0 AND 10000), sequence INTEGER NOT NULL DEFAULT 1 CHECK(sequence > 0), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,
    kit_id, product_id) );
CREATE TABLE IF NOT EXISTS wo_kit_orders ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, kit_id INTEGER NOT NULL REFERENCES
    wo_kits(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), direction TEXT NOT NULL CHECK(direction IN ('assembly','disassembly')), qty INTEGER NOT NULL
    CHECK(qty > 0), status TEXT NOT NULL DEFAULT 'planned' CHECK(status IN ( 'planned','in_progress','completed','cancelled')), output_lot TEXT NOT NULL DEFAULT '',
    output_expiry_date TEXT, finished_batch_id INTEGER REFERENCES batches(id), total_cost_cents INTEGER NOT NULL DEFAULT 0 CHECK(total_cost_cents >= 0), unit_cost_cents
    INTEGER NOT NULL DEFAULT 0 CHECK(unit_cost_cents >= 0), assigned_to INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES
    users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT, completed_by INTEGER REFERENCES users(id) );
CREATE TABLE IF NOT EXISTS wo_kit_order_lines ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, kit_order_id INTEGER NOT NULL
    REFERENCES wo_kit_orders(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES batches(id), direction TEXT
    NOT NULL CHECK(direction IN ('consumed','produced')), qty INTEGER NOT NULL CHECK(qty > 0), unit_cost_cents INTEGER NOT NULL DEFAULT 0 CHECK(unit_cost_cents >= 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_quality_holds ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL
    REFERENCES warehouses(id), product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES batches(id), bin_id INTEGER REFERENCES
    wo_bins(id), recall_id INTEGER, qty_held INTEGER NOT NULL CHECK(qty_held > 0), qty_released INTEGER NOT NULL DEFAULT 0 CHECK(qty_released >= 0), reason TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'quality' CHECK(category IN ( 'quality','damage','expiry','recall','supplier','count','other')), status TEXT NOT NULL DEFAULT
    'quarantine' CHECK(status IN ( 'quarantine','partly_released','released','scrapped')), review_date TEXT, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER
    REFERENCES users(id), released_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, released_at TEXT );
CREATE TABLE IF NOT EXISTS wo_recalls ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, product_id INTEGER REFERENCES products(id),
    lot TEXT NOT NULL, reason TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'high' CHECK(severity IN ('low','medium','high','critical')), status TEXT NOT NULL DEFAULT
    'open' CHECK(status IN ( 'open','notifying','recovering','closed','cancelled')), qty_on_hand INTEGER NOT NULL DEFAULT 0 CHECK(qty_on_hand >= 0), qty_shipped INTEGER
    NOT NULL DEFAULT 0 CHECK(qty_shipped >= 0), qty_recovered INTEGER NOT NULL DEFAULT 0 CHECK(qty_recovered >= 0), regulator_ref TEXT NOT NULL DEFAULT '', version
    INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, closed_at TEXT, closed_by INTEGER REFERENCES
    users(id) );
CREATE TABLE IF NOT EXISTS wo_recall_impacts ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, recall_id INTEGER NOT NULL
    REFERENCES wo_recalls(id) ON DELETE CASCADE, batch_id INTEGER REFERENCES batches(id), sales_order_id INTEGER REFERENCES sales_orders(id), customer_id INTEGER
    REFERENCES customers(id), qty_shipped INTEGER NOT NULL DEFAULT 0 CHECK(qty_shipped >= 0), qty_recovered INTEGER NOT NULL DEFAULT 0 CHECK(qty_recovered >= 0),
    notification_status TEXT NOT NULL DEFAULT 'pending' CHECK(notification_status IN ( 'pending','notified','acknowledged','unreachable')), notified_at TEXT,
    acknowledged_at TEXT, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_cycle_plans ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL
    REFERENCES warehouses(id), zone_id INTEGER REFERENCES wo_zones(id), name TEXT NOT NULL, abc_class TEXT NOT NULL DEFAULT 'A' CHECK(abc_class IN ('A','B','C','all')),
    frequency_days INTEGER NOT NULL DEFAULT 30 CHECK(frequency_days BETWEEN 1 AND 3650), blind INTEGER NOT NULL DEFAULT 1 CHECK(blind IN (0,1)), variance_threshold_qty
    INTEGER NOT NULL DEFAULT 0 CHECK(variance_threshold_qty >= 0), variance_threshold_bps INTEGER NOT NULL DEFAULT 0 CHECK(variance_threshold_bps BETWEEN 0 AND 10000),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), last_generated_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_cycle_counts ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, plan_id INTEGER REFERENCES
    wo_cycle_plans(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'open' CHECK(status IN (
    'open','counting','counted','approved','rejected','cancelled')), blind INTEGER NOT NULL DEFAULT 1 CHECK(blind IN (0,1)), due_date TEXT, assigned_to INTEGER REFERENCES
    users(id), recounts INTEGER NOT NULL DEFAULT 0 CHECK(recounts >= 0), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT
    NULL DEFAULT CURRENT_TIMESTAMP, submitted_at TEXT, approved_at TEXT, approved_by INTEGER REFERENCES users(id) );
CREATE TABLE IF NOT EXISTS wo_cycle_lines ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, count_id INTEGER NOT NULL REFERENCES
    wo_cycle_counts(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL REFERENCES batches(id), bin_id INTEGER
    REFERENCES wo_bins(id), abc_class TEXT NOT NULL DEFAULT 'C' CHECK(abc_class IN ('A','B','C')), expected_qty INTEGER NOT NULL CHECK(expected_qty >= 0), counted_qty
    INTEGER CHECK(counted_qty IS NULL OR counted_qty >= 0), counted_by INTEGER REFERENCES users(id), counted_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(org_id, count_id, batch_id, bin_id) );
CREATE TABLE IF NOT EXISTS wo_replenishment_rules ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL
    REFERENCES warehouses(id), product_id INTEGER NOT NULL REFERENCES products(id), pick_bin_id INTEGER NOT NULL REFERENCES wo_bins(id), reserve_zone_id INTEGER
    REFERENCES wo_zones(id), min_qty INTEGER NOT NULL CHECK(min_qty >= 0), max_qty INTEGER NOT NULL CHECK(max_qty > 0), priority INTEGER NOT NULL DEFAULT 100
    CHECK(priority BETWEEN 1 AND 1000), active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES
    users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, CHECK(max_qty > min_qty), UNIQUE(org_id, product_id, pick_bin_id) );
CREATE TABLE IF NOT EXISTS wo_replenishment_tasks ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, rule_id INTEGER REFERENCES
    wo_replenishment_rules(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER NOT NULL
    REFERENCES batches(id), from_bin_id INTEGER NOT NULL REFERENCES wo_bins(id), to_bin_id INTEGER NOT NULL REFERENCES wo_bins(id), qty_planned INTEGER NOT NULL
    CHECK(qty_planned > 0), qty_done INTEGER NOT NULL DEFAULT 0 CHECK(qty_done >= 0), status TEXT NOT NULL DEFAULT 'open' CHECK(status IN (
    'open','in_progress','completed','partly_completed','cancelled')), priority INTEGER NOT NULL DEFAULT 100 CHECK(priority BETWEEN 1 AND 1000), assigned_to INTEGER
    REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at
    TEXT, completed_by INTEGER REFERENCES users(id) );
CREATE TABLE IF NOT EXISTS wo_labour_tasks ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER REFERENCES
    warehouses(id), task_type TEXT NOT NULL CHECK(task_type IN ( 'putaway','picking','packing','shipping','cycle_count',
    'replenishment','kit','quality','recall','general')), title TEXT NOT NULL, ref_type TEXT NOT NULL DEFAULT '', ref_id INTEGER, assigned_to INTEGER REFERENCES
    users(id), status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ( 'open','in_progress','completed','cancelled')), priority INTEGER NOT NULL DEFAULT 100 CHECK(priority
    BETWEEN 1 AND 1000), units_planned INTEGER NOT NULL DEFAULT 0 CHECK(units_planned >= 0), units_done INTEGER NOT NULL DEFAULT 0 CHECK(units_done >= 0), minutes_worked
    INTEGER NOT NULL DEFAULT 0 CHECK(minutes_worked >= 0), due_at TEXT, started_at TEXT, completed_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER
    REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS wo_labour_events ( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, task_id INTEGER NOT NULL REFERENCES
    wo_labour_tasks(id) ON DELETE CASCADE, event TEXT NOT NULL, user_id INTEGER REFERENCES users(id), units_done INTEGER NOT NULL DEFAULT 0, minutes_worked INTEGER NOT
    NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE INDEX IF NOT EXISTS idx_wo_zones_org_wh ON wo_zones(org_id, warehouse_id, active);
CREATE INDEX IF NOT EXISTS idx_wo_bins_org_wh ON wo_bins(org_id, warehouse_id, status, pick_sequence);
CREATE INDEX IF NOT EXISTS idx_wo_bins_zone ON wo_bins(zone_id, pick_sequence);
CREATE INDEX IF NOT EXISTS idx_wo_bin_stock_batch ON wo_bin_stock(org_id, batch_id);
CREATE INDEX IF NOT EXISTS idx_wo_bin_stock_product ON wo_bin_stock(org_id, warehouse_id, product_id);
CREATE INDEX IF NOT EXISTS idx_wo_bin_movements_batch ON wo_bin_movements(org_id, batch_id, id);
CREATE INDEX IF NOT EXISTS idx_wo_putaway_status ON wo_putaway_tasks(org_id, warehouse_id, status, priority);
CREATE INDEX IF NOT EXISTS idx_wo_waves_status ON wo_waves(org_id, warehouse_id, status, priority);
CREATE INDEX IF NOT EXISTS idx_wo_alloc_order ON wo_pick_allocations(org_id, sales_order_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_alloc_batch ON wo_pick_allocations(org_id, batch_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_pick_tasks_wave ON wo_pick_tasks(org_id, wave_id, route_sequence);
CREATE INDEX IF NOT EXISTS idx_wo_cartons_order ON wo_cartons(org_id, sales_order_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_shipments_order ON wo_shipments(org_id, sales_order_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_tracking_shipment ON wo_tracking_events(org_id, shipment_id, id);
CREATE INDEX IF NOT EXISTS idx_wo_serials_product ON wo_serials(org_id, product_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_serials_batch ON wo_serials(org_id, batch_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_holds_batch ON wo_quality_holds(org_id, batch_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_recalls_lot ON wo_recalls(org_id, lot, status);
CREATE INDEX IF NOT EXISTS idx_wo_cycle_counts_status ON wo_cycle_counts(org_id, warehouse_id, status);
CREATE INDEX IF NOT EXISTS idx_wo_replen_status ON wo_replenishment_tasks(org_id, warehouse_id, status, priority);
CREATE INDEX IF NOT EXISTS idx_wo_labour_assignee ON wo_labour_tasks(org_id, assigned_to, status, due_at);
CREATE INDEX IF NOT EXISTS idx_wo_labour_type ON wo_labour_tasks(org_id, task_type, status);
"""


ZONE_TYPES = ("receiving", "storage", "pick", "reserve", "bulk", "quarantine", "chilled", "frozen", "dispatch", "returns")
BIN_TYPES = ("receiving", "storage", "pick_face", "reserve", "bulk", "quarantine", "dispatch", "returns", "damaged")
BIN_STATUSES = ("available", "blocked", "maintenance", "full", "inactive")
SERIAL_TRANSITIONS = {"received": {"in_stock", "quarantine", "scrapped", "lost"}, "in_stock": {"quarantine", "reserved", "picked", "scrapped", "lost"},
    "quarantine": {"in_stock", "scrapped", "lost"}, "reserved": {"in_stock", "picked", "quarantine"},
    "picked": {"packed", "in_stock", "quarantine"}, "packed": {"shipped", "in_stock", "quarantine"}, "shipped": {"delivered", "returned", "lost"}, "delivered": {"returned"},
    "returned": {"in_stock", "quarantine", "scrapped"}, "scrapped": set(), "lost": {"in_stock", "returned"},}
SHIPMENT_TRANSITIONS = {"created": {"dispatched", "cancelled"}, "dispatched": {"in_transit", "out_for_delivery", "delivered", "exception", "returned"},
    "in_transit": {"out_for_delivery", "delivered", "exception", "returned"}, "out_for_delivery": {"delivered", "exception", "returned"},
    "exception": {"in_transit", "out_for_delivery", "delivered", "returned"}, "delivered": {"returned"}, "returned": set(), "cancelled": set(),}
LABOUR_TYPES = ("putaway", "picking", "packing", "shipping", "cycle_count", "replenishment", "kit", "quality", "recall", "general")


def _core():
    """Resolve core helpers lazily so parent import order cannot deadlock."""
    module = sys.modules.get("stockvault.app")
    if module is None or not hasattr(module, "ApiError"):
        from . import app as module
    return module


def _error(status, message, code="error"):
    raise _core().ApiError(status, message, code)


def _text(body, field, required=True, max_len=500, default=None):
    value = body.get(field, default)
    return _core().clean_text(value, field, required=required, max_len=max_len)


def _int(body, field, minimum=None, maximum=10000000000, default=None):
    value = body.get(field, default)
    return _core().clean_int(value, field, minimum, maximum)


def _date(body, field, required=False, default=None):
    return _core().clean_date(body.get(field, default), field, required=required)


def _choice(body, field, choices, default=None):
    value = _text(body, field, required=default is None, max_len=80, default=default)
    if value not in choices:
        _error(422, field + " is not an allowed value")
    return value


def _bool(body, field, default=False):
    value = body.get(field, default)
    if not isinstance(value, bool):
        _error(422, field + " must be true or false")
    return 1 if value else 0


def _lines(body, field="lines", maximum=200):
    value = body.get(field)
    if not isinstance(value, list) or not value or len(value) > maximum:
        _error(422, field + " must be a non empty list")
    if any(not isinstance(item, dict) for item in value):
        _error(422, field + " items must be objects")
    return value


def _id_list(body, field, maximum=200):
    value = body.get(field)
    if not isinstance(value, list) or not value or len(value) > maximum:
        _error(422, field + " must be a non empty list")
    result = []
    for item in value:
        result.append(_core().clean_int(item, field, 1))
    if len(set(result)) != len(result):
        _error(422, field + " must not contain duplicates")
    return result


def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _today():
    return date.today().isoformat()


def _code(prefix):
    return prefix + secrets.token_hex(4).upper()


def _ceil_div(numerator, denominator):
    return (numerator + denominator - 1) // denominator if denominator else 0

class WarehouseOpsService:
    """Warehouse execution service bound to one StockVault application."""

    def __init__(self, app):
        self.app = app
        self.db = app.db
        self.db.connect().executescript(SCHEMA)

    # ------------------------------------------------------------------
    # Shared plumbing
    # ------------------------------------------------------------------
    def _require(self, ctx, role="viewer", scope="read"):
        self.app.require(ctx, role, scope)

    def _read(self, ctx):
        self._require(ctx, "viewer", "read")

    def _write(self, ctx, role="staff"):
        self._require(ctx, role, "write")

    def _audit(self, conn, ctx, action, entity, entity_id=None, details=None):
        self.app.audit(conn, ctx["org_id"], ctx["user_id"], action, entity, entity_id, details or {})

    def _row(self, conn, ctx, table, row_id, label="record"):
        row = conn.execute("SELECT * FROM %s WHERE org_id=? AND id=?" % table, (ctx["org_id"], row_id)).fetchone()
        if not row:
            _error(404, label + " not found")
        return dict(row)

    def _core_row(self, ctx, table, row_id):
        return self.app.get_org_row(table, ctx["org_id"], row_id)

    def _insert(self, conn, table, values):
        columns = list(values.keys())
        sql = "INSERT INTO %s(%s) VALUES(%s)" % (table, ",".join(columns), ",".join("?" for _ in columns))
        try:
            return conn.execute(sql, [values[column] for column in columns]).lastrowid
        except sqlite3.IntegrityError:
            _error(409, "that record already exists or breaks a warehouse rule")

    def _update(self, conn, ctx, table, row_id, values, label="record"):
        if not values:
            _error(422, "nothing to update")
        current = self._row(conn, ctx, table, row_id, label)
        if "version" in current:
            values = dict(values)
            values["version"] = current["version"] + 1
        assignments = ",".join(column + "=?" for column in values)
        try:
            cursor = conn.execute("UPDATE %s SET %s WHERE org_id=? AND id=?" % (table, assignments), list(values.values()) + [ctx["org_id"], row_id])
        except sqlite3.IntegrityError:
            _error(409, "that record already exists or breaks a warehouse rule")
        if cursor.rowcount != 1:
            _error(404, label + " not found")
        return self._row(conn, ctx, table, row_id, label)

    def _pagination(self, query):
        normalised = {}
        for key, value in (query or {}).items():
            normalised[key] = value if isinstance(value, list) else [value]
        return self.app.pagination(normalised)

    def _query_value(self, query, field, default=""):
        value = (query or {}).get(field, default)
        if isinstance(value, list):
            return value[0] if value else default
        return value

    def _query_int(self, query, field):
        value = self._query_value(query, field, "")
        if value in ("", None):
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            _error(422, field + " must be a whole number")
        if parsed < 1:
            _error(422, field + " must be positive")
        return parsed

    def _list(self, ctx, query, sql, params, count_sql=None):
        self._read(ctx)
        limit, offset = self._pagination(query)
        if count_sql:
            total = self.db.one(count_sql, params)["c"]
        else:
            total = None
        rows = self.db.query(sql + " LIMIT ? OFFSET ?", list(params) + [limit, offset])
        result = {"items": rows, "limit": limit, "offset": offset}
        if total is not None:
            result["total"] = total
        return result

    def _member(self, conn, ctx, user_id, field="assigned_to"):
        if user_id is None:
            return None
        user_id = _core().clean_int(user_id, field, 1)
        row = conn.execute("SELECT user_id FROM memberships WHERE org_id=? AND user_id=?", (ctx["org_id"], user_id)).fetchone()
        if not row:
            _error(422, field + " is not a member of this organisation")
        return user_id

    def _optional_member(self, conn, ctx, body, field="assigned_to"):
        if body.get(field) is None:
            return None
        return self._member(conn, ctx, body.get(field), field)

    def _balances(self, conn, ctx, warehouse_id=None, product_id=None):
        return self.app.batch_balances(conn, ctx["org_id"], product_id=product_id, warehouse_id=warehouse_id)

    def _balance_map(self, conn, ctx, warehouse_id=None, product_id=None):
        return {row["id"]: row for row in self._balances(conn, ctx, warehouse_id, product_id)}

    def _held_map(self, conn, ctx, batch_id=None):
        sql = """SELECT batch_id, SUM(qty_held - qty_released) AS held FROM wo_quality_holds WHERE org_id=? AND status IN ('quarantine','partly_released')"""
        params = [ctx["org_id"]]
        if batch_id:
            sql += " AND batch_id=?"
            params.append(batch_id)
        sql += " GROUP BY batch_id"
        return {row["batch_id"]: row["held"] or 0 for row in conn.execute(sql, params).fetchall()}

    def _held_qty(self, conn, ctx, batch_id):
        return self._held_map(conn, ctx, batch_id).get(batch_id, 0)

    def _operational_available(self, conn, ctx, batch):
        return max(0, batch["available"] - self._held_qty(conn, ctx, batch["id"]))

    def _located_map(self, conn, ctx, batch_id=None):
        sql = """SELECT batch_id, SUM(qty) AS qty FROM wo_bin_stock WHERE org_id=?"""
        params = [ctx["org_id"]]
        if batch_id:
            sql += " AND batch_id=?"
            params.append(batch_id)
        sql += " GROUP BY batch_id"
        return {row["batch_id"]: row["qty"] or 0 for row in conn.execute(sql, params).fetchall()}

    def _bin_usage(self, conn, ctx, bin_id):
        row = conn.execute(
            """SELECT COALESCE(SUM(qty),0) AS units, COALESCE(SUM(qty * unit_weight_grams),0) AS weight_grams, COALESCE(SUM(qty * unit_volume_cm3),0) AS volume_cm3,
                COUNT(DISTINCT product_id) AS products, COUNT(DISTINCT batch_id) AS batches FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND qty>0""",
            (ctx["org_id"], bin_id)).fetchone()
        return dict(row)

    def _capacity_view(self, conn, ctx, bin_row):
        usage = self._bin_usage(conn, ctx, bin_row["id"])
        view = dict(bin_row)
        view["used_units"] = usage["units"]
        view["used_weight_grams"] = usage["weight_grams"]
        view["used_volume_cm3"] = usage["volume_cm3"]
        view["product_count"] = usage["products"]
        view["batch_count"] = usage["batches"]
        for used, capacity, label in (("used_units", "capacity_units", "units"), ("used_weight_grams", "capacity_weight_grams", "weight"), ("used_volume_cm3", "capacity_volume_cm3", "volume")):
            limit = bin_row[capacity]
            view[label + "_utilisation_bps"] = (min(10000, view[used] * 10000 // limit) if limit else 0)
            view["free_" + label] = max(0, limit - view[used]) if limit else None
        view["utilisation_bps"] = max(view["units_utilisation_bps"], view["weight_utilisation_bps"], view["volume_utilisation_bps"])
        return view

    def _check_bin_capacity(self, conn, ctx, bin_row, batch, qty, unit_weight=0, unit_volume=0):
        if bin_row["status"] != "available":
            _error(409, "bin is not available for stock")
        usage = self._bin_usage(conn, ctx, bin_row["id"])
        if bin_row["capacity_units"] and usage["units"] + qty > bin_row["capacity_units"]:
            _error(409, "bin unit capacity would be exceeded")
        if (bin_row["capacity_weight_grams"] and unit_weight and usage["weight_grams"] + qty * unit_weight > bin_row["capacity_weight_grams"]):
            _error(409, "bin weight capacity would be exceeded")
        if (bin_row["capacity_volume_cm3"] and unit_volume and usage["volume_cm3"] + qty * unit_volume > bin_row["capacity_volume_cm3"]):
            _error(409, "bin volume capacity would be exceeded")
        existing = conn.execute("""SELECT product_id, batch_id FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND qty>0""", (ctx["org_id"], bin_row["id"])).fetchall()
        if not bin_row["mixed_products"] and any(row["product_id"] != batch["product_id"] for row in existing):
            _error(409, "bin does not allow mixed products")
        if not bin_row["mixed_lots"] and any(row["batch_id"] != batch["id"] for row in existing):
            _error(409, "bin does not allow mixed lots")

    def _add_bin_stock(self, conn, ctx, bin_row, batch, qty, reason, ref_type="", ref_id=None, unit_weight=0, unit_volume=0, note=""):
        if qty <= 0:
            _error(422, "bin stock quantity must be positive")
        if bin_row["warehouse_id"] != batch["warehouse_id"]:
            _error(422, "bin and batch warehouses must match")
        self._check_bin_capacity(conn, ctx, bin_row, batch, qty, unit_weight, unit_volume)
        current = conn.execute("SELECT * FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=?", (ctx["org_id"], bin_row["id"], batch["id"])).fetchone()
        if current:
            conn.execute(
                """UPDATE wo_bin_stock SET qty=qty+?, unit_weight_grams=CASE WHEN ?>0 THEN ? ELSE unit_weight_grams END, unit_volume_cm3=CASE WHEN ?>0 THEN ? ELSE
                    unit_volume_cm3 END, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (qty, unit_weight, unit_weight, unit_volume, unit_volume, current["id"]))
        else:
            self._insert(conn, "wo_bin_stock", {"org_id": ctx["org_id"], "warehouse_id": bin_row["warehouse_id"],
                "bin_id": bin_row["id"], "product_id": batch["product_id"], "batch_id": batch["id"], "qty": qty, "unit_weight_grams": unit_weight, "unit_volume_cm3": unit_volume})
        self._insert(conn, "wo_bin_movements", {"org_id": ctx["org_id"], "warehouse_id": bin_row["warehouse_id"], "bin_id": bin_row["id"], "product_id": batch["product_id"],
            "batch_id": batch["id"], "delta": qty, "reason": reason, "ref_type": ref_type, "ref_id": ref_id, "user_id": ctx["user_id"], "note": note})

    def _remove_bin_stock(self, conn, ctx, bin_id, batch, qty, reason, ref_type="", ref_id=None, note="", strict=True):
        current = conn.execute("SELECT * FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=?", (ctx["org_id"], bin_id, batch["id"])).fetchone()
        available = current["qty"] if current else 0
        if strict and available < qty:
            _error(409, "bin does not hold enough of this batch")
        moved = min(qty, available)
        if moved:
            conn.execute("""UPDATE wo_bin_stock SET qty=qty-?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?""", (moved, current["id"]))
            self._insert(conn, "wo_bin_movements", {"org_id": ctx["org_id"], "warehouse_id": batch["warehouse_id"], "bin_id": bin_id, "product_id": batch["product_id"],
                "batch_id": batch["id"], "delta": -moved, "reason": reason, "ref_type": ref_type, "ref_id": ref_id, "user_id": ctx["user_id"], "note": note})
        return moved

    def _drain_bin_stock(self, conn, ctx, batch, qty, reason, ref_type="", ref_id=None):
        """Remove located stock in route order, tolerating unlocated stock."""
        remaining = qty
        rows = conn.execute("""SELECT s.bin_id, s.qty FROM wo_bin_stock s JOIN wo_bins b ON b.id=s.bin_id WHERE s.org_id=? AND s.batch_id=? AND s.qty>0 ORDER BY b.pick_sequence, b.id""",
            (ctx["org_id"], batch["id"])).fetchall()
        for row in rows:
            if remaining <= 0:
                break
            moved = self._remove_bin_stock(conn, ctx, row["bin_id"], batch, min(remaining, row["qty"]), reason, ref_type, ref_id, strict=False)
            remaining -= moved
        return qty - remaining

    def _create_labour(self, conn, ctx, task_type, title, warehouse_id=None, assigned_to=None, units=0, ref_type="", ref_id=None, priority=100):
        return self._insert(conn, "wo_labour_tasks", {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "task_type": task_type, "title": title, "ref_type": ref_type,
            "ref_id": ref_id, "assigned_to": assigned_to, "priority": priority, "units_planned": units, "created_by": ctx["user_id"]})

    def _finish_linked_labour(self, conn, ctx, ref_type, ref_id, units):
        conn.execute(
            """UPDATE wo_labour_tasks SET status='completed', units_done=?, completed_at=CURRENT_TIMESTAMP, version=version+1 WHERE org_id=? AND ref_type=? AND ref_id=?
                AND status IN ('open','in_progress')""",
            (units, ctx["org_id"], ref_type, ref_id))

    # ------------------------------------------------------------------
    # Zones, bins and locations
    # ------------------------------------------------------------------
    def create_zone(self, ctx, body):
        self._write(ctx, "manager")
        warehouse_id = _int(body, "warehouse_id", 1)
        self._core_row(ctx, "warehouses", warehouse_id)
        temp_min = body.get("temp_min_c")
        temp_max = body.get("temp_max_c")
        if temp_min is not None:
            temp_min = _core().clean_int(temp_min, "temp_min_c", -100, 100)
        if temp_max is not None:
            temp_max = _core().clean_int(temp_max, "temp_max_c", -100, 100)
        if temp_min is not None and temp_max is not None and temp_min > temp_max:
            _error(422, "temp_min_c cannot exceed temp_max_c")
        values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "code": _text(body, "code", max_len=40).upper(), "name": _text(body, "name", max_len=160),
            "zone_type": _choice(body, "zone_type", ZONE_TYPES, "storage"), "temp_min_c": temp_min, "temp_max_c": temp_max, "hazmat_allowed": _bool(body, "hazmat_allowed"),
            "priority": _int(body, "priority", 1, 1000, 100), "created_by": ctx["user_id"]}
        with self.db.tx() as conn:
            zone_id = self._insert(conn, "wo_zones", values)
            self._audit(conn, ctx, "warehouseops.zone_created", "wo_zone", zone_id, values)
            return self._row(conn, ctx, "wo_zones", zone_id, "zone")

    def list_zones(self, ctx, query):
        where = ["z.org_id=?"]
        params = [ctx["org_id"]]
        warehouse_id = self._query_int(query, "warehouse_id")
        if warehouse_id:
            where.append("z.warehouse_id=?")
            params.append(warehouse_id)
        zone_type = self._query_value(query, "zone_type")
        if zone_type:
            where.append("z.zone_type=?")
            params.append(zone_type)
        sql = """SELECT z.*, w.name AS warehouse_name, COUNT(DISTINCT b.id) AS bin_count FROM wo_zones z JOIN warehouses w ON w.id=z.warehouse_id LEFT JOIN wo_bins b ON
                  b.zone_id=z.id WHERE %s GROUP BY z.id ORDER BY z.warehouse_id, z.priority, z.code""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_zones z WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def zone_detail(self, ctx, zone_id):
        self._read(ctx)
        conn = self.db.connect()
        zone = self._row(conn, ctx, "wo_zones", zone_id, "zone")
        bins = [dict(row) for row in conn.execute("SELECT * FROM wo_bins WHERE org_id=? AND zone_id=? ORDER BY pick_sequence, code", (ctx["org_id"], zone_id)).fetchall()]
        zone["bins"] = [self._capacity_view(conn, ctx, item) for item in bins]
        zone["capacity"] = self._zone_capacity(conn, ctx, zone)
        return zone

    def _zone_capacity(self, conn, ctx, zone):
        bins = [dict(row) for row in conn.execute("SELECT * FROM wo_bins WHERE org_id=? AND zone_id=?", (ctx["org_id"], zone["id"])).fetchall()]
        views = [self._capacity_view(conn, ctx, item) for item in bins]
        result = {"zone_id": zone["id"], "bins": len(views), "available_bins": sum(1 for item in views if item["status"] == "available"),
                  "blocked_bins": sum(1 for item in views if item["status"] != "available")}
        for label in ("units", "weight", "volume"):
            capacity_key = {"units": "capacity_units", "weight": "capacity_weight_grams", "volume": "capacity_volume_cm3"}[label]
            used_key = {"units": "used_units", "weight": "used_weight_grams", "volume": "used_volume_cm3"}[label]
            capacity = sum(item[capacity_key] for item in views)
            used = sum(item[used_key] for item in views)
            result["capacity_" + label] = capacity
            result["used_" + label] = used
            result[label + "_utilisation_bps"] = used * 10000 // capacity if capacity else 0
        result["utilisation_bps"] = max(result["units_utilisation_bps"], result["weight_utilisation_bps"], result["volume_utilisation_bps"])
        return result

    def update_zone(self, ctx, zone_id, body):
        self._write(ctx, "manager")
        updates = {}
        if "name" in body:
            updates["name"] = _text(body, "name", max_len=160)
        if "zone_type" in body:
            updates["zone_type"] = _choice(body, "zone_type", ZONE_TYPES)
        if "priority" in body:
            updates["priority"] = _int(body, "priority", 1, 1000)
        if "hazmat_allowed" in body:
            updates["hazmat_allowed"] = _bool(body, "hazmat_allowed")
        if "active" in body:
            updates["active"] = _bool(body, "active")
        for field in ("temp_min_c", "temp_max_c"):
            if field in body:
                updates[field] = (None if body[field] is None else _core().clean_int(body[field], field, -100, 100))
        updates["updated_at"] = _now_text()
        with self.db.tx() as conn:
            current = self._row(conn, ctx, "wo_zones", zone_id, "zone")
            merged = dict(current)
            merged.update(updates)
            if (merged["temp_min_c"] is not None and merged["temp_max_c"] is not None and merged["temp_min_c"] > merged["temp_max_c"]):
                _error(422, "temp_min_c cannot exceed temp_max_c")
            zone = self._update(conn, ctx, "wo_zones", zone_id, updates, "zone")
            self._audit(conn, ctx, "warehouseops.zone_updated", "wo_zone", zone_id, updates)
            return zone

    def _route_sequence(self, body):
        if body.get("pick_sequence") is not None:
            return _int(body, "pick_sequence", 0, 100000000)
        parts = []
        for field in ("aisle", "bay", "level", "position"):
            raw = str(body.get(field) or "")
            digits = re.sub(r"\D", "", raw)
            parts.append(int(digits) if digits else 0)
        if any(parts):
            return parts[0] * 1000000 + parts[1] * 10000 + parts[2] * 100 + parts[3]
        return 1000000

    def create_bin(self, ctx, body):
        self._write(ctx, "manager")
        zone_id = _int(body, "zone_id", 1)
        length = _int(body, "length_mm", 0, 100000, 0)
        width = _int(body, "width_mm", 0, 100000, 0)
        height = _int(body, "height_mm", 0, 100000, 0)
        volume = _int(body, "capacity_volume_cm3", 0, 10000000000, 0)
        if not volume and length and width and height:
            volume = _ceil_div(length * width * height, 1000)
        with self.db.tx() as conn:
            zone = self._row(conn, ctx, "wo_zones", zone_id, "zone")
            if not zone["active"]:
                _error(409, "zone is inactive")
            values = {"org_id": ctx["org_id"], "warehouse_id": zone["warehouse_id"], "zone_id": zone_id, "code": _text(body, "code", max_len=60).upper(),
                "aisle": _text(body, "aisle", required=False, max_len=20, default=""), "bay": _text(body, "bay", required=False, max_len=20, default=""),
                "level": _text(body, "level", required=False, max_len=20, default=""), "position": _text(body, "position", required=False, max_len=20, default=""),
                "bin_type": _choice(body, "bin_type", BIN_TYPES, "storage"), "status": _choice(body, "status", BIN_STATUSES, "available"),
                "capacity_units": _int(body, "capacity_units", 0, 100000000, 0), "capacity_weight_grams": _int(body, "capacity_weight_grams", 0, 10000000000, 0),
                "capacity_volume_cm3": volume, "length_mm": length, "width_mm": width, "height_mm": height,
                "pick_sequence": self._route_sequence(body), "mixed_products": _bool(body, "mixed_products", True), "mixed_lots": _bool(body, "mixed_lots", True), "created_by": ctx["user_id"]}
            bin_id = self._insert(conn, "wo_bins", values)
            self._audit(conn, ctx, "warehouseops.bin_created", "wo_bin", bin_id, values)
            return self._capacity_view(conn, ctx, self._row(conn, ctx, "wo_bins", bin_id, "bin"))

    def list_bins(self, ctx, query):
        where = ["b.org_id=?"]
        params = [ctx["org_id"]]
        for field, column in (("warehouse_id", "b.warehouse_id"), ("zone_id", "b.zone_id")):
            value = self._query_int(query, field)
            if value:
                where.append(column + "=?")
                params.append(value)
        for field in ("bin_type", "status"):
            value = self._query_value(query, field)
            if value:
                where.append("b.%s=?" % field)
                params.append(value)
        search = self._query_value(query, "q")
        if search:
            where.append("(b.code LIKE ? OR b.aisle LIKE ? OR b.bay LIKE ?)")
            params.extend(["%" + search + "%"] * 3)
        sql = """SELECT b.*, z.code AS zone_code, z.name AS zone_name, w.name AS warehouse_name, COALESCE((SELECT SUM(qty) FROM wo_bin_stock s WHERE s.bin_id=b.id AND
                  s.qty>0),0) AS used_units FROM wo_bins b JOIN wo_zones z ON z.id=b.zone_id JOIN warehouses w ON w.id=b.warehouse_id WHERE %s ORDER BY b.warehouse_id,
                  b.pick_sequence, b.code""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_bins b WHERE " + " AND ".join(where)
        result = self._list(ctx, query, sql, params, count)
        conn = self.db.connect()
        result["items"] = [self._capacity_view(conn, ctx, item) for item in result["items"]]
        return result

    def bin_detail(self, ctx, bin_id):
        self._read(ctx)
        conn = self.db.connect()
        bin_row = self._row(conn, ctx, "wo_bins", bin_id, "bin")
        result = self._capacity_view(conn, ctx, bin_row)
        result["stock"] = [dict(row) for row in conn.execute(
            """SELECT s.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date FROM wo_bin_stock s JOIN products p ON p.id=s.product_id JOIN batches bt ON
                bt.id=s.batch_id WHERE s.org_id=? AND s.bin_id=? AND s.qty>0 ORDER BY bt.expiry_date IS NULL, bt.expiry_date, p.name""",
            (ctx["org_id"], bin_id)).fetchall()]
        result["movements"] = [dict(row) for row in conn.execute("""SELECT * FROM wo_bin_movements WHERE org_id=? AND bin_id=? ORDER BY id DESC LIMIT 100""", (ctx["org_id"], bin_id)).fetchall()]
        return result

    def update_bin(self, ctx, bin_id, body):
        self._write(ctx, "manager")
        updates = {}
        if "status" in body:
            updates["status"] = _choice(body, "status", BIN_STATUSES)
        if "bin_type" in body:
            updates["bin_type"] = _choice(body, "bin_type", BIN_TYPES)
        for field in ("capacity_units", "capacity_weight_grams", "capacity_volume_cm3", "length_mm", "width_mm", "height_mm", "pick_sequence"):
            if field in body:
                updates[field] = _int(body, field, 0, 10000000000)
        for field in ("mixed_products", "mixed_lots"):
            if field in body:
                updates[field] = _bool(body, field)
        for field in ("aisle", "bay", "level", "position"):
            if field in body:
                updates[field] = _text(body, field, required=False, max_len=20)
        updates["updated_at"] = _now_text()
        with self.db.tx() as conn:
            current = self._row(conn, ctx, "wo_bins", bin_id, "bin")
            usage = self._bin_usage(conn, ctx, bin_id)
            checks = (("capacity_units", usage["units"]), ("capacity_weight_grams", usage["weight_grams"]), ("capacity_volume_cm3", usage["volume_cm3"]))
            for field, used in checks:
                if field in updates and updates[field] and updates[field] < used:
                    _error(409, field + " is below current bin usage")
            if "version" in body and body["version"] != current["version"]:
                _error(409, "bin changed since it was loaded")
            updated = self._update(conn, ctx, "wo_bins", bin_id, updates, "bin")
            self._audit(conn, ctx, "warehouseops.bin_updated", "wo_bin", bin_id, updates)
            return self._capacity_view(conn, ctx, updated)

    def locations(self, ctx, query):
        self._read(ctx)
        warehouse_id = self._query_int(query, "warehouse_id")
        product_id = self._query_int(query, "product_id")
        batch_id = self._query_int(query, "batch_id")
        conn = self.db.connect()
        balances = self._balances(conn, ctx, warehouse_id, product_id)
        if batch_id:
            balances = [row for row in balances if row["id"] == batch_id]
        held = self._held_map(conn, ctx)
        located = self._located_map(conn, ctx)
        items = []
        for batch in balances:
            bins = [dict(row) for row in conn.execute(
                """SELECT s.qty, s.unit_weight_grams, s.unit_volume_cm3, b.id AS bin_id, b.code AS bin_code, b.bin_type, b.pick_sequence, z.code AS zone_code, z.name AS
                    zone_name FROM wo_bin_stock s JOIN wo_bins b ON b.id=s.bin_id JOIN wo_zones z ON z.id=b.zone_id WHERE s.org_id=? AND s.batch_id=? AND s.qty>0 ORDER
                    BY b.pick_sequence, b.code""",
                (ctx["org_id"], batch["id"])).fetchall()]
            located_qty = located.get(batch["id"], 0)
            items.append({"batch_id": batch["id"], "product_id": batch["product_id"],
                "sku": batch["sku"], "product_name": batch["product_name"], "warehouse_id": batch["warehouse_id"], "warehouse_name": batch["warehouse_name"], "lot": batch["lot"],
                "expiry_date": batch["expiry_date"], "on_hand": batch["on_hand"], "reserved": batch["reserved"], "available": batch["available"],
                "held": held.get(batch["id"], 0), "located": located_qty, "unlocated": max(0, batch["on_hand"] - located_qty), "location_variance": located_qty - batch["on_hand"], "bins": bins})
        search = self._query_value(query, "q").lower()
        if search:
            items = [item for item in items if search in (item["sku"] + " " + item["product_name"] + " " + item["lot"]).lower()]
        return {"items": items, "total": len(items), "unlocated_units": sum(item["unlocated"] for item in items), "located_units": sum(item["located"] for item in items)}

    def capacity_report(self, ctx, query):
        self._read(ctx)
        warehouse_id = self._query_int(query, "warehouse_id")
        conn = self.db.connect()
        sql = "SELECT * FROM wo_zones WHERE org_id=? AND active=1"
        params = [ctx["org_id"]]
        if warehouse_id:
            sql += " AND warehouse_id=?"
            params.append(warehouse_id)
        zones = [dict(row) for row in conn.execute(sql + " ORDER BY warehouse_id, priority", params)]
        reports = [self._zone_capacity(conn, ctx, zone) for zone in zones]
        bins = self.list_bins(ctx, {"warehouse_id": warehouse_id, "limit": 200} if warehouse_id else {"limit": 200})
        return {"zones": reports, "bins": bins["items"], "full_bins": [item for item in bins["items"] if item["utilisation_bps"] >= 9000],
                "blocked_bins": [item for item in bins["items"] if item["status"] != "available"]}

    # ------------------------------------------------------------------
    # Putaway rules, suggestions and tasks
    # ------------------------------------------------------------------
    def create_putaway_rule(self, ctx, body):
        self._write(ctx, "manager")
        warehouse_id = body.get("warehouse_id")
        product_id = body.get("product_id")
        zone_id = body.get("zone_id")
        bin_type = _text(body, "bin_type", required=False, max_len=40, default="")
        if bin_type and bin_type not in BIN_TYPES:
            _error(422, "bin_type is not an allowed value")
        with self.db.tx() as conn:
            if warehouse_id is not None:
                warehouse_id = _core().clean_int(warehouse_id, "warehouse_id", 1)
                self._core_row(ctx, "warehouses", warehouse_id)
            if product_id is not None:
                product_id = _core().clean_int(product_id, "product_id", 1)
                self._core_row(ctx, "products", product_id)
            if zone_id is not None:
                zone_id = _core().clean_int(zone_id, "zone_id", 1)
                zone = self._row(conn, ctx, "wo_zones", zone_id, "zone")
                if warehouse_id and zone["warehouse_id"] != warehouse_id:
                    _error(422, "zone belongs to another warehouse")
                warehouse_id = warehouse_id or zone["warehouse_id"]
            values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "product_id": product_id, "category": _text(body, "category", required=False, max_len=120, default=""),
                "zone_id": zone_id, "bin_type": bin_type, "priority": _int(body, "priority", 1, 1000, 100), "require_empty_bin": _bool(body, "require_empty_bin"),
                "allow_mixed_lots": _bool(body, "allow_mixed_lots", True), "max_qty_per_bin": _int(body, "max_qty_per_bin", 0, 100000000, 0), "created_by": ctx["user_id"]}
            if not product_id and not values["category"] and not zone_id and not bin_type:
                _error(422, "rule needs a product, category, zone or bin type")
            rule_id = self._insert(conn, "wo_putaway_rules", values)
            self._audit(conn, ctx, "warehouseops.putaway_rule_created", "wo_putaway_rule", rule_id, values)
            return self._row(conn, ctx, "wo_putaway_rules", rule_id, "putaway rule")

    def list_putaway_rules(self, ctx, query):
        sql = """SELECT r.*, p.sku, p.name AS product_name, z.code AS zone_code FROM wo_putaway_rules r LEFT JOIN products p ON p.id=r.product_id LEFT JOIN wo_zones z
                  ON z.id=r.zone_id WHERE r.org_id=? ORDER BY r.priority, r.id"""
        return self._list(ctx, query, sql, [ctx["org_id"]], "SELECT COUNT(*) AS c FROM wo_putaway_rules WHERE org_id=?")

    def update_putaway_rule(self, ctx, rule_id, body):
        self._write(ctx, "manager")
        updates = {}
        if "priority" in body:
            updates["priority"] = _int(body, "priority", 1, 1000)
        if "active" in body:
            updates["active"] = _bool(body, "active")
        if "require_empty_bin" in body:
            updates["require_empty_bin"] = _bool(body, "require_empty_bin")
        if "allow_mixed_lots" in body:
            updates["allow_mixed_lots"] = _bool(body, "allow_mixed_lots")
        if "max_qty_per_bin" in body:
            updates["max_qty_per_bin"] = _int(body, "max_qty_per_bin", 0, 100000000)
        if "category" in body:
            updates["category"] = _text(body, "category", required=False, max_len=120)
        if "bin_type" in body:
            updates["bin_type"] = _choice(body, "bin_type", BIN_TYPES + ("",), "")
        updates["updated_at"] = _now_text()
        with self.db.tx() as conn:
            rule = self._update(conn, ctx, "wo_putaway_rules", rule_id, updates, "putaway rule")
            self._audit(conn, ctx, "warehouseops.putaway_rule_updated", "wo_putaway_rule", rule_id, updates)
            return rule

    def _putaway_candidates(self, conn, ctx, batch, qty, unit_weight=0, unit_volume=0):
        product = self._core_row(ctx, "products", batch["product_id"])
        rules = [dict(row) for row in conn.execute(
            """SELECT * FROM wo_putaway_rules WHERE org_id=? AND active=1 AND (warehouse_id IS NULL OR warehouse_id=?) AND (product_id IS NULL OR product_id=?) AND
                (category='' OR category=?) ORDER BY priority, id""",
            (ctx["org_id"], batch["warehouse_id"], batch["product_id"], product.get("category") or "")).fetchall()]
        held = self._held_qty(conn, ctx, batch["id"])
        bins = [dict(row) for row in conn.execute(
            """SELECT b.*, z.zone_type, z.code AS zone_code, z.priority AS zone_priority FROM wo_bins b JOIN wo_zones z ON z.id=b.zone_id WHERE b.org_id=? AND
                b.warehouse_id=? AND b.status='available' AND z.active=1 ORDER BY b.pick_sequence, b.code""",
            (ctx["org_id"], batch["warehouse_id"])).fetchall()]
        suggestions = []
        for bin_row in bins:
            quarantine_bin = bin_row["bin_type"] == "quarantine" or bin_row["zone_type"] == "quarantine"
            if held and not quarantine_bin:
                continue
            if not held and quarantine_bin:
                continue
            usage = self._bin_usage(conn, ctx, bin_row["id"])
            reasons = []
            score = 100000
            matched_rules = []
            rejected = False
            for rule in rules:
                specific = bool(rule["product_id"] or rule["category"])
                zone_match = not rule["zone_id"] or rule["zone_id"] == bin_row["zone_id"]
                type_match = not rule["bin_type"] or rule["bin_type"] == bin_row["bin_type"]
                if zone_match and type_match and (specific or rule["zone_id"] or rule["bin_type"]):
                    matched_rules.append(rule)
                    score -= (1000 - rule["priority"]) * 10
                    if rule["product_id"]:
                        score -= 5000
                        reasons.append("product rule")
                    elif rule["category"]:
                        score -= 2500
                        reasons.append("category rule")
                    if rule["require_empty_bin"] and usage["units"]:
                        rejected = True
                    if rule["max_qty_per_bin"] and usage["units"] + qty > rule["max_qty_per_bin"]:
                        rejected = True
                    if not rule["allow_mixed_lots"]:
                        other = conn.execute("""SELECT 1 FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id<>? AND qty>0 LIMIT 1""", (ctx["org_id"], bin_row["id"], batch["id"])).fetchone()
                        if other:
                            rejected = True
            if rejected:
                continue
            try:
                self._check_bin_capacity(conn, ctx, bin_row, batch, qty, unit_weight, unit_volume)
            except Exception as exc:
                if getattr(exc, "status", None) == 409:
                    continue
                raise
            same_batch = conn.execute("""SELECT qty FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=? AND qty>0""", (ctx["org_id"], bin_row["id"], batch["id"])).fetchone()
            same_product = conn.execute("""SELECT SUM(qty) AS qty FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND product_id=? AND qty>0""",
                (ctx["org_id"], bin_row["id"], batch["product_id"])).fetchone()
            if same_batch:
                score -= 4000
                reasons.append("same lot already located here")
            elif same_product and same_product["qty"]:
                score -= 1500
                reasons.append("same product already located here")
            if usage["units"] == 0:
                score -= 300
                reasons.append("empty bin")
            if bin_row["bin_type"] in ("storage", "reserve", "bulk"):
                score -= 200
                reasons.append("storage bin type")
            capacity = bin_row["capacity_units"]
            if capacity:
                remaining_after = capacity - usage["units"] - qty
                score += abs(remaining_after) // 10
                reasons.append("capacity fit checked")
            score += bin_row["pick_sequence"] // 1000
            score += bin_row["zone_priority"]
            view = self._capacity_view(conn, ctx, bin_row)
            view["score"] = score
            view["reasons"] = sorted(set(reasons)) or ["available capacity"]
            view["matched_rule_ids"] = [rule["id"] for rule in matched_rules]
            suggestions.append(view)
        suggestions.sort(key=lambda item: (item["score"], item["pick_sequence"], item["code"]))
        return suggestions

    def suggest_putaway(self, ctx, body):
        self._read(ctx)
        batch_id = _int(body, "batch_id", 1)
        qty = _int(body, "qty", 1, 1000000)
        unit_weight = _int(body, "unit_weight_grams", 0, 100000000, 0)
        unit_volume = _int(body, "unit_volume_cm3", 0, 100000000, 0)
        conn = self.db.connect()
        batch = self._balance_map(conn, ctx).get(batch_id)
        if not batch:
            _error(404, "batch not found")
        if qty > batch["on_hand"]:
            _error(409, "putaway quantity exceeds batch stock")
        suggestions = self._putaway_candidates(conn, ctx, batch, qty, unit_weight, unit_volume)
        return {"batch": batch, "qty": qty, "suggestions": suggestions[:20], "held_qty": self._held_qty(conn, ctx, batch_id),
                "unlocated_qty": max(0, batch["on_hand"] - self._located_map(conn, ctx, batch_id).get(batch_id, 0))}

    def create_putaway_task(self, ctx, body):
        self._write(ctx)
        batch_id = _int(body, "batch_id", 1)
        qty = _int(body, "qty", 1, 1000000)
        unit_weight = _int(body, "unit_weight_grams", 0, 100000000, 0)
        unit_volume = _int(body, "unit_volume_cm3", 0, 100000000, 0)
        with self.db.tx() as conn:
            batch = self._balance_map(conn, ctx).get(batch_id)
            if not batch:
                _error(404, "batch not found")
            located = self._located_map(conn, ctx, batch_id).get(batch_id, 0)
            open_qty = conn.execute("""SELECT COALESCE(SUM(qty_planned - qty_done),0) AS qty FROM wo_putaway_tasks WHERE org_id=? AND batch_id=? AND status IN ('open','in_progress')""",
                (ctx["org_id"], batch_id)).fetchone()["qty"]
            if qty > max(0, batch["on_hand"] - located - open_qty):
                _error(409, "putaway quantity exceeds unlocated stock")
            suggested_bin_id = body.get("bin_id") or body.get("suggested_bin_id")
            if suggested_bin_id is not None:
                suggested_bin_id = _core().clean_int(suggested_bin_id, "bin_id", 1)
                bin_row = self._row(conn, ctx, "wo_bins", suggested_bin_id, "bin")
                if bin_row["warehouse_id"] != batch["warehouse_id"]:
                    _error(422, "bin belongs to another warehouse")
                self._check_bin_capacity(conn, ctx, bin_row, batch, qty, unit_weight, unit_volume)
            else:
                candidates = self._putaway_candidates(conn, ctx, batch, qty, unit_weight, unit_volume)
                if not candidates:
                    _error(409, "no bin can accept this putaway")
                suggested_bin_id = candidates[0]["id"]
            assigned_to = self._optional_member(conn, ctx, body)
            values = {"org_id": ctx["org_id"], "warehouse_id": batch["warehouse_id"], "product_id": batch["product_id"], "batch_id": batch_id,
                "suggested_bin_id": suggested_bin_id, "qty_planned": qty, "unit_weight_grams": unit_weight, "unit_volume_cm3": unit_volume,
                "priority": _int(body, "priority", 1, 1000, 100), "assigned_to": assigned_to, "source_ref": _text(body, "source_ref", required=False, max_len=120, default=""),
                "note": _text(body, "note", required=False, max_len=500, default=""), "created_by": ctx["user_id"]}
            task_id = self._insert(conn, "wo_putaway_tasks", values)
            self._create_labour(conn, ctx, "putaway", "Put away batch " + batch["lot"], batch["warehouse_id"], assigned_to, qty, "wo_putaway_task", task_id, values["priority"])
            self._audit(conn, ctx, "warehouseops.putaway_created", "wo_putaway_task", task_id, values)
            return self._putaway_task_view(conn, ctx, task_id)

    def _putaway_task_view(self, conn, ctx, task_id):
        row = conn.execute(
            """SELECT t.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, sb.code AS suggested_bin_code, b.code AS bin_code FROM wo_putaway_tasks t JOIN
                products p ON p.id=t.product_id JOIN batches bt ON bt.id=t.batch_id LEFT JOIN wo_bins sb ON sb.id=t.suggested_bin_id LEFT JOIN wo_bins b ON b.id=t.bin_id
                WHERE t.org_id=? AND t.id=?""",
            (ctx["org_id"], task_id)).fetchone()
        if not row:
            _error(404, "putaway task not found")
        return dict(row)

    def list_putaway_tasks(self, ctx, query):
        where = ["t.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "batch_id", "assigned_to"):
            value = self._query_int(query, field)
            if value:
                where.append("t.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("t.status=?")
            params.append(status)
        sql = """SELECT t.*, p.sku, p.name AS product_name, bt.lot, sb.code AS suggested_bin_code, b.code AS bin_code FROM wo_putaway_tasks t JOIN products p ON
                  p.id=t.product_id JOIN batches bt ON bt.id=t.batch_id LEFT JOIN wo_bins sb ON sb.id=t.suggested_bin_id LEFT JOIN wo_bins b ON b.id=t.bin_id WHERE %s
                  ORDER BY t.priority, t.id""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_putaway_tasks t WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def complete_putaway_task(self, ctx, task_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_putaway_tasks", task_id, "putaway task")
            if task["status"] not in ("open", "in_progress"):
                _error(409, "putaway task is closed")
            remaining = task["qty_planned"] - task["qty_done"]
            qty = _int(body, "qty", 1, 1000000, remaining)
            if qty > remaining:
                _error(409, "putaway quantity exceeds planned quantity")
            bin_id = _int(body, "bin_id", 1, default=task["suggested_bin_id"])
            bin_row = self._row(conn, ctx, "wo_bins", bin_id, "bin")
            batch = self._balance_map(conn, ctx).get(task["batch_id"])
            if not batch or batch["on_hand"] < qty:
                _error(409, "batch stock is no longer available")
            located = self._located_map(conn, ctx, task["batch_id"]).get(task["batch_id"], 0)
            if located + qty > batch["on_hand"]:
                _error(409, "located stock would exceed batch stock")
            unit_weight = _int(body, "unit_weight_grams", 0, 100000000, task["unit_weight_grams"])
            unit_volume = _int(body, "unit_volume_cm3", 0, 100000000, task["unit_volume_cm3"])
            self._add_bin_stock(conn, ctx, bin_row, batch, qty, "putaway", "wo_putaway_task", task_id, unit_weight, unit_volume)
            done = task["qty_done"] + qty
            status = "completed" if done == task["qty_planned"] else "partly_completed"
            if status == "partly_completed" and not _bool(body, "close_partial", False):
                status = "in_progress"
            updates = {"qty_done": done, "bin_id": bin_id, "status": status, "unit_weight_grams": unit_weight, "unit_volume_cm3": unit_volume}
            if status in ("completed", "partly_completed"):
                updates["completed_at"] = _now_text()
                updates["completed_by"] = ctx["user_id"]
                self._finish_linked_labour(conn, ctx, "wo_putaway_task", task_id, done)
            self._update(conn, ctx, "wo_putaway_tasks", task_id, updates, "putaway task")
            self._audit(conn, ctx, "warehouseops.putaway_completed", "wo_putaway_task", task_id, {"bin_id": bin_id, "qty": qty, "status": status})
            return self._putaway_task_view(conn, ctx, task_id)

    def cancel_putaway_task(self, ctx, task_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_putaway_tasks", task_id, "putaway task")
            if task["status"] in ("completed", "cancelled"):
                _error(409, "putaway task is closed")
            self._update(conn, ctx, "wo_putaway_tasks", task_id, {"status": "cancelled"}, "putaway task")
            conn.execute(
                """UPDATE wo_labour_tasks SET status='cancelled', version=version+1 WHERE org_id=? AND ref_type='wo_putaway_task' AND ref_id=? AND status IN
                    ('open','in_progress')""",
                (ctx["org_id"], task_id))
            self._audit(conn, ctx, "warehouseops.putaway_cancelled", "wo_putaway_task", task_id, {"reason": _text(body, "reason", required=False, max_len=300, default="")})
            return self._putaway_task_view(conn, ctx, task_id)

    # ------------------------------------------------------------------
    # Waves, FEFO allocation and picking
    # ------------------------------------------------------------------
    def create_wave(self, ctx, body):
        self._write(ctx)
        warehouse_id = _int(body, "warehouse_id", 1)
        order_ids = _id_list(body, "sales_order_ids")
        self._core_row(ctx, "warehouses", warehouse_id)
        with self.db.tx() as conn:
            assigned_to = self._optional_member(conn, ctx, body)
            for order_id in order_ids:
                order = self._core_row(ctx, "sales_orders", order_id)
                if order["warehouse_id"] != warehouse_id:
                    _error(422, "sales order belongs to another warehouse")
                if order["status"] not in ("draft", "reserved"):
                    _error(409, "sales order cannot enter a picking wave now")
                active = conn.execute(
                    """SELECT wo.wave_id FROM wo_wave_orders wo JOIN wo_waves w ON w.id=wo.wave_id WHERE wo.org_id=? AND wo.sales_order_id=? AND w.status NOT IN
                        ('cancelled','shipped')""",
                    (ctx["org_id"], order_id)).fetchone()
                if active:
                    _error(409, "sales order is already in an active wave")
            code = _text(body, "code", required=False, max_len=60, default="") or _code("WAVE")
            values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "code": code, "name": _text(body, "name", required=False, max_len=160, default=""),
                "priority": _int(body, "priority", 1, 1000, 100), "cut_off_at": _text(body, "cut_off_at", required=False, max_len=40, default="") or None,
                "assigned_to": assigned_to, "created_by": ctx["user_id"]}
            wave_id = self._insert(conn, "wo_waves", values)
            for sequence, order_id in enumerate(order_ids, start=1):
                self._insert(conn, "wo_wave_orders", {"org_id": ctx["org_id"], "wave_id": wave_id, "sales_order_id": order_id, "sequence": sequence})
            self._audit(conn, ctx, "warehouseops.wave_created", "wo_wave", wave_id, {"code": code, "orders": order_ids})
            return self._wave_view(conn, ctx, wave_id)

    def _wave_view(self, conn, ctx, wave_id):
        wave = self._row(conn, ctx, "wo_waves", wave_id, "wave")
        wave["orders"] = [dict(row) for row in conn.execute(
            """SELECT wo.*, s.status AS order_status, s.total_cents, c.name AS customer_name FROM wo_wave_orders wo JOIN sales_orders s ON s.id=wo.sales_order_id LEFT
                JOIN customers c ON c.id=s.customer_id WHERE wo.org_id=? AND wo.wave_id=? ORDER BY wo.sequence""",
            (ctx["org_id"], wave_id)).fetchall()]
        wave["allocations"] = [dict(row) for row in conn.execute(
            """SELECT a.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, b.code AS bin_code, z.code AS zone_code FROM wo_pick_allocations a JOIN products p ON
                p.id=a.product_id JOIN batches bt ON bt.id=a.batch_id LEFT JOIN wo_bins b ON b.id=a.bin_id LEFT JOIN wo_zones z ON z.id=b.zone_id WHERE a.org_id=? AND
                a.wave_id=? ORDER BY a.route_sequence, a.id""",
            (ctx["org_id"], wave_id)).fetchall()]
        wave["pick_tasks"] = [dict(row) for row in conn.execute(
            """SELECT t.*, a.sales_order_id, a.product_id, a.batch_id, a.bin_id, p.sku, bt.lot, b.code AS bin_code FROM wo_pick_tasks t JOIN wo_pick_allocations a ON
                a.id=t.allocation_id JOIN products p ON p.id=a.product_id JOIN batches bt ON bt.id=a.batch_id LEFT JOIN wo_bins b ON b.id=a.bin_id WHERE t.org_id=? AND
                t.wave_id=? ORDER BY t.route_sequence, t.id""",
            (ctx["org_id"], wave_id)).fetchall()]
        wave["qty_allocated"] = sum(item["qty_allocated"] for item in wave["allocations"])
        wave["qty_picked"] = sum(item["qty_picked"] for item in wave["allocations"])
        wave["short_lines"] = sum(1 for item in wave["allocations"] if item["status"] == "short")
        return wave

    def list_waves(self, ctx, query):
        where = ["w.org_id=?"]
        params = [ctx["org_id"]]
        warehouse_id = self._query_int(query, "warehouse_id")
        if warehouse_id:
            where.append("w.warehouse_id=?")
            params.append(warehouse_id)
        status = self._query_value(query, "status")
        if status:
            where.append("w.status=?")
            params.append(status)
        sql = """SELECT w.*, wh.name AS warehouse_name, COUNT(DISTINCT wo.sales_order_id) AS order_count, COALESCE((SELECT SUM(qty_allocated) FROM wo_pick_allocations a
                  WHERE a.wave_id=w.id),0) AS qty_allocated, COALESCE((SELECT SUM(qty_picked) FROM wo_pick_allocations a WHERE a.wave_id=w.id),0) AS qty_picked FROM
                  wo_waves w JOIN warehouses wh ON wh.id=w.warehouse_id LEFT JOIN wo_wave_orders wo ON wo.wave_id=w.id WHERE %s GROUP BY w.id ORDER BY w.priority, w.id
                  DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_waves w WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def wave_detail(self, ctx, wave_id):
        self._read(ctx)
        return self._wave_view(self.db.connect(), ctx, wave_id)

    def _allocation_bins(self, conn, ctx, batch_id, qty):
        rows = conn.execute(
            """SELECT s.bin_id, s.qty, b.pick_sequence, b.code FROM wo_bin_stock s JOIN wo_bins b ON b.id=s.bin_id WHERE s.org_id=? AND s.batch_id=? AND s.qty>0 AND
                b.status='available' ORDER BY b.pick_sequence, b.code""",
            (ctx["org_id"], batch_id)).fetchall()
        result = []
        remaining = qty
        for row in rows:
            if remaining <= 0:
                break
            take = min(remaining, row["qty"])
            result.append((row["bin_id"], take, row["pick_sequence"]))
            remaining -= take
        if remaining:
            result.append((None, remaining, 1000000))
        return result

    def _create_allocation(self, conn, ctx, wave, order_id, line_id, product_id, batch, qty, reservation_id, reservation_created):
        allocation_ids = []
        for bin_id, part_qty, sequence in self._allocation_bins(conn, ctx, batch["id"], qty):
            allocation_id = self._insert(conn, "wo_pick_allocations", {"org_id": ctx["org_id"], "wave_id": wave["id"], "sales_order_id": order_id, "sales_line_id": line_id,
                "product_id": product_id, "batch_id": batch["id"], "bin_id": bin_id, "reservation_id": reservation_id, "reservation_created": 1 if reservation_created else 0,
                "qty_allocated": part_qty, "route_sequence": sequence})
            self._insert(conn, "wo_pick_tasks", {"org_id": ctx["org_id"], "wave_id": wave["id"], "allocation_id": allocation_id, "warehouse_id": wave["warehouse_id"],
                "assigned_to": wave["assigned_to"], "route_sequence": sequence, "qty_planned": part_qty})
            allocation_ids.append(allocation_id)
        return allocation_ids

    def release_wave(self, ctx, wave_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            wave = self._row(conn, ctx, "wo_waves", wave_id, "wave")
            if wave["status"] != "draft":
                _error(409, "only a draft wave can be released")
            if body.get("assigned_to") is not None:
                wave["assigned_to"] = self._member(conn, ctx, body["assigned_to"])
                conn.execute("UPDATE wo_waves SET assigned_to=? WHERE id=?", (wave["assigned_to"], wave_id))
            wave_orders = [dict(row) for row in conn.execute("""SELECT * FROM wo_wave_orders WHERE org_id=? AND wave_id=? ORDER BY sequence""", (ctx["org_id"], wave_id)).fetchall()]
            balances = self._balances(conn, ctx, warehouse_id=wave["warehouse_id"])
            by_product = {}
            for batch in balances:
                by_product.setdefault(batch["product_id"], []).append(batch)
            held = self._held_map(conn, ctx)
            total_units = 0
            for wave_order in wave_orders:
                order = self._core_row(ctx, "sales_orders", wave_order["sales_order_id"])
                if order["status"] not in ("draft", "reserved"):
                    _error(409, "sales order cannot be allocated now")
                lines = [dict(row) for row in conn.execute("SELECT * FROM sales_lines WHERE org_id=? AND sales_order_id=? ORDER BY id", (ctx["org_id"], order["id"])).fetchall()]
                if order["status"] == "reserved":
                    reservations = [dict(row) for row in conn.execute(
                        """SELECT r.*, b.product_id, b.expiry_date FROM reservations r JOIN batches b ON b.id=r.batch_id WHERE r.org_id=? AND r.sales_order_id=? AND
                            r.status='active' ORDER BY b.expiry_date IS NULL, b.expiry_date, r.id""",
                        (ctx["org_id"], order["id"])).fetchall()]
                    if not reservations:
                        _error(409, "reserved order has no active reservations")
                    reserved_by_line = {}
                    for reservation in reservations:
                        if reservation["expiry_date"] and reservation["expiry_date"] < _today():
                            _error(409, "reserved batch has expired")
                        if held.get(reservation["batch_id"], 0):
                            _error(409, "quality hold blocks a reserved batch")
                        reserved_by_line[reservation["sales_line_id"]] = (reserved_by_line.get(reservation["sales_line_id"], 0) + reservation["qty"])
                        batch = next(item for item in balances if item["id"] == reservation["batch_id"])
                        self._create_allocation(conn, ctx, wave, order["id"], reservation["sales_line_id"], reservation["product_id"], batch, reservation["qty"], reservation["id"], False)
                        total_units += reservation["qty"]
                    for line in lines:
                        if reserved_by_line.get(line["id"], 0) != line["qty"]:
                            _error(409, "reservations do not cover the sales order")
                else:
                    for line in lines:
                        remaining = line["qty"]
                        for batch in by_product.get(line["product_id"], []):
                            if remaining <= 0:
                                break
                            if batch["expiry_date"] and batch["expiry_date"] < _today():
                                continue
                            available = max(0, batch["available"] - held.get(batch["id"], 0))
                            take = min(remaining, available)
                            if take:
                                reservation_id = self._insert(conn, "reservations", {"org_id": ctx["org_id"], "sales_order_id": order["id"],
                                    "sales_line_id": line["id"], "batch_id": batch["id"], "qty": take, "status": "active"})
                                self._create_allocation(conn, ctx, wave, order["id"], line["id"], line["product_id"], batch, take, reservation_id, True)
                                batch["available"] -= take
                                batch["reserved"] += take
                                remaining -= take
                                total_units += take
                        if remaining:
                            _error(409, "not enough available stock for FEFO allocation")
                    conn.execute("UPDATE sales_orders SET status='reserved', version=version+1 WHERE id=?", (order["id"],))
                conn.execute("UPDATE wo_wave_orders SET status='allocated' WHERE id=?", (wave_order["id"],))
            self._update(conn, ctx, "wo_waves", wave_id, {"status": "released", "released_at": _now_text()}, "wave")
            self._create_labour(conn, ctx, "picking", "Pick wave " + wave["code"], wave["warehouse_id"], wave["assigned_to"], total_units, "wo_wave", wave_id, wave["priority"])
            self._audit(conn, ctx, "warehouseops.wave_released", "wo_wave", wave_id, {"units": total_units, "orders": len(wave_orders)})
            return self._wave_view(conn, ctx, wave_id)

    def cancel_wave(self, ctx, wave_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            wave = self._row(conn, ctx, "wo_waves", wave_id, "wave")
            if wave["status"] in ("shipped", "cancelled", "packed"):
                _error(409, "wave cannot be cancelled now")
            picked = conn.execute("SELECT COALESCE(SUM(qty_picked),0) AS qty FROM wo_pick_allocations WHERE wave_id=?", (wave_id,)).fetchone()["qty"]
            if picked:
                _error(409, "wave with picked stock cannot be cancelled")
            allocations = conn.execute("""SELECT reservation_id FROM wo_pick_allocations WHERE org_id=? AND wave_id=? AND reservation_created=1 AND reservation_id IS NOT NULL""",
                (ctx["org_id"], wave_id)).fetchall()
            for allocation in allocations:
                conn.execute("UPDATE reservations SET status='released' WHERE id=? AND status='active'", (allocation["reservation_id"],))
            order_ids = [row["sales_order_id"] for row in conn.execute("SELECT sales_order_id FROM wo_wave_orders WHERE wave_id=?", (wave_id,))]
            for order_id in order_ids:
                active = conn.execute("""SELECT COUNT(*) AS c FROM reservations WHERE sales_order_id=? AND status='active'""", (order_id,)).fetchone()["c"]
                order = self._core_row(ctx, "sales_orders", order_id)
                if not active and order["status"] == "reserved":
                    conn.execute("UPDATE sales_orders SET status='draft', version=version+1 WHERE id=?", (order_id,))
            conn.execute("UPDATE wo_pick_allocations SET status='cancelled' WHERE wave_id=?", (wave_id,))
            conn.execute("UPDATE wo_pick_tasks SET status='cancelled' WHERE wave_id=?", (wave_id,))
            conn.execute("UPDATE wo_wave_orders SET status='cancelled' WHERE wave_id=?", (wave_id,))
            conn.execute(
                """UPDATE wo_labour_tasks SET status='cancelled', version=version+1 WHERE org_id=? AND ref_type='wo_wave' AND ref_id=? AND status IN
                    ('open','in_progress')""", (ctx["org_id"], wave_id))
            self._update(conn, ctx, "wo_waves", wave_id, {"status": "cancelled"}, "wave")
            self._audit(conn, ctx, "warehouseops.wave_cancelled", "wo_wave", wave_id, {"reason": _text(body, "reason", required=False, max_len=300, default="")})
            return self._wave_view(conn, ctx, wave_id)

    def list_pick_tasks(self, ctx, query):
        where = ["t.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("wave_id", "warehouse_id", "assigned_to"):
            value = self._query_int(query, field)
            if value:
                where.append("t.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("t.status=?")
            params.append(status)
        sql = """SELECT t.*, a.sales_order_id, a.sales_line_id, a.product_id, a.batch_id, a.bin_id, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, b.code AS
                  bin_code, z.code AS zone_code, w.code AS wave_code FROM wo_pick_tasks t JOIN wo_pick_allocations a ON a.id=t.allocation_id JOIN wo_waves w ON
                  w.id=t.wave_id JOIN products p ON p.id=a.product_id JOIN batches bt ON bt.id=a.batch_id LEFT JOIN wo_bins b ON b.id=a.bin_id LEFT JOIN wo_zones z ON
                  z.id=b.zone_id WHERE %s ORDER BY t.route_sequence, t.id""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_pick_tasks t WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def confirm_pick(self, ctx, task_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_pick_tasks", task_id, "pick task")
            if task["status"] not in ("open", "in_progress"):
                _error(409, "pick task is closed")
            allocation = self._row(conn, ctx, "wo_pick_allocations", task["allocation_id"], "pick allocation")
            remaining = allocation["qty_allocated"] - allocation["qty_picked"]
            qty = _int(body, "qty_picked", 0, 1000000, remaining)
            if qty > remaining:
                _error(409, "picked quantity exceeds allocated quantity")
            short_reason = _text(body, "short_reason", required=False, max_len=300, default="")
            close = _bool(body, "close", qty == remaining)
            if qty < remaining and close and not short_reason:
                _error(422, "short_reason is required for a short pick")
            batch = self._balance_map(conn, ctx).get(allocation["batch_id"])
            if not batch:
                _error(404, "batch not found")
            if qty and self._held_qty(conn, ctx, batch["id"]):
                _error(409, "quality hold blocks this batch")
            if qty and allocation["bin_id"]:
                self._remove_bin_stock(conn, ctx, allocation["bin_id"], batch, qty, "picking", "wo_pick_task", task_id, strict=False)
            picked = allocation["qty_picked"] + qty
            allocation_status = "picked" if picked == allocation["qty_allocated"] else ("short" if close else "picking")
            task_status = "completed" if allocation_status == "picked" else ("short" if allocation_status == "short" else "in_progress")
            conn.execute("""UPDATE wo_pick_allocations SET qty_picked=?, status=?, short_reason=? WHERE id=?""", (picked, allocation_status, short_reason, allocation["id"]))
            updates = {"qty_picked": picked, "status": task_status, "started_at": task["started_at"] or _now_text()}
            if task_status in ("completed", "short"):
                updates["completed_at"] = _now_text()
                updates["completed_by"] = ctx["user_id"]
            self._update(conn, ctx, "wo_pick_tasks", task_id, updates, "pick task")
            wave = self._row(conn, ctx, "wo_waves", task["wave_id"], "wave")
            statuses = [row["status"] for row in conn.execute("SELECT status FROM wo_pick_allocations WHERE wave_id=?", (wave["id"],))]
            if all(status in ("picked", "short") for status in statuses):
                wave_status = "partly_picked" if "short" in statuses else "picked"
                self._update(conn, ctx, "wo_waves", wave["id"], {"status": wave_status, "completed_at": _now_text()}, "wave")
                total_picked = conn.execute("SELECT COALESCE(SUM(qty_picked),0) AS qty FROM wo_pick_allocations WHERE wave_id=?", (wave["id"],)).fetchone()["qty"]
                self._finish_linked_labour(conn, ctx, "wo_wave", wave["id"], total_picked)
            elif wave["status"] == "released":
                self._update(conn, ctx, "wo_waves", wave["id"], {"status": "picking"}, "wave")
            order_statuses = [row["status"] for row in conn.execute("""SELECT status FROM wo_pick_allocations WHERE wave_id=? AND sales_order_id=?""", (wave["id"], allocation["sales_order_id"]))]
            order_wave_status = "picked" if all(s == "picked" for s in order_statuses) else ("short" if any(s == "short" for s in order_statuses) and
                all(s in ("picked", "short") for s in order_statuses) else "picking")
            conn.execute("""UPDATE wo_wave_orders SET status=? WHERE wave_id=? AND sales_order_id=?""", (order_wave_status, wave["id"], allocation["sales_order_id"]))
            self._audit(conn, ctx, "warehouseops.pick_confirmed", "wo_pick_task", task_id, {"qty_picked": qty, "status": task_status, "short_reason": short_reason})
            return {"task_id": task_id, "allocation_id": allocation["id"], "qty_picked": picked, "qty_allocated": allocation["qty_allocated"], "status": task_status, "wave_id": wave["id"]}

    # ------------------------------------------------------------------
    # Packing cartons
    # ------------------------------------------------------------------
    def _carton_totals(self, conn, ctx, carton_id):
        row = conn.execute(
            """SELECT COALESCE(SUM(qty),0) AS units, COALESCE(SUM(qty * unit_weight_grams),0) AS item_weight_grams, COALESCE(SUM(qty * unit_volume_cm3),0) AS
                item_volume_cm3, COUNT(*) AS lines FROM wo_carton_items WHERE org_id=? AND carton_id=?""",
            (ctx["org_id"], carton_id)).fetchone()
        return dict(row)

    def _carton_view(self, conn, ctx, carton_id):
        carton = self._row(conn, ctx, "wo_cartons", carton_id, "carton")
        totals = self._carton_totals(conn, ctx, carton_id)
        carton.update(totals)
        carton["calculated_gross_weight_grams"] = (carton["tare_weight_grams"] + totals["item_weight_grams"])
        internal_volume = carton["max_volume_cm3"]
        if not internal_volume and carton["length_mm"] and carton["width_mm"] and carton["height_mm"]:
            internal_volume = _ceil_div(carton["length_mm"] * carton["width_mm"] * carton["height_mm"], 1000)
        carton["internal_volume_cm3"] = internal_volume
        carton["volume_utilisation_bps"] = (totals["item_volume_cm3"] * 10000 // internal_volume if internal_volume else 0)
        carton["items"] = [dict(row) for row in conn.execute(
            """SELECT i.*, p.sku, p.name AS product_name, bt.lot FROM wo_carton_items i JOIN products p ON p.id=i.product_id LEFT JOIN batches bt ON bt.id=i.batch_id
                WHERE i.org_id=? AND i.carton_id=? ORDER BY i.id""",
            (ctx["org_id"], carton_id)).fetchall()]
        return carton

    def create_carton(self, ctx, body):
        self._write(ctx)
        warehouse_id = _int(body, "warehouse_id", 1)
        self._core_row(ctx, "warehouses", warehouse_id)
        sales_order_id = body.get("sales_order_id")
        wave_id = body.get("wave_id")
        length = _int(body, "length_mm", 0, 100000, 0)
        width = _int(body, "width_mm", 0, 100000, 0)
        height = _int(body, "height_mm", 0, 100000, 0)
        volume = _int(body, "max_volume_cm3", 0, 10000000000, 0)
        if not volume and length and width and height:
            volume = _ceil_div(length * width * height, 1000)
        with self.db.tx() as conn:
            if sales_order_id is not None:
                sales_order_id = _core().clean_int(sales_order_id, "sales_order_id", 1)
                order = self._core_row(ctx, "sales_orders", sales_order_id)
                if order["warehouse_id"] != warehouse_id:
                    _error(422, "sales order belongs to another warehouse")
                if order["status"] in ("shipped", "cancelled"):
                    _error(409, "sales order cannot be packed now")
            if wave_id is not None:
                wave_id = _core().clean_int(wave_id, "wave_id", 1)
                wave = self._row(conn, ctx, "wo_waves", wave_id, "wave")
                if wave["warehouse_id"] != warehouse_id:
                    _error(422, "wave belongs to another warehouse")
                if sales_order_id:
                    member = conn.execute("""SELECT 1 FROM wo_wave_orders WHERE org_id=? AND wave_id=? AND sales_order_id=?""", (ctx["org_id"], wave_id, sales_order_id)).fetchone()
                    if not member:
                        _error(422, "sales order is not in this wave")
            values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "sales_order_id": sales_order_id, "wave_id": wave_id,
                "code": _text(body, "code", required=False, max_len=60, default="") or _code("CTN"),
                "carton_type": _text(body, "carton_type", required=False, max_len=60, default="box"), "tare_weight_grams": _int(body, "tare_weight_grams", 0, 100000000, 0),
                "max_weight_grams": _int(body, "max_weight_grams", 0, 100000000, 0), "max_volume_cm3": volume, "length_mm": length, "width_mm": width, "height_mm": height,
                "created_by": ctx["user_id"]}
            carton_id = self._insert(conn, "wo_cartons", values)
            self._audit(conn, ctx, "warehouseops.carton_created", "wo_carton", carton_id, values)
            return self._carton_view(conn, ctx, carton_id)

    def list_cartons(self, ctx, query):
        where = ["c.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "sales_order_id", "wave_id"):
            value = self._query_int(query, field)
            if value:
                where.append("c.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("c.status=?")
            params.append(status)
        sql = """SELECT c.* FROM wo_cartons c WHERE %s ORDER BY c.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_cartons c WHERE " + " AND ".join(where)
        result = self._list(ctx, query, sql, params, count)
        conn = self.db.connect()
        result["items"] = [self._carton_view(conn, ctx, item["id"]) for item in result["items"]]
        return result

    def carton_detail(self, ctx, carton_id):
        self._read(ctx)
        return self._carton_view(self.db.connect(), ctx, carton_id)

    def _packed_qty_for_order(self, conn, ctx, sales_order_id, product_id, batch_id=None):
        sql = """SELECT COALESCE(SUM(i.qty),0) AS qty FROM wo_carton_items i JOIN wo_cartons c ON c.id=i.carton_id WHERE i.org_id=? AND c.sales_order_id=? AND
                  i.product_id=? AND c.status<>'void'"""
        params = [ctx["org_id"], sales_order_id, product_id]
        if batch_id:
            sql += " AND i.batch_id=?"
            params.append(batch_id)
        return conn.execute(sql, params).fetchone()["qty"]

    def add_carton_item(self, ctx, carton_id, body):
        self._write(ctx)
        product_id = _int(body, "product_id", 1)
        qty = _int(body, "qty", 1, 1000000)
        unit_weight = _int(body, "unit_weight_grams", 0, 100000000, 0)
        unit_volume = _int(body, "unit_volume_cm3", 0, 100000000, 0)
        batch_id = body.get("batch_id")
        sales_line_id = body.get("sales_line_id")
        with self.db.tx() as conn:
            carton = self._row(conn, ctx, "wo_cartons", carton_id, "carton")
            if carton["status"] != "open":
                _error(409, "carton is not open")
            self._core_row(ctx, "products", product_id)
            if batch_id is not None:
                batch_id = _core().clean_int(batch_id, "batch_id", 1)
                batch = self._core_row(ctx, "batches", batch_id)
                if batch["product_id"] != product_id:
                    _error(422, "batch belongs to another product")
                if batch["warehouse_id"] != carton["warehouse_id"]:
                    _error(422, "batch belongs to another warehouse")
            if sales_line_id is not None:
                sales_line_id = _core().clean_int(sales_line_id, "sales_line_id", 1)
                line = self._core_row(ctx, "sales_lines", sales_line_id)
                if line["product_id"] != product_id:
                    _error(422, "sales line belongs to another product")
                if carton["sales_order_id"] and line["sales_order_id"] != carton["sales_order_id"]:
                    _error(422, "sales line belongs to another order")
            if carton["sales_order_id"]:
                picked = conn.execute(
                    """SELECT COALESCE(SUM(qty_picked),0) AS qty, COUNT(*) AS lines FROM wo_pick_allocations WHERE org_id=? AND sales_order_id=? AND product_id=? AND
                        status<>'cancelled'""",
                    (ctx["org_id"], carton["sales_order_id"], product_id)).fetchone()
                ordered = conn.execute("""SELECT COALESCE(SUM(qty),0) AS qty FROM sales_lines WHERE org_id=? AND sales_order_id=? AND product_id=?""",
                    (ctx["org_id"], carton["sales_order_id"], product_id)).fetchone()["qty"]
                if not ordered:
                    _error(422, "product is not on this sales order")
                limit = picked["qty"] if picked["lines"] else ordered
                already = self._packed_qty_for_order(conn, ctx, carton["sales_order_id"], product_id)
                if already + qty > limit:
                    _error(409, "packed quantity exceeds picked or ordered quantity")
            totals = self._carton_totals(conn, ctx, carton_id)
            gross = carton["tare_weight_grams"] + totals["item_weight_grams"] + qty * unit_weight
            if carton["max_weight_grams"] and gross > carton["max_weight_grams"]:
                _error(409, "carton weight capacity would be exceeded")
            internal_volume = carton["max_volume_cm3"]
            if internal_volume and totals["item_volume_cm3"] + qty * unit_volume > internal_volume:
                _error(409, "carton volume capacity would be exceeded")
            item_id = self._insert(conn, "wo_carton_items", {"org_id": ctx["org_id"], "carton_id": carton_id,
                "product_id": product_id, "batch_id": batch_id, "sales_line_id": sales_line_id, "qty": qty,
                "unit_weight_grams": unit_weight, "unit_volume_cm3": unit_volume, "created_by": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.carton_item_added", "wo_carton", carton_id, {"item_id": item_id, "product_id": product_id, "qty": qty})
            return self._carton_view(conn, ctx, carton_id)

    def close_carton(self, ctx, carton_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            carton = self._row(conn, ctx, "wo_cartons", carton_id, "carton")
            if carton["status"] != "open":
                _error(409, "carton is not open")
            totals = self._carton_totals(conn, ctx, carton_id)
            if not totals["units"]:
                _error(409, "empty carton cannot be closed")
            measured_weight = body.get("gross_weight_grams")
            calculated = carton["tare_weight_grams"] + totals["item_weight_grams"]
            gross = (_core().clean_int(measured_weight, "gross_weight_grams", 1, 100000000) if measured_weight is not None else calculated)
            if carton["max_weight_grams"] and gross > carton["max_weight_grams"]:
                _error(409, "carton exceeds its maximum weight")
            volume = carton["max_volume_cm3"]
            if not volume and carton["length_mm"] and carton["width_mm"] and carton["height_mm"]:
                volume = _ceil_div(carton["length_mm"] * carton["width_mm"] * carton["height_mm"], 1000)
            dimensional = _ceil_div(volume, 5) if volume else 0
            updates = {"status": "closed", "gross_weight_grams": gross, "dimensional_weight_grams": dimensional, "billable_weight_grams": max(gross, dimensional),
                "packed_by": ctx["user_id"], "packed_at": _now_text()}
            self._update(conn, ctx, "wo_cartons", carton_id, updates, "carton")
            if carton["wave_id"]:
                open_cartons = conn.execute("""SELECT COUNT(*) AS c FROM wo_cartons WHERE org_id=? AND wave_id=? AND status='open'""", (ctx["org_id"], carton["wave_id"])).fetchone()["c"]
                wave = self._row(conn, ctx, "wo_waves", carton["wave_id"], "wave")
                if not open_cartons and wave["status"] in ("picked", "partly_picked", "packing"):
                    self._update(conn, ctx, "wo_waves", wave["id"], {"status": "packed"}, "wave")
                elif wave["status"] in ("picked", "partly_picked"):
                    self._update(conn, ctx, "wo_waves", wave["id"], {"status": "packing"}, "wave")
            self._create_labour(conn, ctx, "packing", "Packed carton " + carton["code"], carton["warehouse_id"], ctx["user_id"], totals["units"], "wo_carton", carton_id)
            self._finish_linked_labour(conn, ctx, "wo_carton", carton_id, totals["units"])
            self._audit(conn, ctx, "warehouseops.carton_closed", "wo_carton", carton_id, updates)
            return self._carton_view(conn, ctx, carton_id)

    def reopen_carton(self, ctx, carton_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            carton = self._row(conn, ctx, "wo_cartons", carton_id, "carton")
            if carton["status"] != "closed":
                _error(409, "only a closed carton can be reopened")
            shipped = conn.execute("SELECT 1 FROM wo_shipment_cartons WHERE org_id=? AND carton_id=?", (ctx["org_id"], carton_id)).fetchone()
            if shipped:
                _error(409, "carton is already on a shipment")
            self._update(conn, ctx, "wo_cartons", carton_id, {"status": "open", "packed_at": None}, "carton")
            self._audit(conn, ctx, "warehouseops.carton_reopened", "wo_carton", carton_id, {"reason": _text(body, "reason", required=False, max_len=300, default="")})
            return self._carton_view(conn, ctx, carton_id)

    # ------------------------------------------------------------------
    # Carriers, shipments, tracking and delivery exceptions
    # ------------------------------------------------------------------
    def create_carrier(self, ctx, body):
        self._write(ctx, "manager")
        values = {"org_id": ctx["org_id"], "code": _text(body, "code", max_len=40).upper(), "name": _text(body, "name", max_len=160),
            "service_levels": _text(body, "service_levels", required=False, max_len=500, default=""),
            "tracking_url_template": _text(body, "tracking_url_template", required=False, max_len=500, default=""),
            "contact_email": _text(body, "contact_email", required=False, max_len=254, default=""),
            "contact_phone": _text(body, "contact_phone", required=False, max_len=60, default=""), "created_by": ctx["user_id"]}
        if values["tracking_url_template"] and "{tracking}" not in values["tracking_url_template"]:
            _error(422, "tracking_url_template must contain the tracking placeholder")
        with self.db.tx() as conn:
            carrier_id = self._insert(conn, "wo_carriers", values)
            self._audit(conn, ctx, "warehouseops.carrier_created", "wo_carrier", carrier_id, values)
            return self._row(conn, ctx, "wo_carriers", carrier_id, "carrier")

    def list_carriers(self, ctx, query):
        sql = """SELECT c.*, COUNT(DISTINCT s.id) AS shipment_count FROM wo_carriers c LEFT JOIN wo_shipments s ON s.carrier_id=c.id WHERE c.org_id=? GROUP BY c.id
                  ORDER BY c.name"""
        return self._list(ctx, query, sql, [ctx["org_id"]], "SELECT COUNT(*) AS c FROM wo_carriers WHERE org_id=?")

    def update_carrier(self, ctx, carrier_id, body):
        self._write(ctx, "manager")
        updates = {}
        for field, max_len in (("name", 160), ("service_levels", 500), ("tracking_url_template", 500), ("contact_email", 254), ("contact_phone", 60)):
            if field in body:
                updates[field] = _text(body, field, required=field == "name", max_len=max_len)
        if "active" in body:
            updates["active"] = _bool(body, "active")
        updates["updated_at"] = _now_text()
        with self.db.tx() as conn:
            carrier = self._update(conn, ctx, "wo_carriers", carrier_id, updates, "carrier")
            self._audit(conn, ctx, "warehouseops.carrier_updated", "wo_carrier", carrier_id, updates)
            return carrier

    def _shipment_view(self, conn, ctx, shipment_id):
        shipment = self._row(conn, ctx, "wo_shipments", shipment_id, "shipment")
        shipment["cartons"] = [dict(row) for row in conn.execute(
            """SELECT c.* FROM wo_shipment_cartons sc JOIN wo_cartons c ON c.id=sc.carton_id WHERE sc.org_id=? AND sc.shipment_id=? ORDER BY c.code""", (ctx["org_id"], shipment_id)).fetchall()]
        shipment["events"] = [dict(row) for row in conn.execute(
            """SELECT * FROM wo_tracking_events WHERE org_id=? AND shipment_id=? ORDER BY occurred_at, id""", (ctx["org_id"], shipment_id)).fetchall()]
        shipment["exceptions"] = [dict(row) for row in conn.execute(
            """SELECT * FROM wo_delivery_exceptions WHERE org_id=? AND shipment_id=? ORDER BY id DESC""", (ctx["org_id"], shipment_id)).fetchall()]
        shipment["total_units"] = sum(self._carton_totals(conn, ctx, carton["id"])["units"] for carton in shipment["cartons"])
        shipment["billable_weight_grams"] = sum(carton["billable_weight_grams"] for carton in shipment["cartons"])
        if shipment["carrier_id"]:
            carrier = self._row(conn, ctx, "wo_carriers", shipment["carrier_id"], "carrier")
            shipment["carrier"] = carrier
            template = carrier["tracking_url_template"]
            shipment["tracking_url"] = (template.replace("{tracking}", shipment["tracking_number"]) if template else "")
        else:
            shipment["carrier"] = None
            shipment["tracking_url"] = ""
        return shipment

    def create_shipment(self, ctx, body):
        self._write(ctx)
        sales_order_id = _int(body, "sales_order_id", 1)
        carton_ids = _id_list(body, "carton_ids") if body.get("carton_ids") else []
        carrier_id = body.get("carrier_id")
        with self.db.tx() as conn:
            order = self._core_row(ctx, "sales_orders", sales_order_id)
            if order["status"] in ("shipped", "cancelled"):
                _error(409, "sales order cannot be shipped now")
            customer = None
            if order["customer_id"]:
                customer = self._core_row(ctx, "customers", order["customer_id"])
            if carrier_id is not None:
                carrier_id = _core().clean_int(carrier_id, "carrier_id", 1)
                carrier = self._row(conn, ctx, "wo_carriers", carrier_id, "carrier")
                if not carrier["active"]:
                    _error(409, "carrier is inactive")
            for carton_id in carton_ids:
                carton = self._row(conn, ctx, "wo_cartons", carton_id, "carton")
                if carton["status"] != "closed":
                    _error(409, "only closed cartons can join a shipment")
                if carton["sales_order_id"] and carton["sales_order_id"] != sales_order_id:
                    _error(422, "carton belongs to another sales order")
                if carton["warehouse_id"] != order["warehouse_id"]:
                    _error(422, "carton belongs to another warehouse")
                existing = conn.execute("SELECT 1 FROM wo_shipment_cartons WHERE org_id=? AND carton_id=?", (ctx["org_id"], carton_id)).fetchone()
                if existing:
                    _error(409, "carton is already on a shipment")
            values = {"org_id": ctx["org_id"], "warehouse_id": order["warehouse_id"], "sales_order_id": sales_order_id, "carrier_id": carrier_id,
                "service_level": _text(body, "service_level", required=False, max_len=80, default=""),
                "tracking_number": _text(body, "tracking_number", required=False, max_len=100, default="") or _code("TRK"),
                "recipient_name": _text(body, "recipient_name", required=False, max_len=160, default=(customer or {}).get("name", "")),
                "recipient_phone": _text(body, "recipient_phone", required=False, max_len=60, default=(customer or {}).get("phone", "")),
                "address": _text(body, "address", required=False, max_len=500, default=(customer or {}).get("address", "")),
                "city": _text(body, "city", required=False, max_len=120, default=""), "region": _text(body, "region", required=False, max_len=120, default=""),
                "postal_code": _text(body, "postal_code", required=False, max_len=40, default=""), "country": _text(body, "country", required=False, max_len=80, default=""),
                "freight_cents": _int(body, "freight_cents", 0, 10000000000, 0), "declared_value_cents": _int(body, "declared_value_cents", 0, 10000000000, order["total_cents"]),
                "promised_date": _date(body, "promised_date"), "created_by": ctx["user_id"]}
            shipment_id = self._insert(conn, "wo_shipments", values)
            for carton_id in carton_ids:
                self._insert(conn, "wo_shipment_cartons", {"org_id": ctx["org_id"], "shipment_id": shipment_id, "carton_id": carton_id})
            self._insert(conn, "wo_tracking_events", {"org_id": ctx["org_id"], "shipment_id": shipment_id, "status": "created", "location": "warehouse",
                "description": "Shipment created", "created_by": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.shipment_created", "wo_shipment", shipment_id, {"sales_order_id": sales_order_id, "tracking_number": values["tracking_number"], "cartons": carton_ids})
            return self._shipment_view(conn, ctx, shipment_id)

    def list_shipments(self, ctx, query):
        where = ["s.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "sales_order_id", "carrier_id"):
            value = self._query_int(query, field)
            if value:
                where.append("s.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("s.status=?")
            params.append(status)
        search = self._query_value(query, "q")
        if search:
            where.append("(s.tracking_number LIKE ? OR s.recipient_name LIKE ?)")
            params.extend(["%" + search + "%"] * 2)
        sql = """SELECT s.*, c.name AS carrier_name, c.code AS carrier_code FROM wo_shipments s LEFT JOIN wo_carriers c ON c.id=s.carrier_id WHERE %s ORDER BY s.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_shipments s WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def shipment_detail(self, ctx, shipment_id):
        self._read(ctx)
        return self._shipment_view(self.db.connect(), ctx, shipment_id)

    def dispatch_shipment(self, ctx, shipment_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            shipment = self._row(conn, ctx, "wo_shipments", shipment_id, "shipment")
            if shipment["status"] != "created":
                _error(409, "only a created shipment can be dispatched")
            order = self._core_row(ctx, "sales_orders", shipment["sales_order_id"])
            if order["status"] not in ("reserved", "picking", "packed"):
                _error(409, "sales order is not ready to dispatch")
            reservations = [dict(row) for row in conn.execute(
                """SELECT r.*, b.product_id, b.warehouse_id, b.cost_cents FROM reservations r JOIN batches b ON b.id=r.batch_id WHERE r.org_id=? AND r.sales_order_id=?
                    AND r.status='active' ORDER BY r.id""", (ctx["org_id"], order["id"])).fetchall()]
            if not reservations:
                _error(409, "sales order has no active reservations")
            allocations = conn.execute(
                """SELECT sales_line_id, SUM(qty_allocated) AS allocated, SUM(qty_picked) AS picked, SUM(status='short') AS shorts FROM wo_pick_allocations WHERE
                    org_id=? AND sales_order_id=? AND status<>'cancelled' GROUP BY sales_line_id""",
                (ctx["org_id"], order["id"])).fetchall()
            if allocations and any(row["picked"] < row["allocated"] for row in allocations):
                _error(409, "short or incomplete picking blocks dispatch")
            cartons = [dict(row) for row in conn.execute("""SELECT c.* FROM wo_shipment_cartons sc JOIN wo_cartons c ON c.id=sc.carton_id WHERE sc.org_id=? AND sc.shipment_id=?""",
                (ctx["org_id"], shipment_id)).fetchall()]
            if _bool(body, "require_cartons", False) and not cartons:
                _error(409, "shipment needs at least one carton")
            cogs = 0
            units = 0
            for reservation in reservations:
                if self._held_qty(conn, ctx, reservation["batch_id"]):
                    _error(409, "quality hold blocks dispatch")
                batch = {"id": reservation["batch_id"], "product_id": reservation["product_id"], "warehouse_id": reservation["warehouse_id"]}
                self._drain_bin_stock(conn, ctx, batch, reservation["qty"], "dispatch", "wo_shipment", shipment_id)
                self.app.move_stock(conn, ctx, reservation["product_id"], reservation["warehouse_id"], reservation["batch_id"], -reservation["qty"], "sale_shipment",
                    "sales_order", order["id"], "Shipment " + shipment["tracking_number"])
                cogs += reservation["qty"] * reservation["cost_cents"]
                units += reservation["qty"]
                conn.execute("UPDATE reservations SET status='consumed' WHERE id=?", (reservation["id"],))
            conn.execute("""UPDATE sales_orders SET status='shipped', cogs_cents=?, shipped_at=?, version=version+1 WHERE id=?""", (cogs, _now_text(), order["id"]))
            for carton in cartons:
                self._update(conn, ctx, "wo_cartons", carton["id"], {"status": "shipped"}, "carton")
            serials = conn.execute("""SELECT id, status FROM wo_serials WHERE org_id=? AND sales_order_id=? AND status IN ('reserved','picked','packed')""", (ctx["org_id"], order["id"])).fetchall()
            for serial in serials:
                conn.execute("""UPDATE wo_serials SET status='shipped', shipment_id=?, customer_id=?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (shipment_id, order["customer_id"], serial["id"]))
                self._insert(conn, "wo_serial_events", {"org_id": ctx["org_id"], "serial_id": serial["id"], "from_status": serial["status"], "to_status": "shipped",
                    "sales_order_id": order["id"], "customer_id": order["customer_id"], "shipment_id": shipment_id, "user_id": ctx["user_id"], "note": "Dispatched with shipment"})
            wave_ids = [row["wave_id"] for row in conn.execute("""SELECT DISTINCT wave_id FROM wo_wave_orders WHERE org_id=? AND sales_order_id=?""", (ctx["org_id"], order["id"]))]
            for wave_id in wave_ids:
                remaining = conn.execute("""SELECT COUNT(*) AS c FROM wo_wave_orders wo JOIN sales_orders s ON s.id=wo.sales_order_id WHERE wo.wave_id=? AND s.status<>'shipped'""",
                    (wave_id,)).fetchone()["c"]
                conn.execute("UPDATE wo_wave_orders SET status='shipped' WHERE wave_id=? AND sales_order_id=?", (wave_id, order["id"]))
                if not remaining:
                    self._update(conn, ctx, "wo_waves", wave_id, {"status": "shipped"}, "wave")
            updates = {"status": "dispatched", "dispatched_at": _now_text(), "updated_at": _now_text()}
            self._update(conn, ctx, "wo_shipments", shipment_id, updates, "shipment")
            self._insert(conn, "wo_tracking_events", {"org_id": ctx["org_id"], "shipment_id": shipment_id, "status": "dispatched",
                "location": _text(body, "location", required=False, max_len=160, default="warehouse"),
                "description": _text(body, "description", required=False, max_len=500, default="Handed to carrier"), "created_by": ctx["user_id"]})
            self._create_labour(conn, ctx, "shipping", "Dispatched " + shipment["tracking_number"], shipment["warehouse_id"], ctx["user_id"], units, "wo_shipment", shipment_id)
            self._finish_linked_labour(conn, ctx, "wo_shipment", shipment_id, units)
            self._audit(conn, ctx, "warehouseops.shipment_dispatched", "wo_shipment", shipment_id, {"sales_order_id": order["id"], "units": units, "cogs_cents": cogs})
            return self._shipment_view(conn, ctx, shipment_id)

    def add_tracking_event(self, ctx, shipment_id, body):
        self._write(ctx)
        status = _choice(body, "status", tuple(SHIPMENT_TRANSITIONS.keys()))
        with self.db.tx() as conn:
            shipment = self._row(conn, ctx, "wo_shipments", shipment_id, "shipment")
            if status == "dispatched":
                _error(409, "use dispatch so stock and reservations move together")
            if status not in SHIPMENT_TRANSITIONS[shipment["status"]]:
                _error(409, "tracking status cannot move from " + shipment["status"] + " to " + status)
            updates = {"status": status, "updated_at": _now_text()}
            if status == "delivered":
                updates["delivered_at"] = _now_text()
                conn.execute("""UPDATE wo_cartons SET status='delivered', version=version+1 WHERE id IN (SELECT carton_id FROM wo_shipment_cartons WHERE shipment_id=?)""", (shipment_id,))
                serials = conn.execute("""SELECT id FROM wo_serials WHERE org_id=? AND shipment_id=? AND status='shipped'""", (ctx["org_id"], shipment_id)).fetchall()
                for serial in serials:
                    conn.execute("""UPDATE wo_serials SET status='delivered', version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?""", (serial["id"],))
                    self._insert(conn, "wo_serial_events", {"org_id": ctx["org_id"], "serial_id": serial["id"], "from_status": "shipped", "to_status": "delivered",
                        "shipment_id": shipment_id, "user_id": ctx["user_id"]})
            if status == "returned":
                conn.execute("""UPDATE wo_cartons SET status='returned', version=version+1 WHERE id IN (SELECT carton_id FROM wo_shipment_cartons WHERE shipment_id=?)""", (shipment_id,))
            self._update(conn, ctx, "wo_shipments", shipment_id, updates, "shipment")
            event_id = self._insert(conn, "wo_tracking_events", {"org_id": ctx["org_id"], "shipment_id": shipment_id, "status": status,
                "location": _text(body, "location", required=False, max_len=160, default=""), "description": _text(body, "description", required=False, max_len=500, default=""),
                "occurred_at": _text(body, "occurred_at", required=False, max_len=40, default="") or _now_text(),
                "source": _text(body, "source", required=False, max_len=60, default="manual"), "created_by": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.tracking_event", "wo_shipment", shipment_id, {"event_id": event_id, "status": status})
            return self._shipment_view(conn, ctx, shipment_id)

    def create_delivery_exception(self, ctx, shipment_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            shipment = self._row(conn, ctx, "wo_shipments", shipment_id, "shipment")
            if shipment["status"] in ("created", "delivered", "cancelled"):
                _error(409, "delivery exception needs a dispatched shipment")
            values = {"org_id": ctx["org_id"], "shipment_id": shipment_id, "exception_type": _choice(body, "exception_type", ("address", "damaged", "lost", "refused",
                                           "delayed", "customs", "other")), "severity": _choice(body, "severity", ("low", "medium", "high", "critical"), "medium"),
                "description": _text(body, "description", max_len=1000), "opened_by": ctx["user_id"]}
            exception_id = self._insert(conn, "wo_delivery_exceptions", values)
            if shipment["status"] != "exception":
                self._update(conn, ctx, "wo_shipments", shipment_id, {"status": "exception", "updated_at": _now_text()}, "shipment")
            self._insert(conn, "wo_tracking_events", {"org_id": ctx["org_id"], "shipment_id": shipment_id, "status": "exception",
                "location": _text(body, "location", required=False, max_len=160, default=""), "description": values["description"], "created_by": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.delivery_exception", "wo_shipment", shipment_id, {"exception_id": exception_id, **values})
            return self._shipment_view(conn, ctx, shipment_id)

    def resolve_delivery_exception(self, ctx, exception_id, body):
        self._write(ctx)
        resolution = _text(body, "resolution", max_len=1000)
        next_status = _choice(body, "next_status", ("in_transit", "out_for_delivery", "delivered", "returned"), "in_transit")
        with self.db.tx() as conn:
            exception = self._row(conn, ctx, "wo_delivery_exceptions", exception_id, "delivery exception")
            if exception["status"] in ("resolved", "closed"):
                _error(409, "delivery exception is already closed")
            self._update(conn, ctx, "wo_delivery_exceptions", exception_id, {"status": "resolved", "resolution": resolution,
                "resolved_by": ctx["user_id"], "resolved_at": _now_text()}, "delivery exception")
            open_count = conn.execute("""SELECT COUNT(*) AS c FROM wo_delivery_exceptions WHERE shipment_id=? AND status IN ('open','investigating')""", (exception["shipment_id"],)).fetchone()["c"]
            if not open_count:
                updates = {"status": next_status, "updated_at": _now_text()}
                if next_status == "delivered":
                    updates["delivered_at"] = _now_text()
                self._update(conn, ctx, "wo_shipments", exception["shipment_id"], updates, "shipment")
                self._insert(conn, "wo_tracking_events", {"org_id": ctx["org_id"], "shipment_id": exception["shipment_id"],
                    "status": next_status, "description": resolution, "created_by": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.delivery_exception_resolved", "wo_shipment", exception["shipment_id"], {"exception_id": exception_id, "next_status": next_status})
            return self._shipment_view(conn, ctx, exception["shipment_id"])

    # ------------------------------------------------------------------
    # Serial number registry and lifecycle
    # ------------------------------------------------------------------
    def _serial_view(self, conn, ctx, serial_id):
        serial = self._row(conn, ctx, "wo_serials", serial_id, "serial")
        serial["events"] = [dict(row) for row in conn.execute("""SELECT * FROM wo_serial_events WHERE org_id=? AND serial_id=? ORDER BY id""", (ctx["org_id"], serial_id)).fetchall()]
        product = self._core_row(ctx, "products", serial["product_id"])
        serial["sku"] = product["sku"]
        serial["product_name"] = product["name"]
        return serial

    def _validate_serial_refs(self, conn, ctx, body, product_id):
        refs = {}
        for field, table in (("batch_id", "batches"), ("warehouse_id", "warehouses"), ("sales_order_id", "sales_orders"), ("customer_id", "customers")):
            value = body.get(field)
            if value is not None:
                value = _core().clean_int(value, field, 1)
                row = self._core_row(ctx, table, value)
                if field == "batch_id" and row["product_id"] != product_id:
                    _error(422, "batch belongs to another product")
                refs[field] = value
            else:
                refs[field] = None
        bin_id = body.get("bin_id")
        if bin_id is not None:
            bin_id = _core().clean_int(bin_id, "bin_id", 1)
            bin_row = self._row(conn, ctx, "wo_bins", bin_id, "bin")
            if refs["warehouse_id"] and bin_row["warehouse_id"] != refs["warehouse_id"]:
                _error(422, "bin belongs to another warehouse")
            refs["warehouse_id"] = refs["warehouse_id"] or bin_row["warehouse_id"]
        refs["bin_id"] = bin_id
        return refs

    def create_serial(self, ctx, body):
        self._write(ctx)
        product_id = _int(body, "product_id", 1)
        self._core_row(ctx, "products", product_id)
        status = _choice(body, "status", tuple(SERIAL_TRANSITIONS.keys()), "in_stock")
        with self.db.tx() as conn:
            refs = self._validate_serial_refs(conn, ctx, body, product_id)
            values = {"org_id": ctx["org_id"], "product_id": product_id, "serial_number": _text(body, "serial_number", max_len=160),
                "status": status, "warranty_until": _date(body, "warranty_until"), "note": _text(body, "note", required=False, max_len=500, default=""), "created_by": ctx["user_id"], **refs}
            serial_id = self._insert(conn, "wo_serials", values)
            self._insert(conn, "wo_serial_events", {"org_id": ctx["org_id"], "serial_id": serial_id, "from_status": "", "to_status": status,
                "warehouse_id": refs["warehouse_id"], "bin_id": refs["bin_id"], "sales_order_id": refs["sales_order_id"],
                "customer_id": refs["customer_id"], "user_id": ctx["user_id"], "note": "Serial registered"})
            self._audit(conn, ctx, "warehouseops.serial_created", "wo_serial", serial_id, values)
            return self._serial_view(conn, ctx, serial_id)

    def create_serials_bulk(self, ctx, body):
        self._write(ctx)
        product_id = _int(body, "product_id", 1)
        self._core_row(ctx, "products", product_id)
        serial_numbers = body.get("serial_numbers")
        if serial_numbers is None:
            prefix = _text(body, "prefix", required=False, max_len=80, default="")
            start = _int(body, "start", 0, 100000000, 1)
            count = _int(body, "count", 1, 1000)
            width = _int(body, "width", 0, 20, 0)
            serial_numbers = [prefix + str(start + offset).zfill(width) for offset in range(count)]
        if (not isinstance(serial_numbers, list) or not serial_numbers or len(serial_numbers) > 1000):
            _error(422, "serial_numbers must contain between 1 and 1000 values")
        cleaned = [_core().clean_text(value, "serial_number", max_len=160) for value in serial_numbers]
        if len(set(cleaned)) != len(cleaned):
            _error(422, "serial_numbers must not contain duplicates")
        status = _choice(body, "status", tuple(SERIAL_TRANSITIONS.keys()), "in_stock")
        created = []
        with self.db.tx() as conn:
            refs = self._validate_serial_refs(conn, ctx, body, product_id)
            for serial_number in cleaned:
                serial_id = self._insert(conn, "wo_serials", {"org_id": ctx["org_id"], "product_id": product_id,
                    "serial_number": serial_number, "status": status, "warranty_until": _date(body, "warranty_until"), "created_by": ctx["user_id"], **refs})
                self._insert(conn, "wo_serial_events", {"org_id": ctx["org_id"], "serial_id": serial_id, "to_status": status, "warehouse_id": refs["warehouse_id"],
                    "bin_id": refs["bin_id"], "user_id": ctx["user_id"], "note": "Serial registered in bulk"})
                created.append(serial_id)
            self._audit(conn, ctx, "warehouseops.serials_created", "wo_serial", None, {"product_id": product_id, "count": len(created)})
        return {"created": len(created), "serial_ids": created, "serial_numbers": cleaned, "status": status}

    def list_serials(self, ctx, query):
        where = ["s.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("product_id", "batch_id", "warehouse_id", "bin_id", "sales_order_id", "customer_id", "shipment_id"):
            value = self._query_int(query, field)
            if value:
                where.append("s.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("s.status=?")
            params.append(status)
        search = self._query_value(query, "q")
        if search:
            where.append("s.serial_number LIKE ?")
            params.append("%" + search + "%")
        sql = """SELECT s.*, p.sku, p.name AS product_name, bt.lot, b.code AS bin_code FROM wo_serials s JOIN products p ON p.id=s.product_id LEFT JOIN batches bt ON
                  bt.id=s.batch_id LEFT JOIN wo_bins b ON b.id=s.bin_id WHERE %s ORDER BY s.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_serials s WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def serial_detail(self, ctx, serial_id):
        self._read(ctx)
        return self._serial_view(self.db.connect(), ctx, serial_id)

    def transition_serial(self, ctx, serial_id, body):
        self._write(ctx)
        target = _choice(body, "status", tuple(SERIAL_TRANSITIONS.keys()))
        with self.db.tx() as conn:
            serial = self._row(conn, ctx, "wo_serials", serial_id, "serial")
            if target not in SERIAL_TRANSITIONS[serial["status"]]:
                _error(409, "serial cannot move from " + serial["status"] + " to " + target)
            refs = self._validate_serial_refs(conn, ctx, body, serial["product_id"])
            updates = {"status": target, "updated_at": _now_text()}
            for field, value in refs.items():
                if value is not None:
                    updates[field] = value
            if body.get("shipment_id") is not None:
                shipment_id = _core().clean_int(body["shipment_id"], "shipment_id", 1)
                self._row(conn, ctx, "wo_shipments", shipment_id, "shipment")
                updates["shipment_id"] = shipment_id
            if target == "in_stock" and serial["status"] in ("returned", "lost"):
                updates["sales_order_id"] = refs["sales_order_id"]
                updates["customer_id"] = refs["customer_id"]
                updates["shipment_id"] = None
            if "note" in body:
                updates["note"] = _text(body, "note", required=False, max_len=500)
            if "warranty_until" in body:
                updates["warranty_until"] = _date(body, "warranty_until")
            self._update(conn, ctx, "wo_serials", serial_id, updates, "serial")
            self._insert(conn, "wo_serial_events", {"org_id": ctx["org_id"], "serial_id": serial_id, "from_status": serial["status"], "to_status": target,
                "warehouse_id": updates.get("warehouse_id", serial["warehouse_id"]), "bin_id": updates.get("bin_id", serial["bin_id"]),
                "sales_order_id": updates.get("sales_order_id", serial["sales_order_id"]), "customer_id": updates.get("customer_id", serial["customer_id"]),
                "shipment_id": updates.get("shipment_id", serial["shipment_id"]), "note": _text(body, "note", required=False, max_len=500, default=""), "user_id": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.serial_transition", "wo_serial", serial_id, {"from": serial["status"], "to": target})
            return self._serial_view(conn, ctx, serial_id)

    # ------------------------------------------------------------------
    # Kits, bills of material, assembly and disassembly
    # ------------------------------------------------------------------
    def _kit_view(self, conn, ctx, kit_id):
        kit = self._row(conn, ctx, "wo_kits", kit_id, "kit")
        product = self._core_row(ctx, "products", kit["finished_product_id"])
        kit["finished_sku"] = product["sku"]
        kit["finished_name"] = product["name"]
        kit["components"] = [dict(row) for row in conn.execute(
            """SELECT c.*, p.sku, p.name AS product_name, p.cost_cents FROM wo_kit_components c JOIN products p ON p.id=c.product_id WHERE c.org_id=? AND c.kit_id=?
                ORDER BY c.sequence, c.id""",
            (ctx["org_id"], kit_id)).fetchall()]
        component_cost = 0
        for component in kit["components"]:
            required = _ceil_div(component["qty"] * (10000 + component["scrap_bps"]), 10000)
            component["qty_with_scrap_per_yield"] = required
            component_cost += required * component["cost_cents"]
        kit["standard_cost_per_yield_cents"] = component_cost
        kit["standard_unit_cost_cents"] = _ceil_div(component_cost, kit["yield_qty"])
        return kit

    def _add_kit_component(self, conn, ctx, kit, item):
        product_id = _core().clean_int(item.get("product_id"), "product_id", 1)
        if product_id == kit["finished_product_id"]:
            _error(422, "finished product cannot be its own component")
        self._core_row(ctx, "products", product_id)
        return self._insert(conn, "wo_kit_components", {"org_id": ctx["org_id"], "kit_id": kit["id"], "product_id": product_id,
            "qty": _core().clean_int(item.get("qty"), "qty", 1, 1000000), "scrap_bps": _core().clean_int(item.get("scrap_bps", 0), "scrap_bps", 0, 10000),
            "sequence": _core().clean_int(item.get("sequence", 1), "sequence", 1, 100000)})

    def create_kit(self, ctx, body):
        self._write(ctx, "manager")
        finished_product_id = _int(body, "finished_product_id", 1)
        product = self._core_row(ctx, "products", finished_product_id)
        components = _lines(body, "components")
        with self.db.tx() as conn:
            values = {"org_id": ctx["org_id"], "finished_product_id": finished_product_id, "code": _text(body, "code", required=False, max_len=60, default="KIT" + product["sku"]).upper(),
                "name": _text(body, "name", required=False, max_len=160, default=product["name"] + " kit"), "yield_qty": _int(body, "yield_qty", 1, 1000000, 1), "created_by": ctx["user_id"]}
            kit_id = self._insert(conn, "wo_kits", values)
            kit = self._row(conn, ctx, "wo_kits", kit_id, "kit")
            seen = set()
            for item in components:
                product_id = item.get("product_id")
                if product_id in seen:
                    _error(422, "components must not repeat a product")
                seen.add(product_id)
                self._add_kit_component(conn, ctx, kit, item)
            self._audit(conn, ctx, "warehouseops.kit_created", "wo_kit", kit_id, values)
            return self._kit_view(conn, ctx, kit_id)

    def list_kits(self, ctx, query):
        sql = """SELECT k.*, p.sku AS finished_sku, p.name AS finished_name, COUNT(c.id) AS component_count FROM wo_kits k JOIN products p ON p.id=k.finished_product_id
                  LEFT JOIN wo_kit_components c ON c.kit_id=k.id WHERE k.org_id=? GROUP BY k.id ORDER BY k.name"""
        result = self._list(ctx, query, sql, [ctx["org_id"]], "SELECT COUNT(*) AS c FROM wo_kits WHERE org_id=?")
        conn = self.db.connect()
        result["items"] = [self._kit_view(conn, ctx, item["id"]) for item in result["items"]]
        return result

    def kit_detail(self, ctx, kit_id):
        self._read(ctx)
        return self._kit_view(self.db.connect(), ctx, kit_id)

    def add_kit_component(self, ctx, kit_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            kit = self._row(conn, ctx, "wo_kits", kit_id, "kit")
            component_id = self._add_kit_component(conn, ctx, kit, body)
            self._update(conn, ctx, "wo_kits", kit_id, {"updated_at": _now_text()}, "kit")
            self._audit(conn, ctx, "warehouseops.kit_component_added", "wo_kit", kit_id, {"component_id": component_id, "product_id": body.get("product_id")})
            return self._kit_view(conn, ctx, kit_id)

    def update_kit(self, ctx, kit_id, body):
        self._write(ctx, "manager")
        updates = {}
        if "name" in body:
            updates["name"] = _text(body, "name", max_len=160)
        if "yield_qty" in body:
            updates["yield_qty"] = _int(body, "yield_qty", 1, 1000000)
        if "active" in body:
            updates["active"] = _bool(body, "active")
        updates["updated_at"] = _now_text()
        with self.db.tx() as conn:
            self._update(conn, ctx, "wo_kits", kit_id, updates, "kit")
            self._audit(conn, ctx, "warehouseops.kit_updated", "wo_kit", kit_id, updates)
            return self._kit_view(conn, ctx, kit_id)

    def _kit_order_view(self, conn, ctx, order_id):
        order = self._row(conn, ctx, "wo_kit_orders", order_id, "kit order")
        order["kit"] = self._kit_view(conn, ctx, order["kit_id"])
        order["lines"] = [dict(row) for row in conn.execute(
            """SELECT l.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date FROM wo_kit_order_lines l JOIN products p ON p.id=l.product_id JOIN batches bt ON
                bt.id=l.batch_id WHERE l.org_id=? AND l.kit_order_id=? ORDER BY l.id""",
            (ctx["org_id"], order_id)).fetchall()]
        return order

    def create_kit_order(self, ctx, body):
        self._write(ctx)
        kit_id = _int(body, "kit_id", 1)
        warehouse_id = _int(body, "warehouse_id", 1)
        self._core_row(ctx, "warehouses", warehouse_id)
        with self.db.tx() as conn:
            kit = self._row(conn, ctx, "wo_kits", kit_id, "kit")
            if not kit["active"]:
                _error(409, "kit is inactive")
            qty = _int(body, "qty", 1, 1000000)
            if qty % kit["yield_qty"]:
                _error(422, "qty must be a whole multiple of kit yield")
            values = {"org_id": ctx["org_id"], "kit_id": kit_id, "warehouse_id": warehouse_id, "direction": _choice(body, "direction", ("assembly", "disassembly")), "qty": qty,
                "output_lot": _text(body, "output_lot", required=False, max_len=80, default=""), "output_expiry_date": _date(body, "output_expiry_date"),
                "assigned_to": self._optional_member(conn, ctx, body), "created_by": ctx["user_id"]}
            order_id = self._insert(conn, "wo_kit_orders", values)
            self._create_labour(conn, ctx, "kit", values["direction"].title() + " " + kit["code"], warehouse_id, values["assigned_to"], qty, "wo_kit_order", order_id)
            self._audit(conn, ctx, "warehouseops.kit_order_created", "wo_kit_order", order_id, values)
            return self._kit_order_view(conn, ctx, order_id)

    def list_kit_orders(self, ctx, query):
        where = ["o.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("kit_id", "warehouse_id"):
            value = self._query_int(query, field)
            if value:
                where.append("o.%s=?" % field)
                params.append(value)
        for field in ("direction", "status"):
            value = self._query_value(query, field)
            if value:
                where.append("o.%s=?" % field)
                params.append(value)
        sql = """SELECT o.*, k.code AS kit_code, k.name AS kit_name FROM wo_kit_orders o JOIN wo_kits k ON k.id=o.kit_id WHERE %s ORDER BY o.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_kit_orders o WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def kit_order_detail(self, ctx, order_id):
        self._read(ctx)
        return self._kit_order_view(self.db.connect(), ctx, order_id)

    def _consume_fefo(self, conn, ctx, warehouse_id, product_id, qty, reason, ref_type, ref_id):
        balances = self._balances(conn, ctx, warehouse_id=warehouse_id, product_id=product_id)
        held = self._held_map(conn, ctx)
        remaining = qty
        consumed = []
        for batch in balances:
            if remaining <= 0:
                break
            if batch["expiry_date"] and batch["expiry_date"] < _today():
                continue
            available = max(0, batch["available"] - held.get(batch["id"], 0))
            take = min(remaining, available)
            if not take:
                continue
            self._drain_bin_stock(conn, ctx, batch, take, reason, ref_type, ref_id)
            self.app.move_stock(conn, ctx, product_id, warehouse_id, batch["id"], -take, reason, ref_type, ref_id)
            consumed.append((batch, take))
            remaining -= take
        if remaining:
            _error(409, "not enough available component stock")
        return consumed

    def complete_kit_order(self, ctx, order_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            order = self._row(conn, ctx, "wo_kit_orders", order_id, "kit order")
            if order["status"] not in ("planned", "in_progress"):
                _error(409, "kit order is closed")
            kit = self._kit_view(conn, ctx, order["kit_id"])
            if not kit["components"]:
                _error(409, "kit has no components")
            runs = order["qty"] // kit["yield_qty"]
            output_lot = (_text(body, "output_lot", required=False, max_len=80, default="") or order["output_lot"] or _code("KIT"))
            expiry = _date(body, "output_expiry_date") or order["output_expiry_date"]
            total_cost = 0
            finished_batch_id = order["finished_batch_id"]
            if order["direction"] == "assembly":
                requirements = []
                for component in kit["components"]:
                    required = _ceil_div(component["qty"] * runs * (10000 + component["scrap_bps"]), 10000)
                    requirements.append((component, required))
                    balances = self._balances(conn, ctx, warehouse_id=order["warehouse_id"], product_id=component["product_id"])
                    held = self._held_map(conn, ctx)
                    available = sum(max(0, batch["available"] - held.get(batch["id"], 0)) for batch in balances if not batch["expiry_date"] or batch["expiry_date"] >= _today())
                    if available < required:
                        _error(409, "not enough available stock for component " + component["sku"])
                for component, required in requirements:
                    consumed = self._consume_fefo(conn, ctx, order["warehouse_id"], component["product_id"], required, "kit_consumption", "wo_kit_order", order_id)
                    for batch, take in consumed:
                        total_cost += take * batch["cost_cents"]
                        self._insert(conn, "wo_kit_order_lines", {"org_id": ctx["org_id"], "kit_order_id": order_id, "product_id": component["product_id"], "batch_id": batch["id"],
                            "direction": "consumed", "qty": take, "unit_cost_cents": batch["cost_cents"]})
                unit_cost = _ceil_div(total_cost, order["qty"])
                batch = self.app.get_or_create_batch(conn, ctx["org_id"], kit["finished_product_id"], order["warehouse_id"], output_lot, expiry, unit_cost)
                finished_batch_id = batch["id"]
                self.app.move_stock(conn, ctx, kit["finished_product_id"], order["warehouse_id"], batch["id"], order["qty"], "kit_production", "wo_kit_order", order_id)
                self._insert(conn, "wo_kit_order_lines", {"org_id": ctx["org_id"], "kit_order_id": order_id, "product_id": kit["finished_product_id"], "batch_id": batch["id"],
                    "direction": "produced", "qty": order["qty"], "unit_cost_cents": unit_cost})
                output_bin_id = body.get("output_bin_id")
                if output_bin_id is not None:
                    bin_row = self._row(conn, ctx, "wo_bins", _core().clean_int(output_bin_id, "output_bin_id", 1), "bin")
                    batch_view = dict(batch)
                    batch_view["warehouse_id"] = order["warehouse_id"]
                    batch_view["product_id"] = kit["finished_product_id"]
                    self._add_bin_stock(conn, ctx, bin_row, batch_view, order["qty"], "kit_production", "wo_kit_order", order_id)
            else:
                consumed = self._consume_fefo(conn, ctx, order["warehouse_id"], kit["finished_product_id"], order["qty"], "kit_disassembly", "wo_kit_order", order_id)
                finished_cost = sum(take * batch["cost_cents"] for batch, take in consumed)
                total_cost = finished_cost
                for batch, take in consumed:
                    finished_batch_id = batch["id"]
                    self._insert(conn, "wo_kit_order_lines", {"org_id": ctx["org_id"], "kit_order_id": order_id, "product_id": kit["finished_product_id"], "batch_id": batch["id"],
                        "direction": "consumed", "qty": take, "unit_cost_cents": batch["cost_cents"]})
                weights = []
                for component in kit["components"]:
                    produced_qty = component["qty"] * runs
                    weights.append(produced_qty * max(component["cost_cents"], 1))
                total_weight = sum(weights) or 1
                allocated_cost = 0
                for index, component in enumerate(kit["components"]):
                    produced_qty = component["qty"] * runs
                    if index == len(kit["components"]) - 1:
                        component_cost = finished_cost - allocated_cost
                    else:
                        component_cost = finished_cost * weights[index] // total_weight
                        allocated_cost += component_cost
                    unit_cost = _ceil_div(component_cost, produced_qty)
                    lot = output_lot + component["sku"]
                    batch = self.app.get_or_create_batch(conn, ctx["org_id"], component["product_id"], order["warehouse_id"], lot, expiry, unit_cost)
                    self.app.move_stock(conn, ctx, component["product_id"], order["warehouse_id"], batch["id"], produced_qty, "kit_disassembly_output", "wo_kit_order", order_id)
                    self._insert(conn, "wo_kit_order_lines", {"org_id": ctx["org_id"], "kit_order_id": order_id, "product_id": component["product_id"], "batch_id": batch["id"],
                        "direction": "produced", "qty": produced_qty, "unit_cost_cents": unit_cost})
                unit_cost = _ceil_div(total_cost, order["qty"])
            updates = {"status": "completed", "output_lot": output_lot, "output_expiry_date": expiry, "finished_batch_id": finished_batch_id,
                "total_cost_cents": total_cost, "unit_cost_cents": unit_cost, "completed_at": _now_text(), "completed_by": ctx["user_id"]}
            self._update(conn, ctx, "wo_kit_orders", order_id, updates, "kit order")
            self._finish_linked_labour(conn, ctx, "wo_kit_order", order_id, order["qty"])
            self._audit(conn, ctx, "warehouseops.kit_order_completed", "wo_kit_order", order_id, {"direction": order["direction"], "qty": order["qty"],
                         "total_cost_cents": total_cost, "output_lot": output_lot})
            return self._kit_order_view(conn, ctx, order_id)

    def cancel_kit_order(self, ctx, order_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            order = self._row(conn, ctx, "wo_kit_orders", order_id, "kit order")
            if order["status"] == "completed":
                _error(409, "completed kit order cannot be cancelled")
            self._update(conn, ctx, "wo_kit_orders", order_id, {"status": "cancelled"}, "kit order")
            conn.execute(
                """UPDATE wo_labour_tasks SET status='cancelled', version=version+1 WHERE org_id=? AND ref_type='wo_kit_order' AND ref_id=? AND status IN
                    ('open','in_progress')""", (ctx["org_id"], order_id))
            self._audit(conn, ctx, "warehouseops.kit_order_cancelled", "wo_kit_order", order_id, {"reason": _text(body, "reason", required=False, max_len=300, default="")})
            return self._kit_order_view(conn, ctx, order_id)

    # ------------------------------------------------------------------
    # Quality holds and quarantine
    # ------------------------------------------------------------------
    def _hold_view(self, conn, ctx, hold_id):
        row = conn.execute(
            """SELECT h.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, b.code AS bin_code, w.name AS warehouse_name, (h.qty_held - h.qty_released) AS
                qty_remaining FROM wo_quality_holds h JOIN products p ON p.id=h.product_id JOIN batches bt ON bt.id=h.batch_id JOIN warehouses w ON w.id=h.warehouse_id
                LEFT JOIN wo_bins b ON b.id=h.bin_id WHERE h.org_id=? AND h.id=?""", (ctx["org_id"], hold_id)).fetchone()
        if not row:
            _error(404, "quality hold not found")
        return dict(row)

    def create_quality_hold(self, ctx, body):
        self._write(ctx, "manager")
        batch_id = _int(body, "batch_id", 1)
        with self.db.tx() as conn:
            batch = self._balance_map(conn, ctx).get(batch_id)
            if not batch:
                _error(404, "batch not found")
            already_held = self._held_qty(conn, ctx, batch_id)
            qty = body.get("qty")
            qty = (max(0, batch["on_hand"] - already_held) if qty is None else _core().clean_int(qty, "qty", 1, 1000000))
            if qty <= 0 or already_held + qty > batch["on_hand"]:
                _error(409, "hold quantity exceeds unheld batch stock")
            bin_id = body.get("bin_id")
            if bin_id is not None:
                bin_id = _core().clean_int(bin_id, "bin_id", 1)
                bin_row = self._row(conn, ctx, "wo_bins", bin_id, "bin")
                if bin_row["warehouse_id"] != batch["warehouse_id"]:
                    _error(422, "bin belongs to another warehouse")
                located = conn.execute("""SELECT qty FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=?""", (ctx["org_id"], bin_id, batch_id)).fetchone()
                if not located or located["qty"] < qty:
                    _error(409, "bin does not hold enough of this batch")
            values = {"org_id": ctx["org_id"], "warehouse_id": batch["warehouse_id"], "product_id": batch["product_id"], "batch_id": batch_id, "bin_id": bin_id, "qty_held": qty,
                "reason": _text(body, "reason", max_len=1000), "category": _choice(body, "category", ("quality", "damage", "expiry", "recall",
                                     "supplier", "count", "other"), "quality"), "review_date": _date(body, "review_date"), "created_by": ctx["user_id"]}
            hold_id = self._insert(conn, "wo_quality_holds", values)
            conn.execute(
                """UPDATE wo_serials SET status='quarantine', version=version+1, updated_at=CURRENT_TIMESTAMP WHERE org_id=? AND batch_id=? AND status IN
                    ('received','in_stock','reserved')""",
                (ctx["org_id"], batch_id))
            self._create_labour(conn, ctx, "quality", "Quality hold on " + batch["lot"], batch["warehouse_id"], ctx["user_id"], qty, "wo_quality_hold", hold_id)
            self._audit(conn, ctx, "warehouseops.quality_hold_created", "wo_quality_hold", hold_id, values)
            return self._hold_view(conn, ctx, hold_id)

    def list_quality_holds(self, ctx, query):
        where = ["h.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "product_id", "batch_id", "bin_id"):
            value = self._query_int(query, field)
            if value:
                where.append("h.%s=?" % field)
                params.append(value)
        for field in ("status", "category"):
            value = self._query_value(query, field)
            if value:
                where.append("h.%s=?" % field)
                params.append(value)
        sql = """SELECT h.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, b.code AS bin_code, (h.qty_held - h.qty_released) AS qty_remaining FROM
                  wo_quality_holds h JOIN products p ON p.id=h.product_id JOIN batches bt ON bt.id=h.batch_id LEFT JOIN wo_bins b ON b.id=h.bin_id WHERE %s ORDER BY h.id
                  DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_quality_holds h WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def release_quality_hold(self, ctx, hold_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            hold = self._row(conn, ctx, "wo_quality_holds", hold_id, "quality hold")
            remaining = hold["qty_held"] - hold["qty_released"]
            if remaining <= 0 or hold["status"] in ("released", "scrapped"):
                _error(409, "quality hold is closed")
            qty = _int(body, "qty", 1, 1000000, remaining)
            if qty > remaining:
                _error(409, "release quantity exceeds held quantity")
            released = hold["qty_released"] + qty
            status = "released" if released == hold["qty_held"] else "partly_released"
            updates = {"qty_released": released, "status": status, "released_by": ctx["user_id"]}
            if status == "released":
                updates["released_at"] = _now_text()
                self._finish_linked_labour(conn, ctx, "wo_quality_hold", hold_id, released)
                if not self._held_qty(conn, ctx, hold["batch_id"]) - qty:
                    conn.execute(
                        """UPDATE wo_serials SET status='in_stock', version=version+1, updated_at=CURRENT_TIMESTAMP WHERE org_id=? AND batch_id=? AND
                            status='quarantine'""", (ctx["org_id"], hold["batch_id"]))
            self._update(conn, ctx, "wo_quality_holds", hold_id, updates, "quality hold")
            self._audit(conn, ctx, "warehouseops.quality_hold_released", "wo_quality_hold", hold_id, {"qty": qty, "status": status,
                         "note": _text(body, "note", required=False, max_len=500, default="")})
            return self._hold_view(conn, ctx, hold_id)

    def scrap_quality_hold(self, ctx, hold_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            hold = self._row(conn, ctx, "wo_quality_holds", hold_id, "quality hold")
            remaining = hold["qty_held"] - hold["qty_released"]
            if remaining <= 0:
                _error(409, "quality hold is closed")
            qty = _int(body, "qty", 1, 1000000, remaining)
            if qty > remaining:
                _error(409, "scrap quantity exceeds held quantity")
            batch = self._balance_map(conn, ctx).get(hold["batch_id"])
            if not batch or batch["available"] < qty:
                _error(409, "reserved stock cannot be scrapped")
            self._drain_bin_stock(conn, ctx, batch, qty, "quality_scrap", "wo_quality_hold", hold_id)
            self.app.move_stock(conn, ctx, hold["product_id"], hold["warehouse_id"], hold["batch_id"], -qty, "quality_scrap", "wo_quality_hold", hold_id,
                                _text(body, "reason", required=False, max_len=500, default=""))
            released = hold["qty_released"] + qty
            status = "scrapped" if released == hold["qty_held"] else "partly_released"
            self._update(conn, ctx, "wo_quality_holds", hold_id, {"qty_released": released, "status": status, "released_by": ctx["user_id"], "released_at": _now_text()}, "quality hold")
            conn.execute(
                """UPDATE wo_serials SET status='scrapped', version=version+1, updated_at=CURRENT_TIMESTAMP WHERE org_id=? AND batch_id=? AND status='quarantine'""", (ctx["org_id"], hold["batch_id"]))
            self._audit(conn, ctx, "warehouseops.quality_hold_scrapped", "wo_quality_hold", hold_id, {"qty": qty})
            return self._hold_view(conn, ctx, hold_id)

    # ------------------------------------------------------------------
    # Recall campaigns by lot
    # ------------------------------------------------------------------
    def _recall_view(self, conn, ctx, recall_id):
        recall = self._row(conn, ctx, "wo_recalls", recall_id, "recall")
        recall["impacts"] = [dict(row) for row in conn.execute(
            """SELECT i.*, c.name AS customer_name, c.email AS customer_email, bt.lot, s.status AS order_status FROM wo_recall_impacts i LEFT JOIN customers c ON
                c.id=i.customer_id LEFT JOIN batches bt ON bt.id=i.batch_id LEFT JOIN sales_orders s ON s.id=i.sales_order_id WHERE i.org_id=? AND i.recall_id=? ORDER BY
                i.id""",
            (ctx["org_id"], recall_id)).fetchall()]
        recall["batches"] = [dict(row) for row in conn.execute(
            """SELECT b.*, p.sku, p.name AS product_name, w.name AS warehouse_name FROM batches b JOIN products p ON p.id=b.product_id JOIN warehouses w ON
                w.id=b.warehouse_id WHERE b.org_id=? AND b.lot=? AND (? IS NULL OR b.product_id=?) ORDER BY b.id""",
            (ctx["org_id"], recall["lot"], recall["product_id"], recall["product_id"])).fetchall()]
        recall["holds"] = [dict(row) for row in conn.execute("""SELECT * FROM wo_quality_holds WHERE org_id=? AND recall_id=? ORDER BY id""", (ctx["org_id"], recall_id)).fetchall()]
        recall["customers_affected"] = len({item["customer_id"] for item in recall["impacts"] if item["customer_id"]})
        recall["orders_affected"] = len({item["sales_order_id"] for item in recall["impacts"] if item["sales_order_id"]})
        recall["acknowledged"] = sum(1 for item in recall["impacts"] if item["notification_status"] == "acknowledged")
        return recall

    def create_recall(self, ctx, body):
        self._write(ctx, "manager")
        lot = _text(body, "lot", max_len=80)
        product_id = body.get("product_id")
        if product_id is not None:
            product_id = _core().clean_int(product_id, "product_id", 1)
            self._core_row(ctx, "products", product_id)
        with self.db.tx() as conn:
            balances = [batch for batch in self._balances(conn, ctx) if batch["lot"] == lot and (not product_id or batch["product_id"] == product_id)]
            if not balances:
                _error(404, "no batch found for this lot")
            batch_ids = [batch["id"] for batch in balances]
            marks = ",".join("?" for _ in batch_ids)
            shipped_rows = conn.execute(
                """SELECT m.batch_id, m.ref_id AS sales_order_id, SUM(-m.delta) AS qty, s.customer_id FROM movements m LEFT JOIN sales_orders s ON s.id=m.ref_id WHERE
                    m.org_id=? AND m.batch_id IN (%s) AND m.delta<0 AND m.reason='sale_shipment' GROUP BY m.batch_id, m.ref_id, s.customer_id""" % marks,
                [ctx["org_id"]] + batch_ids).fetchall()
            qty_on_hand = sum(max(0, batch["on_hand"]) for batch in balances)
            qty_shipped = sum(row["qty"] or 0 for row in shipped_rows)
            values = {"org_id": ctx["org_id"], "product_id": product_id, "lot": lot, "reason": _text(body, "reason", max_len=1000), "severity": _choice(body, "severity",
                                    ("low", "medium", "high", "critical"), "high"), "status": "notifying" if shipped_rows else "open",
                "qty_on_hand": qty_on_hand, "qty_shipped": qty_shipped, "regulator_ref": _text(body, "regulator_ref", required=False, max_len=160, default=""), "created_by": ctx["user_id"]}
            recall_id = self._insert(conn, "wo_recalls", values)
            for batch in balances:
                unheld = batch["on_hand"] - self._held_qty(conn, ctx, batch["id"])
                if unheld > 0:
                    self._insert(conn, "wo_quality_holds", {"org_id": ctx["org_id"], "warehouse_id": batch["warehouse_id"],
                        "product_id": batch["product_id"], "batch_id": batch["id"], "recall_id": recall_id, "qty_held": unheld, "reason": "Recall " + lot + ": " + values["reason"],
                        "category": "recall", "created_by": ctx["user_id"]})
            for row in shipped_rows:
                self._insert(conn, "wo_recall_impacts", {"org_id": ctx["org_id"], "recall_id": recall_id, "batch_id": row["batch_id"], "sales_order_id": row["sales_order_id"],
                    "customer_id": row["customer_id"], "qty_shipped": row["qty"]})
            if not shipped_rows:
                for batch in balances:
                    self._insert(conn, "wo_recall_impacts", {"org_id": ctx["org_id"], "recall_id": recall_id,
                        "batch_id": batch["id"], "qty_shipped": 0, "notification_status": "acknowledged", "note": "Stock remained in warehouse"})
            self._create_labour(conn, ctx, "recall", "Recall lot " + lot, None, ctx["user_id"], qty_on_hand + qty_shipped, "wo_recall", recall_id, 10)
            self._audit(conn, ctx, "warehouseops.recall_created", "wo_recall", recall_id, {"lot": lot, "qty_on_hand": qty_on_hand, "qty_shipped": qty_shipped, "batches": batch_ids})
            return self._recall_view(conn, ctx, recall_id)

    def list_recalls(self, ctx, query):
        where = ["r.org_id=?"]
        params = [ctx["org_id"]]
        status = self._query_value(query, "status")
        if status:
            where.append("r.status=?")
            params.append(status)
        lot = self._query_value(query, "lot")
        if lot:
            where.append("r.lot=?")
            params.append(lot)
        sql = """SELECT r.*, p.sku, p.name AS product_name, COUNT(i.id) AS impact_count FROM wo_recalls r LEFT JOIN products p ON p.id=r.product_id LEFT JOIN
                  wo_recall_impacts i ON i.recall_id=r.id WHERE %s GROUP BY r.id ORDER BY r.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_recalls r WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def recall_detail(self, ctx, recall_id):
        self._read(ctx)
        return self._recall_view(self.db.connect(), ctx, recall_id)

    def update_recall_impact(self, ctx, recall_id, impact_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            recall = self._row(conn, ctx, "wo_recalls", recall_id, "recall")
            if recall["status"] in ("closed", "cancelled"):
                _error(409, "recall is closed")
            impact = self._row(conn, ctx, "wo_recall_impacts", impact_id, "recall impact")
            if impact["recall_id"] != recall_id:
                _error(404, "recall impact not found")
            updates = {"updated_at": _now_text()}
            if "notification_status" in body:
                status = _choice(body, "notification_status", ("pending", "notified", "acknowledged", "unreachable"))
                updates["notification_status"] = status
                if status == "notified":
                    updates["notified_at"] = _now_text()
                if status == "acknowledged":
                    updates["acknowledged_at"] = _now_text()
                    if not impact["notified_at"]:
                        updates["notified_at"] = _now_text()
            recovered_delta = 0
            if "qty_recovered" in body:
                recovered = _int(body, "qty_recovered", 0, 1000000)
                if recovered > impact["qty_shipped"]:
                    _error(409, "recovered quantity exceeds shipped quantity")
                recovered_delta = recovered - impact["qty_recovered"]
                updates["qty_recovered"] = recovered
            if "note" in body:
                updates["note"] = _text(body, "note", required=False, max_len=1000)
            self._update(conn, ctx, "wo_recall_impacts", impact_id, updates, "recall impact")
            if recovered_delta:
                total = max(0, recall["qty_recovered"] + recovered_delta)
                self._update(conn, ctx, "wo_recalls", recall_id, {"qty_recovered": total, "status": "recovering"}, "recall")
            self._audit(conn, ctx, "warehouseops.recall_impact_updated", "wo_recall", recall_id, {"impact_id": impact_id, "updates": updates})
            return self._recall_view(conn, ctx, recall_id)

    def close_recall(self, ctx, recall_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            recall = self._row(conn, ctx, "wo_recalls", recall_id, "recall")
            if recall["status"] in ("closed", "cancelled"):
                _error(409, "recall is already closed")
            pending = conn.execute(
                """SELECT COUNT(*) AS c FROM wo_recall_impacts WHERE org_id=? AND recall_id=? AND qty_shipped>0 AND notification_status NOT IN
                    ('acknowledged','unreachable')""",
                (ctx["org_id"], recall_id)).fetchone()["c"]
            if pending and not _bool(body, "force", False):
                _error(409, "customer impacts still need acknowledgement")
            if _bool(body, "release_holds", False):
                holds = conn.execute("""SELECT * FROM wo_quality_holds WHERE org_id=? AND recall_id=? AND status IN ('quarantine','partly_released')""", (ctx["org_id"], recall_id)).fetchall()
                for hold in holds:
                    conn.execute("""UPDATE wo_quality_holds SET qty_released=qty_held, status='released', released_by=?, released_at=?, version=version+1 WHERE id=?""",
                        (ctx["user_id"], _now_text(), hold["id"]))
            self._update(conn, ctx, "wo_recalls", recall_id, {"status": "closed", "closed_at": _now_text(), "closed_by": ctx["user_id"]}, "recall")
            self._finish_linked_labour(conn, ctx, "wo_recall", recall_id, recall["qty_recovered"])
            self._audit(conn, ctx, "warehouseops.recall_closed", "wo_recall", recall_id, {"force": _bool(body, "force", False), "release_holds": _bool(body, "release_holds", False)})
            return self._recall_view(conn, ctx, recall_id)

    # ------------------------------------------------------------------
    # ABC classification and cycle counting
    # ------------------------------------------------------------------
    def classify_products(self, ctx, query=None, body=None):
        self._read(ctx)
        body = body or {}
        query = query or {}
        warehouse_id = body.get("warehouse_id") or self._query_int(query, "warehouse_id")
        days = body.get("days") or self._query_value(query, "days", "90")
        try:
            days = int(days)
        except (TypeError, ValueError):
            _error(422, "days must be a whole number")
        if days < 1 or days > 3650:
            _error(422, "days is outside the allowed range")
        since = (date.today() - timedelta(days=days)).isoformat()
        sql = """SELECT p.id AS product_id, p.sku, p.name, p.category, p.cost_cents, COALESCE(SUM(ABS(m.delta)),0) AS movement_units, COALESCE(SUM(CASE WHEN m.delta<0
                  THEN -m.delta ELSE 0 END),0) AS outbound_units FROM products p LEFT JOIN movements m ON m.product_id=p.id AND m.org_id=p.org_id AND
                  substr(m.created_at,1,10)>=? WHERE p.org_id=? AND p.active=1"""
        params = [since, ctx["org_id"]]
        if warehouse_id:
            warehouse_id = _core().clean_int(warehouse_id, "warehouse_id", 1)
            self._core_row(ctx, "warehouses", warehouse_id)
            sql += " AND (m.warehouse_id=? OR m.id IS NULL)"
            params.append(warehouse_id)
        sql += " GROUP BY p.id ORDER BY p.name"
        rows = self.db.query(sql, params)
        conn = self.db.connect()
        balances = self._balances(conn, ctx, warehouse_id=warehouse_id)
        stock = {}
        expiry_risk = {}
        soon = (date.today() + timedelta(days=30)).isoformat()
        for batch in balances:
            stock[batch["product_id"]] = stock.get(batch["product_id"], 0) + max(0, batch["on_hand"])
            if batch["expiry_date"] and batch["expiry_date"] <= soon and batch["on_hand"] > 0:
                expiry_risk[batch["product_id"]] = True
        for row in rows:
            row["on_hand"] = stock.get(row["product_id"], 0)
            row["movement_value_cents"] = row["movement_units"] * row["cost_cents"]
            row["stock_value_cents"] = row["on_hand"] * row["cost_cents"]
            row["score_cents"] = row["movement_value_cents"] + row["stock_value_cents"] // 10
            row["expiry_risk"] = bool(expiry_risk.get(row["product_id"]))
        ranked = sorted(rows, key=lambda item: (-item["score_cents"], item["sku"]))
        total_score = sum(row["score_cents"] for row in ranked)
        cumulative = 0
        for row in ranked:
            before = cumulative
            cumulative += row["score_cents"]
            share_before = before * 10000 // total_score if total_score else 10000
            if total_score and share_before < 7000:
                row["abc_class"] = "A"
            elif total_score and share_before < 9000:
                row["abc_class"] = "B"
            else:
                row["abc_class"] = "C"
            if row["expiry_risk"] and row["abc_class"] == "C" and row["on_hand"]:
                row["abc_class"] = "B"
            row["cumulative_share_bps"] = cumulative * 10000 // total_score if total_score else 0
            row["recommended_frequency_days"] = {"A": 30, "B": 90, "C": 180}[row["abc_class"]]
        summary = {label: sum(1 for row in ranked if row["abc_class"] == label) for label in ("A", "B", "C")}
        return {"items": ranked, "summary": summary, "days": days, "warehouse_id": warehouse_id, "total_score_cents": total_score}

    def create_cycle_plan(self, ctx, body):
        self._write(ctx, "manager")
        warehouse_id = _int(body, "warehouse_id", 1)
        self._core_row(ctx, "warehouses", warehouse_id)
        with self.db.tx() as conn:
            zone_id = body.get("zone_id")
            if zone_id is not None:
                zone_id = _core().clean_int(zone_id, "zone_id", 1)
                zone = self._row(conn, ctx, "wo_zones", zone_id, "zone")
                if zone["warehouse_id"] != warehouse_id:
                    _error(422, "zone belongs to another warehouse")
            abc_class = _choice(body, "abc_class", ("A", "B", "C", "all"), "A")
            default_days = {"A": 30, "B": 90, "C": 180, "all": 90}[abc_class]
            values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "zone_id": zone_id, "name": _text(body, "name", max_len=160), "abc_class": abc_class,
                "frequency_days": _int(body, "frequency_days", 1, 3650, default_days), "blind": _bool(body, "blind", True),
                "variance_threshold_qty": _int(body, "variance_threshold_qty", 0, 1000000, 0), "variance_threshold_bps": _int(body, "variance_threshold_bps", 0, 10000, 0),
                "created_by": ctx["user_id"]}
            plan_id = self._insert(conn, "wo_cycle_plans", values)
            self._audit(conn, ctx, "warehouseops.cycle_plan_created", "wo_cycle_plan", plan_id, values)
            return self._row(conn, ctx, "wo_cycle_plans", plan_id, "cycle plan")

    def list_cycle_plans(self, ctx, query):
        where = ["p.org_id=?"]
        params = [ctx["org_id"]]
        warehouse_id = self._query_int(query, "warehouse_id")
        if warehouse_id:
            where.append("p.warehouse_id=?")
            params.append(warehouse_id)
        sql = """SELECT p.*, w.name AS warehouse_name, z.code AS zone_code, COUNT(c.id) AS count_runs FROM wo_cycle_plans p JOIN warehouses w ON w.id=p.warehouse_id
                  LEFT JOIN wo_zones z ON z.id=p.zone_id LEFT JOIN wo_cycle_counts c ON c.plan_id=p.id WHERE %s GROUP BY p.id ORDER BY p.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_cycle_plans p WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def _cycle_view(self, conn, ctx, count_id, reveal_expected=None):
        count = self._row(conn, ctx, "wo_cycle_counts", count_id, "cycle count")
        role_rank = {"viewer": 1, "staff": 2, "manager": 3, "admin": 4, "owner": 5}
        if reveal_expected is None:
            reveal_expected = (not count["blind"] or count["status"] in ("counted", "approved", "rejected") or role_rank.get(ctx.get("role"), 0) >= 3)
        lines = []
        for row in conn.execute(
                """SELECT l.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, b.code AS bin_code FROM wo_cycle_lines l JOIN products p ON p.id=l.product_id JOIN
                    batches bt ON bt.id=l.batch_id LEFT JOIN wo_bins b ON b.id=l.bin_id WHERE l.org_id=? AND l.count_id=? ORDER BY l.abc_class, p.name, bt.lot""",
                (ctx["org_id"], count_id)).fetchall():
            line = dict(row)
            if reveal_expected:
                line["variance"] = (None if line["counted_qty"] is None else line["counted_qty"] - line["expected_qty"])
                line["variance_bps"] = (None if line["counted_qty"] is None or not line["expected_qty"] else abs(line["variance"]) * 10000 // line["expected_qty"])
            else:
                line["expected_qty"] = None
                line["variance"] = None
                line["variance_bps"] = None
            lines.append(line)
        count["lines"] = lines
        count["blind"] = bool(count["blind"])
        count["expected_revealed"] = bool(reveal_expected)
        count["lines_total"] = len(lines)
        count["lines_counted"] = sum(1 for line in lines if line["counted_qty"] is not None)
        if reveal_expected:
            count["variance_units"] = sum(line["variance"] or 0 for line in lines)
            count["variance_lines"] = sum(1 for line in lines if line["variance"])
        return count

    def generate_cycle_count(self, ctx, plan_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            plan = self._row(conn, ctx, "wo_cycle_plans", plan_id, "cycle plan")
            if not plan["active"]:
                _error(409, "cycle plan is inactive")
            classification = self.classify_products(ctx, body={"warehouse_id": plan["warehouse_id"]})
            class_by_product = {item["product_id"]: item["abc_class"] for item in classification["items"]}
            balances = self._balances(conn, ctx, warehouse_id=plan["warehouse_id"])
            selected = []
            for batch in balances:
                abc_class = class_by_product.get(batch["product_id"], "C")
                if plan["abc_class"] != "all" and abc_class != plan["abc_class"]:
                    continue
                if batch["on_hand"] <= 0 and not _bool(body, "include_zero", False):
                    continue
                selected.append((batch, abc_class))
            limit = _int(body, "limit", 1, 1000, 200)
            selected = selected[:limit]
            if not selected:
                _error(409, "no stock matches this cycle plan")
            assigned_to = self._optional_member(conn, ctx, body)
            due_date = _date(body, "due_date") or (date.today() + timedelta(days=7)).isoformat()
            count_id = self._insert(conn, "wo_cycle_counts", {"org_id": ctx["org_id"], "plan_id": plan_id, "warehouse_id": plan["warehouse_id"], "blind": plan["blind"],
                "due_date": due_date, "assigned_to": assigned_to, "created_by": ctx["user_id"]})
            bin_rows = {}
            for row in conn.execute(
                    """SELECT s.batch_id, s.bin_id, s.qty, b.zone_id FROM wo_bin_stock s JOIN wo_bins b ON b.id=s.bin_id WHERE s.org_id=? AND s.warehouse_id=? AND
                        s.qty>0 ORDER BY b.pick_sequence""",
                    (ctx["org_id"], plan["warehouse_id"])):
                if plan["zone_id"] and row["zone_id"] != plan["zone_id"]:
                    continue
                bin_rows.setdefault(row["batch_id"], []).append(dict(row))
            lines_created = 0
            for batch, abc_class in selected:
                locations = bin_rows.get(batch["id"], [])
                if plan["zone_id"] and not locations:
                    continue
                if locations and _bool(body, "by_bin", True):
                    for location in locations:
                        self._insert(conn, "wo_cycle_lines", {"org_id": ctx["org_id"], "count_id": count_id, "product_id": batch["product_id"], "batch_id": batch["id"],
                            "bin_id": location["bin_id"], "abc_class": abc_class, "expected_qty": location["qty"]})
                        lines_created += 1
                else:
                    self._insert(conn, "wo_cycle_lines", {"org_id": ctx["org_id"], "count_id": count_id, "product_id": batch["product_id"], "batch_id": batch["id"],
                        "bin_id": None, "abc_class": abc_class, "expected_qty": max(0, batch["on_hand"])})
                    lines_created += 1
            if not lines_created:
                _error(409, "no located stock matches this cycle plan")
            conn.execute("UPDATE wo_cycle_plans SET last_generated_at=CURRENT_TIMESTAMP WHERE id=?", (plan_id,))
            self._create_labour(conn, ctx, "cycle_count", "Cycle count " + plan["name"], plan["warehouse_id"], assigned_to, lines_created, "wo_cycle_count", count_id)
            self._audit(conn, ctx, "warehouseops.cycle_count_generated", "wo_cycle_count", count_id, {"plan_id": plan_id, "lines": lines_created, "blind": bool(plan["blind"])})
            return self._cycle_view(conn, ctx, count_id)

    def create_cycle_count(self, ctx, body):
        """Create an ad hoc count from explicit batch or bin lines."""
        self._write(ctx)
        warehouse_id = _int(body, "warehouse_id", 1)
        self._core_row(ctx, "warehouses", warehouse_id)
        items = _lines(body, "lines")
        with self.db.tx() as conn:
            balances = self._balance_map(conn, ctx, warehouse_id=warehouse_id)
            assigned_to = self._optional_member(conn, ctx, body)
            count_id = self._insert(conn, "wo_cycle_counts", {"org_id": ctx["org_id"], "warehouse_id": warehouse_id,
                "blind": _bool(body, "blind", True), "due_date": _date(body, "due_date"), "assigned_to": assigned_to, "created_by": ctx["user_id"]})
            classification = self.classify_products(ctx, body={"warehouse_id": warehouse_id})
            classes = {item["product_id"]: item["abc_class"] for item in classification["items"]}
            for item in items:
                batch_id = _core().clean_int(item.get("batch_id"), "batch_id", 1)
                batch = balances.get(batch_id)
                if not batch:
                    _error(404, "batch not found in warehouse")
                bin_id = item.get("bin_id")
                expected = max(0, batch["on_hand"])
                if bin_id is not None:
                    bin_id = _core().clean_int(bin_id, "bin_id", 1)
                    located = conn.execute("""SELECT qty FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=?""", (ctx["org_id"], bin_id, batch_id)).fetchone()
                    expected = located["qty"] if located else 0
                self._insert(conn, "wo_cycle_lines", {"org_id": ctx["org_id"], "count_id": count_id, "product_id": batch["product_id"], "batch_id": batch_id, "bin_id": bin_id,
                    "abc_class": classes.get(batch["product_id"], "C"), "expected_qty": expected})
            self._create_labour(conn, ctx, "cycle_count", "Ad hoc cycle count", warehouse_id, assigned_to, len(items), "wo_cycle_count", count_id)
            self._audit(conn, ctx, "warehouseops.cycle_count_created", "wo_cycle_count", count_id, {"lines": len(items)})
            return self._cycle_view(conn, ctx, count_id)

    def list_cycle_counts(self, ctx, query):
        where = ["c.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "plan_id", "assigned_to"):
            value = self._query_int(query, field)
            if value:
                where.append("c.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("c.status=?")
            params.append(status)
        sql = """SELECT c.*, p.name AS plan_name, p.abc_class, COUNT(l.id) AS lines_total, SUM(CASE WHEN l.counted_qty IS NOT NULL THEN 1 ELSE 0 END) AS lines_counted,
                  SUM(COALESCE(l.counted_qty, l.expected_qty) - l.expected_qty) AS variance_units FROM wo_cycle_counts c LEFT JOIN wo_cycle_plans p ON p.id=c.plan_id
                  LEFT JOIN wo_cycle_lines l ON l.count_id=c.id WHERE %s GROUP BY c.id ORDER BY c.id DESC""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_cycle_counts c WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def cycle_count_detail(self, ctx, count_id):
        self._read(ctx)
        return self._cycle_view(self.db.connect(), ctx, count_id)

    def submit_cycle_count(self, ctx, count_id, body):
        self._write(ctx)
        items = _lines(body, "counts")
        with self.db.tx() as conn:
            count = self._row(conn, ctx, "wo_cycle_counts", count_id, "cycle count")
            if count["status"] not in ("open", "counting"):
                _error(409, "cycle count is not open for counting")
            for item in items:
                line_id = _core().clean_int(item.get("line_id"), "line_id", 1)
                counted = _core().clean_int(item.get("counted_qty"), "counted_qty", 0, 1000000)
                line = conn.execute("SELECT * FROM wo_cycle_lines WHERE org_id=? AND count_id=? AND id=?", (ctx["org_id"], count_id, line_id)).fetchone()
                if not line:
                    _error(404, "cycle count line not found")
                conn.execute("""UPDATE wo_cycle_lines SET counted_qty=?, counted_by=?, counted_at=CURRENT_TIMESTAMP WHERE id=?""", (counted, ctx["user_id"], line_id))
            totals = conn.execute("""SELECT COUNT(*) AS total, SUM(CASE WHEN counted_qty IS NOT NULL THEN 1 ELSE 0 END) AS counted FROM wo_cycle_lines WHERE count_id=?""", (count_id,)).fetchone()
            status = "counted" if totals["total"] == totals["counted"] else "counting"
            updates = {"status": status}
            if status == "counted":
                updates["submitted_at"] = _now_text()
            self._update(conn, ctx, "wo_cycle_counts", count_id, updates, "cycle count")
            self._audit(conn, ctx, "warehouseops.cycle_count_submitted", "wo_cycle_count", count_id, {"status": status, "counted": totals["counted"], "total": totals["total"]})
            return self._cycle_view(conn, ctx, count_id)

    def approve_cycle_count(self, ctx, count_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            count = self._row(conn, ctx, "wo_cycle_counts", count_id, "cycle count")
            if count["status"] != "counted":
                _error(409, "only a fully counted cycle count can be approved")
            lines = [dict(row) for row in conn.execute("SELECT * FROM wo_cycle_lines WHERE org_id=? AND count_id=? ORDER BY id", (ctx["org_id"], count_id)).fetchall()]
            balances = self._balance_map(conn, ctx, warehouse_id=count["warehouse_id"])
            held = self._held_map(conn, ctx)
            adjustments = []
            for line in lines:
                batch = balances.get(line["batch_id"])
                if not batch:
                    _error(404, "batch not found")
                if line["bin_id"]:
                    located = conn.execute("""SELECT qty FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=?""", (ctx["org_id"], line["bin_id"], line["batch_id"])).fetchone()
                    current = located["qty"] if located else 0
                else:
                    current = batch["on_hand"]
                delta = line["counted_qty"] - current
                if batch["available"] + delta < 0:
                    _error(409, "count variance would break an active reservation")
                if delta < 0 and held.get(line["batch_id"], 0) > batch["on_hand"] + delta:
                    _error(409, "count variance would remove quality held stock")
                adjustments.append((line, batch, delta))
            for line, batch, delta in adjustments:
                if not delta:
                    continue
                if line["bin_id"]:
                    if delta > 0:
                        bin_row = self._row(conn, ctx, "wo_bins", line["bin_id"], "bin")
                        self._add_bin_stock(conn, ctx, bin_row, batch, delta, "cycle_count", "wo_cycle_count", count_id)
                    else:
                        self._remove_bin_stock(conn, ctx, line["bin_id"], batch, -delta, "cycle_count", "wo_cycle_count", count_id)
                self.app.move_stock(conn, ctx, line["product_id"], count["warehouse_id"], line["batch_id"], delta, "cycle_count", "wo_cycle_count", count_id,
                                    _text(body, "note", required=False, max_len=500, default=""))
            self._update(conn, ctx, "wo_cycle_counts", count_id, {"status": "approved", "approved_at": _now_text(), "approved_by": ctx["user_id"]}, "cycle count")
            self._finish_linked_labour(conn, ctx, "wo_cycle_count", count_id, len(lines))
            self._audit(conn, ctx, "warehouseops.cycle_count_approved", "wo_cycle_count", count_id, {"adjustments": [{"batch_id": line["batch_id"], "delta": delta}
                                         for line, batch, delta in adjustments if delta]})
            return self._cycle_view(conn, ctx, count_id)

    def recount_cycle_count(self, ctx, count_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            count = self._row(conn, ctx, "wo_cycle_counts", count_id, "cycle count")
            if count["status"] not in ("counted", "counting"):
                _error(409, "cycle count cannot be recounted now")
            line_ids = body.get("line_ids")
            if line_ids:
                line_ids = _id_list(body, "line_ids")
                marks = ",".join("?" for _ in line_ids)
                conn.execute("""UPDATE wo_cycle_lines SET counted_qty=NULL, counted_by=NULL, counted_at=NULL WHERE org_id=? AND count_id=? AND id IN (%s)""" % marks,
                    [ctx["org_id"], count_id] + line_ids)
            else:
                conn.execute("""UPDATE wo_cycle_lines SET counted_qty=NULL, counted_by=NULL, counted_at=NULL WHERE org_id=? AND count_id=?""", (ctx["org_id"], count_id))
            self._update(conn, ctx, "wo_cycle_counts", count_id, {"status": "open", "submitted_at": None, "recounts": count["recounts"] + 1}, "cycle count")
            self._audit(conn, ctx, "warehouseops.cycle_count_recount", "wo_cycle_count", count_id, {"line_ids": line_ids or [],
                         "reason": _text(body, "reason", required=False, max_len=500, default="")})
            return self._cycle_view(conn, ctx, count_id)

    # ------------------------------------------------------------------
    # Bin to bin replenishment
    # ------------------------------------------------------------------
    def create_replenishment_rule(self, ctx, body):
        self._write(ctx, "manager")
        warehouse_id = _int(body, "warehouse_id", 1)
        product_id = _int(body, "product_id", 1)
        pick_bin_id = _int(body, "pick_bin_id", 1)
        self._core_row(ctx, "warehouses", warehouse_id)
        self._core_row(ctx, "products", product_id)
        min_qty = _int(body, "min_qty", 0, 1000000)
        max_qty = _int(body, "max_qty", 1, 1000000)
        if max_qty <= min_qty:
            _error(422, "max_qty must exceed min_qty")
        with self.db.tx() as conn:
            pick_bin = self._row(conn, ctx, "wo_bins", pick_bin_id, "bin")
            if pick_bin["warehouse_id"] != warehouse_id:
                _error(422, "pick bin belongs to another warehouse")
            if pick_bin["bin_type"] not in ("pick_face", "storage"):
                _error(422, "replenishment target should be a pick face or storage bin")
            reserve_zone_id = body.get("reserve_zone_id")
            if reserve_zone_id is not None:
                reserve_zone_id = _core().clean_int(reserve_zone_id, "reserve_zone_id", 1)
                zone = self._row(conn, ctx, "wo_zones", reserve_zone_id, "zone")
                if zone["warehouse_id"] != warehouse_id:
                    _error(422, "reserve zone belongs to another warehouse")
            values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "product_id": product_id, "pick_bin_id": pick_bin_id,
                "reserve_zone_id": reserve_zone_id, "min_qty": min_qty, "max_qty": max_qty, "priority": _int(body, "priority", 1, 1000, 100), "created_by": ctx["user_id"]}
            rule_id = self._insert(conn, "wo_replenishment_rules", values)
            self._audit(conn, ctx, "warehouseops.replenishment_rule_created", "wo_replenishment_rule", rule_id, values)
            return self._row(conn, ctx, "wo_replenishment_rules", rule_id, "replenishment rule")

    def list_replenishment_rules(self, ctx, query):
        sql = """SELECT r.*, p.sku, p.name AS product_name, b.code AS pick_bin_code, COALESCE((SELECT SUM(qty) FROM wo_bin_stock s WHERE s.bin_id=r.pick_bin_id AND
                  s.product_id=r.product_id),0) AS current_qty FROM wo_replenishment_rules r JOIN products p ON p.id=r.product_id JOIN wo_bins b ON b.id=r.pick_bin_id
                  WHERE r.org_id=? ORDER BY r.priority, r.id"""
        return self._list(ctx, query, sql, [ctx["org_id"]], "SELECT COUNT(*) AS c FROM wo_replenishment_rules WHERE org_id=?")

    def evaluate_replenishment(self, ctx, body):
        self._write(ctx)
        warehouse_id = body.get("warehouse_id")
        created = []
        skipped = []
        with self.db.tx() as conn:
            assigned_to = self._optional_member(conn, ctx, body)
            sql = """SELECT * FROM wo_replenishment_rules WHERE org_id=? AND active=1"""
            params = [ctx["org_id"]]
            if warehouse_id is not None:
                warehouse_id = _core().clean_int(warehouse_id, "warehouse_id", 1)
                self._core_row(ctx, "warehouses", warehouse_id)
                sql += " AND warehouse_id=?"
                params.append(warehouse_id)
            rules = [dict(row) for row in conn.execute(sql + " ORDER BY priority, id", params).fetchall()]
            held = self._held_map(conn, ctx)
            for rule in rules:
                current = conn.execute("""SELECT COALESCE(SUM(qty),0) AS qty FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND product_id=?""",
                    (ctx["org_id"], rule["pick_bin_id"], rule["product_id"])).fetchone()["qty"]
                open_qty = conn.execute(
                    """SELECT COALESCE(SUM(qty_planned - qty_done),0) AS qty FROM wo_replenishment_tasks WHERE org_id=? AND rule_id=? AND status IN
                        ('open','in_progress')""",
                    (ctx["org_id"], rule["id"])).fetchone()["qty"]
                if current > rule["min_qty"]:
                    skipped.append({"rule_id": rule["id"], "reason": "above minimum", "current_qty": current})
                    continue
                need = rule["max_qty"] - current - open_qty
                if need <= 0:
                    skipped.append({"rule_id": rule["id"], "reason": "open tasks cover need", "current_qty": current, "open_qty": open_qty})
                    continue
                source_sql = """SELECT s.*, b.code AS bin_code, bt.lot, bt.expiry_date FROM wo_bin_stock s JOIN wo_bins b ON b.id=s.bin_id JOIN batches bt ON
                                 bt.id=s.batch_id WHERE s.org_id=? AND s.warehouse_id=? AND s.product_id=? AND s.qty>0 AND s.bin_id<>? AND b.status='available' AND
                                 b.bin_type IN ('reserve','storage','bulk')"""
                source_params = [ctx["org_id"], rule["warehouse_id"], rule["product_id"], rule["pick_bin_id"]]
                if rule["reserve_zone_id"]:
                    source_sql += " AND b.zone_id=?"
                    source_params.append(rule["reserve_zone_id"])
                source_sql += " ORDER BY bt.expiry_date IS NULL, bt.expiry_date, b.pick_sequence"
                sources = [dict(row) for row in conn.execute(source_sql, source_params)]
                for source in sources:
                    if need <= 0:
                        break
                    if source["expiry_date"] and source["expiry_date"] < _today():
                        continue
                    if held.get(source["batch_id"], 0):
                        continue
                    duplicate = conn.execute("""SELECT 1 FROM wo_replenishment_tasks WHERE org_id=? AND rule_id=? AND from_bin_id=? AND batch_id=? AND status IN ('open','in_progress')""",
                        (ctx["org_id"], rule["id"], source["bin_id"], source["batch_id"])).fetchone()
                    if duplicate:
                        continue
                    qty = min(need, source["qty"])
                    task_id = self._insert(conn, "wo_replenishment_tasks", {"org_id": ctx["org_id"], "rule_id": rule["id"], "warehouse_id": rule["warehouse_id"],
                        "product_id": rule["product_id"], "batch_id": source["batch_id"], "from_bin_id": source["bin_id"], "to_bin_id": rule["pick_bin_id"],
                        "qty_planned": qty, "priority": rule["priority"], "assigned_to": assigned_to, "created_by": ctx["user_id"]})
                    self._create_labour(conn, ctx, "replenishment", "Replenish pick face", rule["warehouse_id"], assigned_to, qty, "wo_replenishment_task", task_id, rule["priority"])
                    created.append({"task_id": task_id, "rule_id": rule["id"], "batch_id": source["batch_id"], "qty": qty, "from_bin_id": source["bin_id"], "to_bin_id": rule["pick_bin_id"]})
                    need -= qty
                if need > 0:
                    skipped.append({"rule_id": rule["id"], "reason": "reserve stock short", "current_qty": current, "short_qty": need})
            self._audit(conn, ctx, "warehouseops.replenishment_evaluated", "wo_replenishment_rule", None, {"created": len(created), "skipped": len(skipped)})
        return {"created": created, "skipped": skipped, "created_count": len(created)}

    def list_replenishment_tasks(self, ctx, query):
        where = ["t.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "product_id", "assigned_to"):
            value = self._query_int(query, field)
            if value:
                where.append("t.%s=?" % field)
                params.append(value)
        status = self._query_value(query, "status")
        if status:
            where.append("t.status=?")
            params.append(status)
        sql = """SELECT t.*, p.sku, p.name AS product_name, bt.lot, bt.expiry_date, fb.code AS from_bin_code, tb.code AS to_bin_code FROM wo_replenishment_tasks t JOIN
                  products p ON p.id=t.product_id JOIN batches bt ON bt.id=t.batch_id JOIN wo_bins fb ON fb.id=t.from_bin_id JOIN wo_bins tb ON tb.id=t.to_bin_id WHERE
                  %s ORDER BY t.priority, t.id""" % " AND ".join(where)
        count = ("SELECT COUNT(*) AS c FROM wo_replenishment_tasks t WHERE " + " AND ".join(where))
        return self._list(ctx, query, sql, params, count)

    def complete_replenishment_task(self, ctx, task_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_replenishment_tasks", task_id, "replenishment task")
            if task["status"] not in ("open", "in_progress"):
                _error(409, "replenishment task is closed")
            remaining = task["qty_planned"] - task["qty_done"]
            qty = _int(body, "qty", 1, 1000000, remaining)
            if qty > remaining:
                _error(409, "quantity exceeds planned replenishment")
            batch = self._balance_map(conn, ctx).get(task["batch_id"])
            if not batch:
                _error(404, "batch not found")
            if self._held_qty(conn, ctx, batch["id"]):
                _error(409, "quality hold blocks replenishment")
            source = conn.execute("""SELECT * FROM wo_bin_stock WHERE org_id=? AND bin_id=? AND batch_id=?""", (ctx["org_id"], task["from_bin_id"], task["batch_id"])).fetchone()
            if not source or source["qty"] < qty:
                _error(409, "source bin no longer holds enough stock")
            destination = self._row(conn, ctx, "wo_bins", task["to_bin_id"], "bin")
            self._check_bin_capacity(conn, ctx, destination, batch, qty, source["unit_weight_grams"], source["unit_volume_cm3"])
            self._remove_bin_stock(conn, ctx, task["from_bin_id"], batch, qty, "replenishment_out", "wo_replenishment_task", task_id)
            self._add_bin_stock(conn, ctx, destination, batch, qty, "replenishment_in", "wo_replenishment_task", task_id, source["unit_weight_grams"], source["unit_volume_cm3"])
            done = task["qty_done"] + qty
            status = "completed" if done == task["qty_planned"] else "partly_completed"
            if status == "partly_completed" and not _bool(body, "close_partial", False):
                status = "in_progress"
            updates = {"qty_done": done, "status": status}
            if status in ("completed", "partly_completed"):
                updates["completed_at"] = _now_text()
                updates["completed_by"] = ctx["user_id"]
                self._finish_linked_labour(conn, ctx, "wo_replenishment_task", task_id, done)
            self._update(conn, ctx, "wo_replenishment_tasks", task_id, updates, "replenishment task")
            self._audit(conn, ctx, "warehouseops.replenishment_completed", "wo_replenishment_task", task_id, {"qty": qty, "status": status})
            return self._row(conn, ctx, "wo_replenishment_tasks", task_id, "replenishment task")

    def cancel_replenishment_task(self, ctx, task_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_replenishment_tasks", task_id, "replenishment task")
            if task["status"] in ("completed", "cancelled"):
                _error(409, "replenishment task is closed")
            self._update(conn, ctx, "wo_replenishment_tasks", task_id, {"status": "cancelled"}, "replenishment task")
            conn.execute(
                """UPDATE wo_labour_tasks SET status='cancelled', version=version+1 WHERE org_id=? AND ref_type='wo_replenishment_task' AND ref_id=? AND status IN
                    ('open','in_progress')""", (ctx["org_id"], task_id))
            self._audit(conn, ctx, "warehouseops.replenishment_cancelled", "wo_replenishment_task", task_id, {"reason": _text(body, "reason", required=False, max_len=300, default="")})
            return self._row(conn, ctx, "wo_replenishment_tasks", task_id, "replenishment task")

    # ------------------------------------------------------------------
    # Labour tasks and productivity
    # ------------------------------------------------------------------
    def create_labour_task(self, ctx, body):
        self._write(ctx)
        warehouse_id = body.get("warehouse_id")
        if warehouse_id is not None:
            warehouse_id = _core().clean_int(warehouse_id, "warehouse_id", 1)
            self._core_row(ctx, "warehouses", warehouse_id)
        with self.db.tx() as conn:
            assigned_to = self._optional_member(conn, ctx, body)
            values = {"org_id": ctx["org_id"], "warehouse_id": warehouse_id, "task_type": _choice(body, "task_type", LABOUR_TYPES, "general"),
                "title": _text(body, "title", max_len=240), "ref_type": _text(body, "ref_type", required=False, max_len=80, default=""),
                "ref_id": body.get("ref_id"), "assigned_to": assigned_to, "priority": _int(body, "priority", 1, 1000, 100),
                "units_planned": _int(body, "units_planned", 0, 1000000, 0), "due_at": _text(body, "due_at", required=False, max_len=40, default="") or None, "created_by": ctx["user_id"]}
            if values["ref_id"] is not None:
                values["ref_id"] = _core().clean_int(values["ref_id"], "ref_id", 1)
            task_id = self._insert(conn, "wo_labour_tasks", values)
            self._insert(conn, "wo_labour_events", {"org_id": ctx["org_id"], "task_id": task_id, "event": "created", "user_id": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.labour_created", "wo_labour_task", task_id, values)
            return self._labour_view(conn, ctx, task_id)

    def _labour_view(self, conn, ctx, task_id):
        task = self._row(conn, ctx, "wo_labour_tasks", task_id, "labour task")
        task["events"] = [dict(row) for row in conn.execute("""SELECT * FROM wo_labour_events WHERE org_id=? AND task_id=? ORDER BY id""", (ctx["org_id"], task_id)).fetchall()]
        task["units_per_hour"] = (round(task["units_done"] * 60 / task["minutes_worked"], 2) if task["minutes_worked"] else None)
        task["overdue"] = bool(task["due_at"] and task["status"] in ("open", "in_progress") and task["due_at"] < _now_text())
        return task

    def list_labour_tasks(self, ctx, query):
        where = ["t.org_id=?"]
        params = [ctx["org_id"]]
        for field in ("warehouse_id", "assigned_to"):
            value = self._query_int(query, field)
            if value:
                where.append("t.%s=?" % field)
                params.append(value)
        for field in ("task_type", "status"):
            value = self._query_value(query, field)
            if value:
                where.append("t.%s=?" % field)
                params.append(value)
        if self._query_value(query, "overdue") in ("1", "true", "yes"):
            where.append("t.due_at IS NOT NULL AND t.due_at<? AND t.status IN ('open','in_progress')")
            params.append(_now_text())
        sql = """SELECT t.*, u.name AS assigned_name, u.email AS assigned_email, w.name AS warehouse_name FROM wo_labour_tasks t LEFT JOIN users u ON u.id=t.assigned_to
                  LEFT JOIN warehouses w ON w.id=t.warehouse_id WHERE %s ORDER BY t.priority, t.due_at IS NULL, t.due_at, t.id""" % " AND ".join(where)
        count = "SELECT COUNT(*) AS c FROM wo_labour_tasks t WHERE " + " AND ".join(where)
        return self._list(ctx, query, sql, params, count)

    def assign_labour_task(self, ctx, task_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_labour_tasks", task_id, "labour task")
            if task["status"] in ("completed", "cancelled"):
                _error(409, "labour task is closed")
            assigned_to = self._member(conn, ctx, body.get("assigned_to"))
            updates = {"assigned_to": assigned_to}
            if "priority" in body:
                updates["priority"] = _int(body, "priority", 1, 1000)
            if "due_at" in body:
                updates["due_at"] = _text(body, "due_at", required=False, max_len=40) or None
            self._update(conn, ctx, "wo_labour_tasks", task_id, updates, "labour task")
            self._insert(conn, "wo_labour_events", {"org_id": ctx["org_id"], "task_id": task_id, "event": "assigned", "user_id": ctx["user_id"], "note": "Assigned to user " + str(assigned_to)})
            self._audit(conn, ctx, "warehouseops.labour_assigned", "wo_labour_task", task_id, updates)
            return self._labour_view(conn, ctx, task_id)

    def start_labour_task(self, ctx, task_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_labour_tasks", task_id, "labour task")
            if task["status"] != "open":
                _error(409, "only an open labour task can start")
            updates = {"status": "in_progress", "started_at": _now_text()}
            if not task["assigned_to"]:
                updates["assigned_to"] = ctx["user_id"]
            self._update(conn, ctx, "wo_labour_tasks", task_id, updates, "labour task")
            self._insert(conn, "wo_labour_events", {"org_id": ctx["org_id"], "task_id": task_id, "event": "started", "user_id": ctx["user_id"]})
            self._audit(conn, ctx, "warehouseops.labour_started", "wo_labour_task", task_id, {})
            return self._labour_view(conn, ctx, task_id)

    def complete_labour_task(self, ctx, task_id, body):
        self._write(ctx)
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_labour_tasks", task_id, "labour task")
            if task["status"] not in ("open", "in_progress"):
                _error(409, "labour task is closed")
            units_done = _int(body, "units_done", 0, 1000000, task["units_planned"])
            minutes = body.get("minutes_worked")
            if minutes is None and task["started_at"]:
                try:
                    started = datetime.strptime(task["started_at"], "%Y-%m-%d %H:%M:%S")
                    minutes = max(1, int((datetime.utcnow() - started).total_seconds() // 60))
                except ValueError:
                    minutes = 0
            minutes = _core().clean_int(minutes or 0, "minutes_worked", 0, 100000)
            updates = {"status": "completed", "units_done": units_done, "minutes_worked": minutes, "completed_at": _now_text(), "assigned_to": task["assigned_to"] or ctx["user_id"]}
            if not task["started_at"]:
                updates["started_at"] = _now_text()
            self._update(conn, ctx, "wo_labour_tasks", task_id, updates, "labour task")
            self._insert(conn, "wo_labour_events", {"org_id": ctx["org_id"], "task_id": task_id, "event": "completed",
                "user_id": ctx["user_id"], "units_done": units_done, "minutes_worked": minutes, "note": _text(body, "note", required=False, max_len=500, default="")})
            self._audit(conn, ctx, "warehouseops.labour_completed", "wo_labour_task", task_id, {"units_done": units_done, "minutes_worked": minutes})
            return self._labour_view(conn, ctx, task_id)

    def cancel_labour_task(self, ctx, task_id, body):
        self._write(ctx, "manager")
        with self.db.tx() as conn:
            task = self._row(conn, ctx, "wo_labour_tasks", task_id, "labour task")
            if task["status"] == "completed":
                _error(409, "completed labour task cannot be cancelled")
            self._update(conn, ctx, "wo_labour_tasks", task_id, {"status": "cancelled"}, "labour task")
            self._insert(conn, "wo_labour_events", {"org_id": ctx["org_id"], "task_id": task_id, "event": "cancelled",
                "user_id": ctx["user_id"], "note": _text(body, "reason", required=False, max_len=500, default="")})
            self._audit(conn, ctx, "warehouseops.labour_cancelled", "wo_labour_task", task_id, {})
            return self._labour_view(conn, ctx, task_id)

    def labour_productivity(self, ctx, query):
        self._read(ctx)
        warehouse_id = self._query_int(query, "warehouse_id")
        days = self._query_value(query, "days", "30")
        try:
            days = int(days)
        except ValueError:
            _error(422, "days must be a whole number")
        if days < 1 or days > 3650:
            _error(422, "days is outside the allowed range")
        since = (date.today() - timedelta(days=days)).isoformat()
        where = ["t.org_id=?", "t.created_at>=?"]
        params = [ctx["org_id"], since]
        if warehouse_id:
            where.append("t.warehouse_id=?")
            params.append(warehouse_id)
        by_user = self.db.query(
            """SELECT t.assigned_to AS user_id, u.name, u.email, COUNT(*) AS tasks_total, SUM(CASE WHEN t.status='completed' THEN 1 ELSE 0 END) AS tasks_completed,
                SUM(CASE WHEN t.status IN ('open','in_progress') THEN 1 ELSE 0 END) AS tasks_open, SUM(CASE WHEN t.due_at IS NOT NULL AND t.due_at<CURRENT_TIMESTAMP AND
                t.status IN ('open','in_progress') THEN 1 ELSE 0 END) AS tasks_overdue, COALESCE(SUM(t.units_done),0) AS units_done, COALESCE(SUM(t.minutes_worked),0) AS
                minutes_worked FROM wo_labour_tasks t LEFT JOIN users u ON u.id=t.assigned_to WHERE %s GROUP BY t.assigned_to ORDER BY units_done DESC""" % " AND ".join(where),
            params)
        for row in by_user:
            row["completion_bps"] = (row["tasks_completed"] * 10000 // row["tasks_total"] if row["tasks_total"] else 0)
            row["units_per_hour"] = (round(row["units_done"] * 60 / row["minutes_worked"], 2) if row["minutes_worked"] else None)
        by_type = self.db.query(
            """SELECT t.task_type, COUNT(*) AS tasks_total, SUM(CASE WHEN t.status='completed' THEN 1 ELSE 0 END) AS tasks_completed, COALESCE(SUM(t.units_done),0) AS
                units_done, COALESCE(SUM(t.minutes_worked),0) AS minutes_worked FROM wo_labour_tasks t WHERE %s GROUP BY t.task_type ORDER BY units_done DESC""" % " AND ".join(where),
            params)
        for row in by_type:
            row["units_per_hour"] = (round(row["units_done"] * 60 / row["minutes_worked"], 2) if row["minutes_worked"] else None)
        totals = {"tasks_total": sum(row["tasks_total"] for row in by_user), "tasks_completed": sum(row["tasks_completed"] or 0 for row in by_user),
            "tasks_open": sum(row["tasks_open"] or 0 for row in by_user), "tasks_overdue": sum(row["tasks_overdue"] or 0 for row in by_user),
            "units_done": sum(row["units_done"] for row in by_user), "minutes_worked": sum(row["minutes_worked"] for row in by_user)}
        totals["units_per_hour"] = (round(totals["units_done"] * 60 / totals["minutes_worked"], 2) if totals["minutes_worked"] else None)
        return {"days": days, "warehouse_id": warehouse_id, "totals": totals, "by_user": by_user, "by_type": by_type}

    # ------------------------------------------------------------------
    # Dashboard and reports
    # ------------------------------------------------------------------
    def dashboard(self, ctx, query):
        self._read(ctx)
        warehouse_id = self._query_int(query, "warehouse_id")
        conn = self.db.connect()
        locations = self.locations(ctx, {"warehouse_id": warehouse_id} if warehouse_id else {})
        capacity = self.capacity_report(ctx, {"warehouse_id": warehouse_id} if warehouse_id else {})
        def count(sql, params):
            return conn.execute(sql, params).fetchone()["c"]
        scope = " AND warehouse_id=?" if warehouse_id else ""
        params = [ctx["org_id"]] + ([warehouse_id] if warehouse_id else [])
        open_putaway = count("SELECT COUNT(*) AS c FROM wo_putaway_tasks WHERE org_id=? AND status IN ('open','in_progress')" + scope, params)
        open_waves = count("SELECT COUNT(*) AS c FROM wo_waves WHERE org_id=? AND status NOT IN ('shipped','cancelled')" + scope, params)
        open_picks = count("SELECT COUNT(*) AS c FROM wo_pick_tasks WHERE org_id=? AND status IN ('open','in_progress')" + scope, params)
        open_replenishment = count("SELECT COUNT(*) AS c FROM wo_replenishment_tasks WHERE org_id=? AND status IN ('open','in_progress')" + scope, params)
        open_counts = count("SELECT COUNT(*) AS c FROM wo_cycle_counts WHERE org_id=? AND status IN ('open','counting','counted')" + scope, params)
        held_units = conn.execute("""SELECT COALESCE(SUM(qty_held - qty_released),0) AS qty FROM wo_quality_holds WHERE org_id=? AND status IN ('quarantine','partly_released')""" + scope,
            params).fetchone()["qty"]
        exceptions = count("""SELECT COUNT(*) AS c FROM wo_delivery_exceptions e JOIN wo_shipments s ON s.id=e.shipment_id WHERE e.org_id=? AND e.status IN ('open','investigating')"""
            + (" AND s.warehouse_id=?" if warehouse_id else ""), params)
        recalls = count("SELECT COUNT(*) AS c FROM wo_recalls WHERE org_id=? AND status<>'closed'", [ctx["org_id"]])
        overdue = count("""SELECT COUNT(*) AS c FROM wo_labour_tasks WHERE org_id=? AND status IN ('open','in_progress') AND due_at IS NOT NULL AND due_at<CURRENT_TIMESTAMP""" + scope, params)
        soon = (date.today() + timedelta(days=30)).isoformat()
        expiring = [item for item in locations["items"] if item["expiry_date"] and item["expiry_date"] <= soon and item["on_hand"] > 0]
        return {"warehouse_id": warehouse_id, "located_units": locations["located_units"], "unlocated_units": locations["unlocated_units"], "held_units": held_units,
            "open_putaway_tasks": open_putaway, "open_waves": open_waves, "open_pick_tasks": open_picks, "open_replenishment_tasks": open_replenishment, "open_cycle_counts": open_counts,
            "open_delivery_exceptions": exceptions, "open_recalls": recalls, "overdue_labour_tasks": overdue,
            "zones": capacity["zones"], "full_bins": capacity["full_bins"], "blocked_bins": capacity["blocked_bins"], "expiring_soon": expiring[:20]}

    def report(self, ctx, kind, query):
        self._read(ctx)
        if kind == "capacity":
            return self.capacity_report(ctx, query)
        if kind == "locations":
            return self.locations(ctx, query)
        if kind == "labour":
            return self.labour_productivity(ctx, query)
        if kind == "abc":
            return self.classify_products(ctx, query=query)
        if kind == "holds":
            return self.list_quality_holds(ctx, query)
        if kind == "recalls":
            return self.list_recalls(ctx, query)
        if kind == "shipments":
            return self.list_shipments(ctx, query)
        if kind == "exceptions":
            return {"items": self.db.query(
                """SELECT e.*, s.tracking_number, s.sales_order_id FROM wo_delivery_exceptions e JOIN wo_shipments s ON s.id=e.shipment_id WHERE e.org_id=? ORDER BY
                    e.id DESC LIMIT 200""", (ctx["org_id"],))}
        if kind == "serials":
            return {"items": self.db.query("""SELECT status, COUNT(*) AS total FROM wo_serials WHERE org_id=? GROUP BY status ORDER BY status""", (ctx["org_id"],))}
        if kind == "variance":
            return {"items": self.db.query(
                """SELECT c.id AS count_id, c.status, c.warehouse_id, COUNT(l.id) AS lines, SUM(COALESCE(l.counted_qty, l.expected_qty) - l.expected_qty) AS
                    variance_units, SUM(ABS(COALESCE(l.counted_qty, l.expected_qty) - l.expected_qty)) AS absolute_variance FROM wo_cycle_counts c JOIN wo_cycle_lines l
                    ON l.count_id=c.id WHERE c.org_id=? GROUP BY c.id ORDER BY c.id DESC LIMIT 200""",
                (ctx["org_id"],))}
        _error(404, "warehouse report not found")

    # ------------------------------------------------------------------
    # HTTP routing
    # ------------------------------------------------------------------
    def handle(self, *args, **kwargs):
        """Route one warehouse operations request.

        Supported calls include the application order method, path, query,
        body and context, plus context first and keyword forms.  A path
        outside this service returns None so the parent router can continue.
        """
        method = kwargs.get("method")
        path = kwargs.get("path")
        query = kwargs.get("query", {})
        body = kwargs.get("body", {})
        ctx = kwargs.get("ctx") or kwargs.get("context")
        positional = list(args)
        for value in positional:
            if isinstance(value, dict) and "org_id" in value and "user_id" in value:
                ctx = value
        strings = [value for value in positional if isinstance(value, str)]
        for value in strings:
            if value.startswith("/"):
                path = value
            elif value.upper() in ("GET", "POST", "PATCH", "PUT", "DELETE"):
                method = value.upper()
        dicts = [value for value in positional if isinstance(value, dict) and value is not ctx]
        if method and method.upper() in ("POST", "PATCH", "PUT"):
            if dicts:
                body = dicts[-1]
            if len(dicts) > 1:
                query = dicts[0]
        elif dicts:
            query = dicts[0]
            if len(dicts) > 1:
                body = dicts[1]
        if not path or not str(path).startswith("/api/warehouseops"):
            return None
        if not method:
            _error(405, "method is required")
        method = method.upper()
        path = str(path).split("?", 1)[0].rstrip("/") or "/api/warehouseops"
        if ctx is None:
            _error(401, "sign in required")
        if body is None:
            body = {}
        if not isinstance(body, dict):
            _error(422, "body must be a json object")
        if query is None:
            query = {}
        if not isinstance(query, dict):
            _error(422, "query must be an object")
        segments = [part for part in path.split("/") if part]
        # segments begins api, warehouseops
        rest = segments[2:]

        def ident(index):
            if index >= len(rest) or not rest[index].isdigit():
                _error(404, "warehouse route not found")
            return int(rest[index])

        if not rest or rest == ["dashboard"]:
            if method == "GET":
                return 200, self.dashboard(ctx, query)
        if rest == ["capacity"] and method == "GET":
            return 200, self.capacity_report(ctx, query)
        if rest == ["locations"] and method == "GET":
            return 200, self.locations(ctx, query)
        if len(rest) == 2 and rest[0] == "locations" and method == "GET":
            return 200, self.locations(ctx, dict(query, batch_id=ident(1)))
        if len(rest) == 2 and rest[0] == "reports" and method == "GET":
            return 200, self.report(ctx, rest[1], query)

        if rest and rest[0] == "zones":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_zones(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_zone(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.zone_detail(ctx, ident(1))
            if len(rest) == 2 and method == "PATCH":
                return 200, self.update_zone(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "capacity" and method == "GET":
                zone = self.zone_detail(ctx, ident(1))
                return 200, zone["capacity"]

        if rest and rest[0] == "bins":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_bins(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_bin(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.bin_detail(ctx, ident(1))
            if len(rest) == 2 and method == "PATCH":
                return 200, self.update_bin(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "stock" and method == "GET":
                return 200, {"items": self.bin_detail(ctx, ident(1))["stock"]}

        if rest and rest[0] == "putaway":
            if rest[1:] == ["rules"] and method == "GET":
                return 200, self.list_putaway_rules(ctx, query)
            if rest[1:] == ["rules"] and method == "POST":
                return 201, self.create_putaway_rule(ctx, body)
            if len(rest) == 3 and rest[1] == "rules" and method == "PATCH":
                return 200, self.update_putaway_rule(ctx, ident(2), body)
            if rest[1:] == ["suggest"] and method == "POST":
                return 200, self.suggest_putaway(ctx, body)
            if rest[1:] == ["tasks"] and method == "GET":
                return 200, self.list_putaway_tasks(ctx, query)
            if rest[1:] == ["tasks"] and method == "POST":
                return 201, self.create_putaway_task(ctx, body)
            if len(rest) == 4 and rest[1] == "tasks" and rest[3] == "complete" and method == "POST":
                return 200, self.complete_putaway_task(ctx, ident(2), body)
            if len(rest) == 4 and rest[1] == "tasks" and rest[3] == "cancel" and method == "POST":
                return 200, self.cancel_putaway_task(ctx, ident(2), body)

        if rest and rest[0] == "waves":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_waves(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_wave(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.wave_detail(ctx, ident(1))
            if len(rest) == 3 and rest[2] == "release" and method == "POST":
                return 200, self.release_wave(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "cancel" and method == "POST":
                return 200, self.cancel_wave(ctx, ident(1), body)

        if rest and rest[0] == "picking":
            if rest[1:] == ["tasks"] and method == "GET":
                return 200, self.list_pick_tasks(ctx, query)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "confirm" and method == "POST"):
                return 200, self.confirm_pick(ctx, ident(2), body)
            if rest[1:] == ["route"] and method == "GET":
                wave_id = self._query_int(query, "wave_id")
                if not wave_id:
                    _error(422, "wave_id is required")
                wave = self.wave_detail(ctx, wave_id)
                return 200, {"wave_id": wave_id, "route": wave["pick_tasks"], "allocations": wave["allocations"]}

        if rest and rest[0] == "packing":
            if rest[1:] == ["cartons"] and method == "GET":
                return 200, self.list_cartons(ctx, query)
            if rest[1:] == ["cartons"] and method == "POST":
                return 201, self.create_carton(ctx, body)
            if len(rest) == 3 and rest[1] == "cartons" and method == "GET":
                return 200, self.carton_detail(ctx, ident(2))
            if (len(rest) == 4 and rest[1] == "cartons" and rest[3] == "items" and method == "POST"):
                return 201, self.add_carton_item(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "cartons" and rest[3] == "close" and method == "POST"):
                return 200, self.close_carton(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "cartons" and rest[3] == "reopen" and method == "POST"):
                return 200, self.reopen_carton(ctx, ident(2), body)
        if rest and rest[0] == "cartons":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_cartons(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_carton(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.carton_detail(ctx, ident(1))

        if rest and rest[0] == "carriers":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_carriers(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_carrier(ctx, body)
            if len(rest) == 2 and method == "PATCH":
                return 200, self.update_carrier(ctx, ident(1), body)

        if rest and rest[0] == "shipments":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_shipments(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_shipment(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.shipment_detail(ctx, ident(1))
            if len(rest) == 3 and rest[2] == "dispatch" and method == "POST":
                return 200, self.dispatch_shipment(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "events" and method == "POST":
                return 201, self.add_tracking_event(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "exceptions" and method == "POST":
                return 201, self.create_delivery_exception(ctx, ident(1), body)
        if (rest and rest[0] == "exceptions" and len(rest) == 3 and rest[2] == "resolve" and method == "POST"):
            return 200, self.resolve_delivery_exception(ctx, ident(1), body)

        if rest and rest[0] == "serials":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_serials(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_serial(ctx, body)
            if rest[1:] == ["bulk"] and method == "POST":
                return 201, self.create_serials_bulk(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.serial_detail(ctx, ident(1))
            if len(rest) == 3 and rest[2] == "transition" and method == "POST":
                return 200, self.transition_serial(ctx, ident(1), body)

        if rest and rest[0] == "kits":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_kits(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_kit(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.kit_detail(ctx, ident(1))
            if len(rest) == 2 and method == "PATCH":
                return 200, self.update_kit(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "components" and method == "POST":
                return 201, self.add_kit_component(ctx, ident(1), body)
        if rest and rest[0] == "kitorders":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_kit_orders(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_kit_order(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.kit_order_detail(ctx, ident(1))
            if len(rest) == 3 and rest[2] == "complete" and method == "POST":
                return 200, self.complete_kit_order(ctx, ident(1), body)
            if len(rest) == 3 and rest[2] == "cancel" and method == "POST":
                return 200, self.cancel_kit_order(ctx, ident(1), body)

        if rest and rest[0] == "quality":
            if rest[1:] == ["holds"] and method == "GET":
                return 200, self.list_quality_holds(ctx, query)
            if rest[1:] == ["holds"] and method == "POST":
                return 201, self.create_quality_hold(ctx, body)
            if (len(rest) == 4 and rest[1] == "holds" and rest[3] == "release" and method == "POST"):
                return 200, self.release_quality_hold(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "holds" and rest[3] == "scrap" and method == "POST"):
                return 200, self.scrap_quality_hold(ctx, ident(2), body)
        if rest and rest[0] == "holds":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_quality_holds(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_quality_hold(ctx, body)

        if rest and rest[0] == "recalls":
            if len(rest) == 1 and method == "GET":
                return 200, self.list_recalls(ctx, query)
            if len(rest) == 1 and method == "POST":
                return 201, self.create_recall(ctx, body)
            if len(rest) == 2 and method == "GET":
                return 200, self.recall_detail(ctx, ident(1))
            if (len(rest) == 4 and rest[2] == "impacts" and method == "POST"):
                return 200, self.update_recall_impact(ctx, ident(1), ident(3), body)
            if (len(rest) == 5 and rest[2] == "impacts" and rest[4] in ("ack", "recover") and method == "POST"):
                if rest[4] == "ack":
                    body = dict(body, notification_status="acknowledged")
                return 200, self.update_recall_impact(ctx, ident(1), ident(3), body)
            if len(rest) == 3 and rest[2] == "close" and method == "POST":
                return 200, self.close_recall(ctx, ident(1), body)

        if rest and rest[0] == "cycle":
            if rest[1:] == ["classify"] and method in ("GET", "POST"):
                return 200, self.classify_products(ctx, query=query, body=body)
            if rest[1:] == ["plans"] and method == "GET":
                return 200, self.list_cycle_plans(ctx, query)
            if rest[1:] == ["plans"] and method == "POST":
                return 201, self.create_cycle_plan(ctx, body)
            if (len(rest) == 4 and rest[1] == "plans" and rest[3] == "generate" and method == "POST"):
                return 201, self.generate_cycle_count(ctx, ident(2), body)
            if rest[1:] == ["counts"] and method == "GET":
                return 200, self.list_cycle_counts(ctx, query)
            if rest[1:] == ["counts"] and method == "POST":
                return 201, self.create_cycle_count(ctx, body)
            if len(rest) == 3 and rest[1] == "counts" and method == "GET":
                return 200, self.cycle_count_detail(ctx, ident(2))
            if (len(rest) == 4 and rest[1] == "counts" and rest[3] == "submit" and method == "POST"):
                return 200, self.submit_cycle_count(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "counts" and rest[3] == "approve" and method == "POST"):
                return 200, self.approve_cycle_count(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "counts" and rest[3] == "recount" and method == "POST"):
                return 200, self.recount_cycle_count(ctx, ident(2), body)

        if rest and rest[0] == "replenishment":
            if rest[1:] == ["rules"] and method == "GET":
                return 200, self.list_replenishment_rules(ctx, query)
            if rest[1:] == ["rules"] and method == "POST":
                return 201, self.create_replenishment_rule(ctx, body)
            if rest[1:] == ["evaluate"] and method == "POST":
                return 200, self.evaluate_replenishment(ctx, body)
            if rest[1:] == ["tasks"] and method == "GET":
                return 200, self.list_replenishment_tasks(ctx, query)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "complete" and method == "POST"):
                return 200, self.complete_replenishment_task(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "cancel" and method == "POST"):
                return 200, self.cancel_replenishment_task(ctx, ident(2), body)

        if rest and rest[0] == "labour":
            if rest[1:] == ["tasks"] and method == "GET":
                return 200, self.list_labour_tasks(ctx, query)
            if rest[1:] == ["tasks"] and method == "POST":
                return 201, self.create_labour_task(ctx, body)
            if rest[1:] == ["productivity"] and method == "GET":
                return 200, self.labour_productivity(ctx, query)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "assign" and method == "POST"):
                return 200, self.assign_labour_task(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "start" and method == "POST"):
                return 200, self.start_labour_task(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "complete" and method == "POST"):
                return 200, self.complete_labour_task(ctx, ident(2), body)
            if (len(rest) == 4 and rest[1] == "tasks" and rest[3] == "cancel" and method == "POST"):
                return 200, self.cancel_labour_task(ctx, ident(2), body)

        _error(404, "warehouse route not found")


__all__ = ["SCHEMA", "WarehouseOpsService"]
