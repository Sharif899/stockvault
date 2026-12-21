"""Procurement workflows for StockVault.

The service is deliberately separate from the core application module. The parent application owns authentication and passes an organisation scoped context dictionary to handle. Every write in this module runs inside one
database transaction and writes an audit entry in that same transaction. Money is always integer cents. Quantities are whole units. """

import json
import secrets
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from math import ceil

# Import the exact core helpers when available. The fallback keeps this module
# importable if the core application imports it before defining its helpers;
# ProcurementService then binds the real helpers from the App instance module.
try:
    from .app import ApiError, ROLE_RANK, clean_date, clean_int, clean_text
except ImportError:  # pragma: no cover - exercised only during circular import
    ROLE_RANK = {"viewer": 1, "staff": 2, "manager": 3, "admin": 4, "owner": 5}
    clean_date = clean_text = None

    class ApiError(Exception):
        def __init__(self, status, message, code="error"):
            self.status, self.message, self.code = status, message, code

    def clean_int(value, field, minimum=None, maximum=10_000_000_000):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(422, field + " must be a whole number")
        if minimum is not None and value < minimum:
            raise ApiError(422, field + " is below the allowed minimum")
        if value > maximum:
            raise ApiError(422, field + " is too large")
        return value

SCHEMA = r""" CREATE TABLE IF NOT EXISTS procurement_approval_policies( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, name TEXT NOT NULL,
    threshold_cents INTEGER CHECK(threshold_cents IS NULL OR threshold_cents>=0), required_approvals INTEGER NOT NULL CHECK(required_approvals BETWEEN 1 AND 10), minimum_role TEXT NOT NULL DEFAULT 'manager'
        CHECK(minimum_role IN ('staff','manager','admin','owner')), requires_admin INTEGER NOT NULL DEFAULT 0 CHECK(requires_admin IN (0,1)), requires_owner INTEGER NOT NULL DEFAULT 0 CHECK(requires_owner IN (0,1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,name) ); CREATE TABLE IF NOT EXISTS procurement_requisitions( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), title TEXT NOT NULL, department TEXT NOT NULL DEFAULT '', justification TEXT NOT NULL DEFAULT '', priority TEXT NOT NULL DEFAULT 'normal'
        CHECK(priority IN ('low','normal','high','urgent')), status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','submitted','approved','rejected','sourcing','converted','cancelled')),
    requested_by INTEGER NOT NULL REFERENCES users(id), needed_date TEXT, estimated_total_cents INTEGER NOT NULL DEFAULT 0 CHECK(estimated_total_cents>=0),
    approval_policy_id INTEGER REFERENCES procurement_approval_policies(id), approval_round INTEGER NOT NULL DEFAULT 0 CHECK(approval_round>=0), required_approvals INTEGER NOT NULL DEFAULT 1 CHECK(required_approvals>=1),
    minimum_approval_role TEXT NOT NULL DEFAULT 'manager', requires_admin_approval INTEGER NOT NULL DEFAULT 0 CHECK(requires_admin_approval IN (0,1)),
    requires_owner_approval INTEGER NOT NULL DEFAULT 0 CHECK(requires_owner_approval IN (0,1)), submitted_at TEXT, approved_at TEXT, rejected_at TEXT, rejection_reason TEXT NOT NULL DEFAULT '', converted_rfq_id INTEGER,
    converted_purchase_order_id INTEGER, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS procurement_requisition_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    requisition_id INTEGER NOT NULL REFERENCES procurement_requisitions(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK(qty>0),
    estimated_unit_cost_cents INTEGER NOT NULL CHECK(estimated_unit_cost_cents>=0), line_total_cents INTEGER NOT NULL CHECK(line_total_cents>=0), note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,requisition_id,product_id) ); CREATE TABLE IF NOT EXISTS procurement_requisition_approvals( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, requisition_id INTEGER NOT NULL REFERENCES procurement_requisitions(id) ON DELETE CASCADE, approval_round INTEGER NOT NULL CHECK(approval_round>0),
    approver_id INTEGER NOT NULL REFERENCES users(id), approver_role TEXT NOT NULL, decision TEXT NOT NULL CHECK(decision IN ('approved','rejected')), comment TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,requisition_id,approval_round,approver_id) ); CREATE TABLE IF NOT EXISTS procurement_rfqs( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, requisition_id INTEGER REFERENCES procurement_requisitions(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','open','awarded','cancelled','closed')), issue_date TEXT, due_date TEXT, notes TEXT NOT NULL DEFAULT '', awarded_quote_id INTEGER,
    awarded_supplier_id INTEGER REFERENCES suppliers(id), awarded_purchase_order_id INTEGER REFERENCES purchase_orders(id), award_reason TEXT NOT NULL DEFAULT '',
    award_score_bps INTEGER CHECK(award_score_bps IS NULL OR award_score_bps>=0), awarded_by INTEGER REFERENCES users(id), awarded_at TEXT, created_by INTEGER NOT NULL REFERENCES users(id),
    version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE TABLE IF NOT EXISTS procurement_rfq_lines( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, rfq_id INTEGER NOT NULL REFERENCES procurement_rfqs(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id),
    qty INTEGER NOT NULL CHECK(qty>0), target_unit_cost_cents INTEGER NOT NULL DEFAULT 0 CHECK(target_unit_cost_cents>=0), note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(org_id,rfq_id,product_id) ); CREATE TABLE IF NOT EXISTS procurement_rfq_suppliers( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    rfq_id INTEGER NOT NULL REFERENCES procurement_rfqs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), status TEXT NOT NULL DEFAULT 'invited'
        CHECK(status IN ('invited','quoted','declined','awarded','not_awarded')), invited_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,rfq_id,supplier_id) );
CREATE TABLE IF NOT EXISTS procurement_supplier_quotes( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, rfq_id INTEGER NOT NULL REFERENCES procurement_rfqs(id) ON DELETE CASCADE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id), status TEXT NOT NULL DEFAULT 'submitted' CHECK(status IN ('submitted','withdrawn','accepted','rejected')), quoted_date TEXT NOT NULL, valid_until TEXT NOT NULL,
    lead_time_days INTEGER NOT NULL DEFAULT 0 CHECK(lead_time_days BETWEEN 0 AND 3650), goods_subtotal_cents INTEGER NOT NULL DEFAULT 0 CHECK(goods_subtotal_cents>=0),
    freight_cents INTEGER NOT NULL DEFAULT 0 CHECK(freight_cents>=0), tax_bps INTEGER NOT NULL DEFAULT 0 CHECK(tax_bps BETWEEN 0 AND 10000), tax_cents INTEGER NOT NULL DEFAULT 0 CHECK(tax_cents>=0),
    total_cents INTEGER NOT NULL DEFAULT 0 CHECK(total_cents>=0), payment_terms_days INTEGER NOT NULL DEFAULT 0 CHECK(payment_terms_days BETWEEN 0 AND 3650), notes TEXT NOT NULL DEFAULT '',
    submitted_by INTEGER NOT NULL REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(org_id,rfq_id,supplier_id) ); CREATE TABLE IF NOT EXISTS procurement_supplier_quote_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    quote_id INTEGER NOT NULL REFERENCES procurement_supplier_quotes(id) ON DELETE CASCADE, rfq_line_id INTEGER NOT NULL REFERENCES procurement_rfq_lines(id), product_id INTEGER NOT NULL REFERENCES products(id),
    qty INTEGER NOT NULL CHECK(qty>0), unit_cost_cents INTEGER NOT NULL CHECK(unit_cost_cents>=0), line_total_cents INTEGER NOT NULL CHECK(line_total_cents>=0),
    minimum_qty INTEGER NOT NULL DEFAULT 1 CHECK(minimum_qty>0), note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,quote_id,rfq_line_id) );
CREATE TABLE IF NOT EXISTS procurement_supplier_contracts( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    title TEXT NOT NULL, reference TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','expired','terminated')), starts_on TEXT NOT NULL, ends_on TEXT NOT NULL,
    auto_renew INTEGER NOT NULL DEFAULT 0 CHECK(auto_renew IN (0,1)), notice_days INTEGER NOT NULL DEFAULT 30 CHECK(notice_days BETWEEN 0 AND 3650),
    payment_terms_days INTEGER NOT NULL DEFAULT 30 CHECK(payment_terms_days BETWEEN 0 AND 3650), rebate_bps INTEGER NOT NULL DEFAULT 0 CHECK(rebate_bps BETWEEN 0 AND 10000), currency TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '', renewed_from_id INTEGER REFERENCES procurement_supplier_contracts(id), created_by INTEGER NOT NULL REFERENCES users(id), activated_by INTEGER REFERENCES users(id),
    terminated_by INTEGER REFERENCES users(id), termination_reason TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, CHECK(ends_on>=starts_on), UNIQUE(org_id,supplier_id,reference) ); CREATE TABLE IF NOT EXISTS procurement_price_lists( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), contract_id INTEGER REFERENCES procurement_supplier_contracts(id), name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','suspended','expired')), effective_from TEXT NOT NULL, effective_to TEXT, currency TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL REFERENCES users(id), activated_by INTEGER REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, CHECK(effective_to IS NULL OR effective_to>=effective_from) ); CREATE TABLE IF NOT EXISTS procurement_price_list_lines( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, price_list_id INTEGER NOT NULL REFERENCES procurement_price_lists(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id),
    unit_cost_cents INTEGER NOT NULL CHECK(unit_cost_cents>=0), minimum_qty INTEGER NOT NULL DEFAULT 1 CHECK(minimum_qty>0), lead_time_days INTEGER NOT NULL DEFAULT 0 CHECK(lead_time_days BETWEEN 0 AND 3650),
    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,price_list_id,product_id,minimum_qty) ); CREATE TABLE IF NOT EXISTS procurement_contract_alerts(
    id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, contract_id INTEGER NOT NULL REFERENCES procurement_supplier_contracts(id) ON DELETE CASCADE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id), threshold_days INTEGER NOT NULL, days_remaining INTEGER NOT NULL, severity TEXT NOT NULL CHECK(severity IN ('low','medium','high','critical','expired')),
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','acknowledged','resolved')), alert_date TEXT NOT NULL, acknowledged_by INTEGER REFERENCES users(id), acknowledged_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,contract_id,threshold_days) ); CREATE TABLE IF NOT EXISTS procurement_purchase_order_links( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    contract_id INTEGER REFERENCES procurement_supplier_contracts(id), source_type TEXT NOT NULL, source_id INTEGER, freight_cents INTEGER NOT NULL DEFAULT 0 CHECK(freight_cents>=0),
    tax_bps INTEGER CHECK(tax_bps IS NULL OR tax_bps BETWEEN 0 AND 10000), created_by INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,purchase_order_id) );
CREATE TABLE IF NOT EXISTS procurement_purchase_plans( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'generated' CHECK(status IN ('generated','approved','partly_converted','converted','cancelled')), as_of_date TEXT NOT NULL,
    horizon_days INTEGER NOT NULL CHECK(horizon_days BETWEEN 1 AND 3650), lead_time_days INTEGER NOT NULL CHECK(lead_time_days BETWEEN 0 AND 3650), safety_days INTEGER NOT NULL CHECK(safety_days BETWEEN 0 AND 3650),
    demand_window_days INTEGER NOT NULL CHECK(demand_window_days BETWEEN 1 AND 3650), estimated_total_cents INTEGER NOT NULL DEFAULT 0 CHECK(estimated_total_cents>=0), converted_requisition_id INTEGER,
    created_by INTEGER NOT NULL REFERENCES users(id), approved_by INTEGER REFERENCES users(id), approved_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE TABLE IF NOT EXISTS procurement_purchase_plan_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    plan_id INTEGER NOT NULL REFERENCES procurement_purchase_plans(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id), supplier_id INTEGER REFERENCES suppliers(id),
    on_hand INTEGER NOT NULL DEFAULT 0, reserved INTEGER NOT NULL DEFAULT 0, available INTEGER NOT NULL DEFAULT 0, reorder_level INTEGER NOT NULL DEFAULT 0, demand_qty INTEGER NOT NULL DEFAULT 0,
    forecast_qty INTEGER NOT NULL DEFAULT 0, incoming_qty INTEGER NOT NULL DEFAULT 0, target_stock INTEGER NOT NULL DEFAULT 0, projected_stock INTEGER NOT NULL DEFAULT 0,
    suggested_qty INTEGER NOT NULL DEFAULT 0 CHECK(suggested_qty>=0), estimated_unit_cost_cents INTEGER NOT NULL DEFAULT 0 CHECK(estimated_unit_cost_cents>=0),
    estimated_total_cents INTEGER NOT NULL DEFAULT 0 CHECK(estimated_total_cents>=0), price_source TEXT NOT NULL DEFAULT 'product_cost', reason_codes TEXT NOT NULL DEFAULT '',
    converted_purchase_order_id INTEGER REFERENCES purchase_orders(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,plan_id,product_id) ); CREATE TABLE IF NOT EXISTS procurement_goods_receipts(
    id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, purchase_order_id INTEGER REFERENCES purchase_orders(id), supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), status TEXT NOT NULL DEFAULT 'awaiting_inspection' CHECK(status IN ('awaiting_inspection','partly_inspected','quarantined','partly_accepted',
                          'accepted','rejected','closed','cancelled')), received_date TEXT NOT NULL, delivery_note TEXT NOT NULL DEFAULT '', carrier TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL REFERENCES users(id), completed_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP );
CREATE TABLE IF NOT EXISTS procurement_goods_receipt_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    receipt_id INTEGER NOT NULL REFERENCES procurement_goods_receipts(id) ON DELETE CASCADE, purchase_line_id INTEGER REFERENCES purchase_lines(id), product_id INTEGER NOT NULL REFERENCES products(id),
    qty_received INTEGER NOT NULL CHECK(qty_received>0), qty_accepted INTEGER NOT NULL DEFAULT 0 CHECK(qty_accepted>=0), qty_rejected INTEGER NOT NULL DEFAULT 0 CHECK(qty_rejected>=0),
    qty_quarantined INTEGER NOT NULL DEFAULT 0 CHECK(qty_quarantined>=0), qty_returned INTEGER NOT NULL DEFAULT 0 CHECK(qty_returned>=0), unit_cost_cents INTEGER NOT NULL CHECK(unit_cost_cents>=0),
    weight_grams_per_unit INTEGER NOT NULL DEFAULT 0 CHECK(weight_grams_per_unit>=0), lot TEXT NOT NULL DEFAULT '', expiry_date TEXT, batch_id INTEGER REFERENCES batches(id), note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, CHECK(qty_accepted+qty_rejected+qty_quarantined+qty_returned<=qty_received) );
CREATE TABLE IF NOT EXISTS procurement_inspections( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    receipt_id INTEGER NOT NULL REFERENCES procurement_goods_receipts(id) ON DELETE CASCADE, receipt_line_id INTEGER NOT NULL REFERENCES procurement_goods_receipt_lines(id) ON DELETE CASCADE,
    inspector_id INTEGER NOT NULL REFERENCES users(id), action TEXT NOT NULL CHECK(action IN ('inspect','release_accept','release_reject')), accept_qty INTEGER NOT NULL DEFAULT 0 CHECK(accept_qty>=0),
    reject_qty INTEGER NOT NULL DEFAULT 0 CHECK(reject_qty>=0), quarantine_qty INTEGER NOT NULL DEFAULT 0 CHECK(quarantine_qty>=0), sampled_qty INTEGER NOT NULL DEFAULT 0 CHECK(sampled_qty>=0),
    defect_qty INTEGER NOT NULL DEFAULT 0 CHECK(defect_qty>=0), defect_code TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', inspected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(defect_qty<=sampled_qty OR sampled_qty=0) ); CREATE TABLE IF NOT EXISTS procurement_landed_costs( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    goods_receipt_id INTEGER REFERENCES procurement_goods_receipts(id), purchase_order_id INTEGER REFERENCES purchase_orders(id), supplier_id INTEGER REFERENCES suppliers(id), title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'freight' CHECK(category IN ('freight','duty','insurance','handling','other')), allocation_basis TEXT NOT NULL CHECK(allocation_basis IN ('value','weight','quantity')),
    total_cents INTEGER NOT NULL CHECK(total_cents>0), reference TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'allocated' CHECK(status IN ('allocated','applied','void')),
    created_by INTEGER NOT NULL REFERENCES users(id), applied_by INTEGER REFERENCES users(id), applied_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE TABLE IF NOT EXISTS procurement_landed_cost_lines( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    landed_cost_id INTEGER NOT NULL REFERENCES procurement_landed_costs(id) ON DELETE CASCADE, receipt_line_id INTEGER NOT NULL REFERENCES procurement_goods_receipt_lines(id),
    product_id INTEGER NOT NULL REFERENCES products(id), batch_id INTEGER REFERENCES batches(id), qty INTEGER NOT NULL CHECK(qty>0), basis_amount INTEGER NOT NULL CHECK(basis_amount>=0),
    allocated_cents INTEGER NOT NULL CHECK(allocated_cents>=0), landed_unit_cost_cents INTEGER NOT NULL CHECK(landed_unit_cost_cents>=0), batch_cost_updated INTEGER NOT NULL DEFAULT 0 CHECK(batch_cost_updated IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,landed_cost_id,receipt_line_id) ); CREATE TABLE IF NOT EXISTS procurement_supplier_returns( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    purchase_order_id INTEGER REFERENCES purchase_orders(id), goods_receipt_id INTEGER REFERENCES procurement_goods_receipts(id), status TEXT NOT NULL DEFAULT 'draft'
        CHECK(status IN ('draft','approved','shipped','cancelled')), reason TEXT NOT NULL, goods_total_cents INTEGER NOT NULL DEFAULT 0 CHECK(goods_total_cents>=0),
    tax_bps INTEGER NOT NULL DEFAULT 0 CHECK(tax_bps BETWEEN 0 AND 10000), tax_cents INTEGER NOT NULL DEFAULT 0 CHECK(tax_cents>=0), total_cents INTEGER NOT NULL DEFAULT 0 CHECK(total_cents>=0), debit_note_id INTEGER,
    created_by INTEGER NOT NULL REFERENCES users(id), approved_by INTEGER REFERENCES users(id), approved_at TEXT, shipped_by INTEGER REFERENCES users(id), shipped_at TEXT, version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE TABLE IF NOT EXISTS procurement_supplier_return_lines( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, return_id INTEGER NOT NULL REFERENCES procurement_supplier_returns(id) ON DELETE CASCADE, product_id INTEGER NOT NULL REFERENCES products(id),
    batch_id INTEGER REFERENCES batches(id), receipt_line_id INTEGER REFERENCES procurement_goods_receipt_lines(id), source_type TEXT NOT NULL DEFAULT 'stock' CHECK(source_type IN ('stock','quarantine')),
    qty INTEGER NOT NULL CHECK(qty>0), unit_cost_cents INTEGER NOT NULL CHECK(unit_cost_cents>=0), line_total_cents INTEGER NOT NULL CHECK(line_total_cents>=0), reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE TABLE IF NOT EXISTS procurement_debit_notes( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id), return_id INTEGER REFERENCES procurement_supplier_returns(id), purchase_order_id INTEGER REFERENCES purchase_orders(id), reference TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'issued' CHECK(status IN ('issued','settled','void')), goods_cents INTEGER NOT NULL CHECK(goods_cents>=0), tax_cents INTEGER NOT NULL DEFAULT 0 CHECK(tax_cents>=0),
    total_cents INTEGER NOT NULL CHECK(total_cents>=0), issued_date TEXT NOT NULL, due_date TEXT, settlement_reference TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL REFERENCES users(id), settled_by INTEGER REFERENCES users(id), settled_at TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,reference) ); CREATE TABLE IF NOT EXISTS procurement_supplier_bills( id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id), reference TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received' CHECK(status IN ('received','matched','exception','approved_for_payment','void')), bill_date TEXT NOT NULL, due_date TEXT,
    goods_subtotal_cents INTEGER NOT NULL DEFAULT 0 CHECK(goods_subtotal_cents>=0), freight_cents INTEGER NOT NULL DEFAULT 0 CHECK(freight_cents>=0), tax_cents INTEGER NOT NULL DEFAULT 0 CHECK(tax_cents>=0),
    total_cents INTEGER NOT NULL DEFAULT 0 CHECK(total_cents>=0), notes TEXT NOT NULL DEFAULT '', created_by INTEGER NOT NULL REFERENCES users(id), version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,supplier_id,reference) ); CREATE TABLE IF NOT EXISTS procurement_supplier_bill_lines(
    id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, bill_id INTEGER NOT NULL REFERENCES procurement_supplier_bills(id) ON DELETE CASCADE,
    purchase_line_id INTEGER NOT NULL REFERENCES purchase_lines(id), product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK(qty>0), unit_cost_cents INTEGER NOT NULL CHECK(unit_cost_cents>=0),
    line_total_cents INTEGER NOT NULL CHECK(line_total_cents>=0), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,bill_id,purchase_line_id) ); CREATE TABLE IF NOT EXISTS procurement_three_way_matches(
    id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    bill_id INTEGER NOT NULL REFERENCES procurement_supplier_bills(id), status TEXT NOT NULL CHECK(status IN ('matched','exception','approved_override')), purchase_order_total_cents INTEGER NOT NULL DEFAULT 0,
    receipt_value_cents INTEGER NOT NULL DEFAULT 0, bill_total_cents INTEGER NOT NULL DEFAULT 0, expected_total_cents INTEGER NOT NULL DEFAULT 0, variance_cents INTEGER NOT NULL DEFAULT 0,
    debit_notes_cents INTEGER NOT NULL DEFAULT 0 CHECK(debit_notes_cents>=0), net_payable_cents INTEGER NOT NULL DEFAULT 0, tolerance_cents INTEGER NOT NULL DEFAULT 0 CHECK(tolerance_cents>=0),
    tolerance_bps INTEGER NOT NULL DEFAULT 0 CHECK(tolerance_bps BETWEEN 0 AND 10000), notes TEXT NOT NULL DEFAULT '', matched_by INTEGER NOT NULL REFERENCES users(id), override_by INTEGER REFERENCES users(id),
    override_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE TABLE IF NOT EXISTS procurement_three_way_match_lines(
    id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, match_id INTEGER NOT NULL REFERENCES procurement_three_way_matches(id) ON DELETE CASCADE,
    purchase_line_id INTEGER NOT NULL REFERENCES purchase_lines(id), product_id INTEGER NOT NULL REFERENCES products(id), ordered_qty INTEGER NOT NULL DEFAULT 0, accepted_qty INTEGER NOT NULL DEFAULT 0,
    billed_qty INTEGER NOT NULL DEFAULT 0, purchase_unit_cost_cents INTEGER NOT NULL DEFAULT 0, bill_unit_cost_cents INTEGER NOT NULL DEFAULT 0, price_variance_cents INTEGER NOT NULL DEFAULT 0,
    quantity_variance INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(org_id,match_id,purchase_line_id) );
CREATE TABLE IF NOT EXISTS procurement_supplier_scorecards( id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), period_from TEXT,
    period_to TEXT, overall_score_bps INTEGER CHECK(overall_score_bps IS NULL OR overall_score_bps BETWEEN 0 AND 10000), metrics_json TEXT NOT NULL DEFAULT '{}', created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP ); CREATE INDEX IF NOT EXISTS idx_proc_req_org_status ON procurement_requisitions(org_id,status,needed_date);
CREATE INDEX IF NOT EXISTS idx_proc_rfq_org_status ON procurement_rfqs(org_id,status,due_date); CREATE INDEX IF NOT EXISTS idx_proc_quote_rfq ON procurement_supplier_quotes(org_id,rfq_id,status,total_cents);
CREATE INDEX IF NOT EXISTS idx_proc_contract_org_status ON procurement_supplier_contracts(org_id,status,ends_on);
CREATE INDEX IF NOT EXISTS idx_proc_price_lookup ON procurement_price_lists(org_id,supplier_id,status,effective_from,effective_to);
CREATE INDEX IF NOT EXISTS idx_proc_price_line_product ON procurement_price_list_lines(org_id,product_id,minimum_qty);
CREATE INDEX IF NOT EXISTS idx_proc_plan_org_status ON procurement_purchase_plans(org_id,status,warehouse_id);
CREATE INDEX IF NOT EXISTS idx_proc_receipt_org_status ON procurement_goods_receipts(org_id,status,received_date); CREATE INDEX IF NOT EXISTS idx_proc_receipt_po ON procurement_goods_receipts(org_id,purchase_order_id);
CREATE INDEX IF NOT EXISTS idx_proc_return_org_status ON procurement_supplier_returns(org_id,status,supplier_id); CREATE INDEX IF NOT EXISTS idx_proc_debit_org_status ON procurement_debit_notes(org_id,status,due_date);
CREATE INDEX IF NOT EXISTS idx_proc_bill_org_status ON procurement_supplier_bills(org_id,status,due_date); CREATE INDEX IF NOT EXISTS idx_proc_match_bill ON procurement_three_way_matches(org_id,bill_id,id);
CREATE INDEX IF NOT EXISTS idx_proc_alert_org_status ON procurement_contract_alerts(org_id,status,severity); CREATE INDEX IF NOT EXISTS idx_proc_score_supplier ON procurement_supplier_scorecards(org_id,supplier_id,id);
"""

def _today():
    return date.today()

def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

def _parse_day(value, field, required=False):
    text = clean_date(value, field, required=required)
    return date.fromisoformat(text) if text else None

def _bps_amount(amount, bps):
    return (int(amount) * int(bps) + 5000) // 10000

def _rate_bps(numerator, denominator):
    if not denominator:
        return None
    return (int(numerator) * 10000 + int(denominator) // 2) // int(denominator)

def allocate_cents(total_cents, basis_amounts):
    """Split cents by basis using the largest remainder method.

    The returned values always sum exactly to total_cents. Ties are resolved by original line order so repeated allocation is deterministic. """
    total_cents = clean_int(total_cents, "total_cents", 0)
    bases = [clean_int(value, "basis_amount", 0) for value in basis_amounts]
    if not bases:
        raise ApiError(422, "allocation lines are required")
    basis_total = sum(bases)
    if basis_total <= 0:
        raise ApiError(422, "allocation basis must be greater than zero")
    shares = []
    remainders = []
    for index, basis in enumerate(bases):
        exact_numerator = total_cents * basis
        shares.append(exact_numerator // basis_total)
        remainders.append((exact_numerator % basis_total, index))
    leftover = total_cents - sum(shares)
    for _remainder, index in sorted(remainders, reverse=True)[:leftover]:
        shares[index] += 1
    return shares

class ProcurementService:
    """Organisation scoped procurement service.

    Routes all live below /api/procurement. handle returns None for any other path so the parent application can continue its own routing. """

    def __init__(self, app):
        self.app = app
        self.db = app.db
        module = sys.modules.get(type(app).__module__)
        if module is not None:
            for name in ("ApiError", "clean_text", "clean_int", "clean_date", "ROLE_RANK"):
                if hasattr(module, name):
                    globals()[name] = getattr(module, name)

    # ==================================================================
    # Small shared helpers
    # ==================================================================
    def _require(self, ctx, role="viewer", scope="read"):
        self.app.require(ctx, role, scope)

    @staticmethod
    def _query_value(query, key, default=None):
        if not isinstance(query, dict):
            return default
        value = query.get(key, default)
        if isinstance(value, (list, tuple)):
            return value[0] if value else default
        return value

    def _page(self, query):
        raw_limit = self._query_value(query, "limit", "50")
        raw_offset = self._query_value(query, "offset", "0")
        try:
            limit = min(max(int(raw_limit), 1), 200)
            offset = max(int(raw_offset), 0)
        except (TypeError, ValueError):
            raise ApiError(422, "limit and offset must be numbers")
        return limit, offset

    def _list_result(self, ctx, query, select_sql, params, filters=None, search_columns=None, order_by="id DESC"):
        """Run an org scoped list query with whitelisted filters only."""
        self._require(ctx, "viewer", "read")
        limit, offset = self._page(query)
        where = []
        values = list(params)
        for parameter, column in (filters or {}).items():
            value = self._query_value(query, parameter)
            if value is not None and str(value) != "":
                where.append(column + "=?")
                values.append(value)
        search = str(self._query_value(query, "q", "") or "").strip()
        if search and search_columns:
            where.append("(" + " OR ".join(column + " LIKE ?" for column in search_columns) + ")")
            values.extend(["%" + search + "%"] * len(search_columns))
        suffix = (" AND " + " AND ".join(where)) if where else ""
        total = self.db.one( "SELECT COUNT(*) AS c FROM (" + select_sql + suffix + ")", values, )["c"]
        rows = self.db.query( select_sql + suffix + " ORDER BY " + order_by + " LIMIT ? OFFSET ?", values + [limit, offset], )
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    LIST_SPECS = { "approval_policies": ("SELECT * FROM procurement_approval_policies WHERE org_id=?", {"active": "active"}, ["name"], "threshold_cents IS NULL,threshold_cents,id"),
        "requisitions": ("SELECT r.*,w.name AS warehouse_name,u.name AS requested_by_name FROM procurement_requisitions r "
            "JOIN warehouses w ON w.id=r.warehouse_id AND w.org_id=r.org_id JOIN users u ON u.id=r.requested_by WHERE r.org_id=?",
            {"status": "r.status", "warehouse_id": "r.warehouse_id", "requested_by": "r.requested_by", "priority": "r.priority"}, ["r.title", "r.department"], "r.id DESC"),
        "rfqs": ("SELECT r.*,w.name AS warehouse_name,s.name AS awarded_supplier_name FROM procurement_rfqs r " "JOIN warehouses w ON w.id=r.warehouse_id AND w.org_id=r.org_id "
            "LEFT JOIN suppliers s ON s.id=r.awarded_supplier_id AND s.org_id=r.org_id WHERE r.org_id=?",
            {"status": "r.status", "warehouse_id": "r.warehouse_id", "requisition_id": "r.requisition_id"}, ["r.title"], "r.id DESC"),
        "contracts": ("SELECT c.*,s.name AS supplier_name FROM procurement_supplier_contracts c " "JOIN suppliers s ON s.id=c.supplier_id AND s.org_id=c.org_id WHERE c.org_id=?",
            {"status": "c.status", "supplier_id": "c.supplier_id"}, ["c.title", "c.reference", "s.name"], "c.ends_on,c.id"),
        "price_lists": ("SELECT p.*,s.name AS supplier_name,c.reference AS contract_reference FROM procurement_price_lists p " "JOIN suppliers s ON s.id=p.supplier_id AND s.org_id=p.org_id "
            "LEFT JOIN procurement_supplier_contracts c ON c.id=p.contract_id AND c.org_id=p.org_id WHERE p.org_id=?", {"status": "p.status", "supplier_id": "p.supplier_id", "contract_id": "p.contract_id"},
            ["p.name", "s.name"], "p.effective_from DESC,p.id DESC"), "contract_alerts": ("SELECT a.*,c.title AS contract_title,c.reference AS contract_reference,c.ends_on,s.name AS supplier_name "
            "FROM procurement_contract_alerts a JOIN procurement_supplier_contracts c ON c.id=a.contract_id AND c.org_id=a.org_id " "JOIN suppliers s ON s.id=a.supplier_id AND s.org_id=a.org_id WHERE a.org_id=?",
            {"status": "a.status", "severity": "a.severity", "supplier_id": "a.supplier_id", "contract_id": "a.contract_id"}, ["c.title", "c.reference", "s.name"], "a.days_remaining,a.id"),
        "plans": ("SELECT p.*,w.name AS warehouse_name FROM procurement_purchase_plans p " "JOIN warehouses w ON w.id=p.warehouse_id AND w.org_id=p.org_id WHERE p.org_id=?",
            {"status": "p.status", "warehouse_id": "p.warehouse_id"}, ["p.title"], "p.id DESC"), "goods_receipts": ("SELECT r.*,s.name AS supplier_name,w.name AS warehouse_name FROM procurement_goods_receipts r "
            "JOIN suppliers s ON s.id=r.supplier_id AND s.org_id=r.org_id " "JOIN warehouses w ON w.id=r.warehouse_id AND w.org_id=r.org_id WHERE r.org_id=?",
            {"status": "r.status", "supplier_id": "r.supplier_id", "warehouse_id": "r.warehouse_id", "purchase_order_id": "r.purchase_order_id"}, ["r.delivery_note", "s.name"], "r.id DESC"),
        "landed_costs": ("SELECT l.*,s.name AS supplier_name FROM procurement_landed_costs l " "LEFT JOIN suppliers s ON s.id=l.supplier_id AND s.org_id=l.org_id WHERE l.org_id=?",
            {"status": "l.status", "category": "l.category", "goods_receipt_id": "l.goods_receipt_id", "purchase_order_id": "l.purchase_order_id", "supplier_id": "l.supplier_id"},
            ["l.title", "l.reference"], "l.id DESC"), "supplier_returns": ("SELECT r.*,s.name AS supplier_name,w.name AS warehouse_name FROM procurement_supplier_returns r "
            "JOIN suppliers s ON s.id=r.supplier_id AND s.org_id=r.org_id " "JOIN warehouses w ON w.id=r.warehouse_id AND w.org_id=r.org_id WHERE r.org_id=?",
            {"status": "r.status", "supplier_id": "r.supplier_id", "warehouse_id": "r.warehouse_id", "purchase_order_id": "r.purchase_order_id"}, ["r.reason", "s.name"], "r.id DESC"),
        "debit_notes": ("SELECT d.*,s.name AS supplier_name FROM procurement_debit_notes d " "JOIN suppliers s ON s.id=d.supplier_id AND s.org_id=d.org_id WHERE d.org_id=?",
            {"status": "d.status", "supplier_id": "d.supplier_id", "purchase_order_id": "d.purchase_order_id"}, ["d.reference", "s.name"], "d.id DESC"),
        "supplier_bills": ("SELECT b.*,s.name AS supplier_name FROM procurement_supplier_bills b " "JOIN suppliers s ON s.id=b.supplier_id AND s.org_id=b.org_id WHERE b.org_id=?",
            {"status": "b.status", "supplier_id": "b.supplier_id", "purchase_order_id": "b.purchase_order_id"}, ["b.reference", "s.name"], "b.id DESC"),
        "three_way_matches": ("SELECT m.*,b.reference AS bill_reference,s.name AS supplier_name FROM procurement_three_way_matches m " "JOIN procurement_supplier_bills b ON b.id=m.bill_id AND b.org_id=m.org_id "
            "JOIN suppliers s ON s.id=b.supplier_id AND s.org_id=b.org_id WHERE m.org_id=?", {"status": "m.status", "bill_id": "m.bill_id", "purchase_order_id": "m.purchase_order_id"},
            ["b.reference", "s.name"], "m.id DESC"), }

    def _list_resource(self, ctx, resource, query):
        sql, filters, search, order = self.LIST_SPECS[resource]
        return self._list_result(ctx, query, sql, [ctx["org_id"]], filters=filters, search_columns=search, order_by=order)

    @staticmethod
    def _body(body):
        if body is None:
            return {}
        if not isinstance(body, dict):
            raise ApiError(422, "body must be an object")
        return body

    @staticmethod
    def _lines(body, field="lines", maximum=200):
        lines = body.get(field)
        if not isinstance(lines, list) or not lines or len(lines) > maximum:
            raise ApiError(422, field + " are required")
        if any(not isinstance(line, dict) for line in lines):
            raise ApiError(422, field + " must contain objects")
        return lines

    @staticmethod
    def _optional_id(body, field):
        value = body.get(field)
        if value is None or value == "":
            return None
        return clean_int(value, field, 1)

    @staticmethod
    def _optional_text(body, field, maximum=500):
        return clean_text(body.get(field) or "", field, required=False, max_len=maximum)

    @staticmethod
    def _choice(body, field, choices, default=None):
        value = body.get(field, default)
        value = clean_text(value, field, max_len=60)
        if value not in choices:
            raise ApiError(422, field + " is not valid")
        return value

    @staticmethod
    def _flag(body, field, default=False):
        value = body.get(field, default)
        if not isinstance(value, bool):
            raise ApiError(422, field + " must be true or false")
        return value

    def _row(self, table, org_id, row_id, label="record"):
        row = self.db.one( "SELECT * FROM %s WHERE org_id=? AND id=?" % table, (org_id, row_id), )
        if not row:
            raise ApiError(404, label + " not found")
        return row

    @staticmethod
    def _row_conn(conn, table, org_id, row_id, label="record"):
        row = conn.execute( "SELECT * FROM %s WHERE org_id=? AND id=?" % table, (org_id, row_id), ).fetchone()
        if not row:
            raise ApiError(404, label + " not found")
        return dict(row)

    @staticmethod
    def _insert(conn, table, values, ignore=False):
        """Insert one row from a column mapping and return its id."""
        columns = list(values)
        verb = "INSERT OR IGNORE" if ignore else "INSERT"
        sql = "%s INTO %s(%s) VALUES(%s)" % (verb, table, ",".join(columns), ",".join("?" for _ in columns))
        return conn.execute(sql, list(values.values())).lastrowid

    def _insert_lines(self, conn, table, org_id, parent_column, parent_id, lines):
        for line in lines:
            self._insert(conn, table, {"org_id": org_id, parent_column: parent_id, **line})

    def _detail_row(self, ctx, sql, row_id, label):
        self._require(ctx, "viewer", "read")
        row = self.db.one(sql, (ctx["org_id"], row_id))
        if not row: raise ApiError(404, label + " not found")
        return row

    def _grouped_qty(self, sql, params):
        return {row["product_id"]: int(row["qty"] or 0) for row in self.db.query(sql, params)}

    def _purchase_line_conn(self, conn, org_id, purchase_order_id, purchase_line_id, product_id):
        if purchase_line_id:
            row = conn.execute("SELECT * FROM purchase_lines WHERE org_id=? AND purchase_order_id=? AND id=?", (org_id, purchase_order_id, purchase_line_id)).fetchone()
        elif product_id:
            row = conn.execute("SELECT * FROM purchase_lines WHERE org_id=? AND purchase_order_id=? AND product_id=?", (org_id, purchase_order_id, product_id)).fetchone()
        else:
            raise ApiError(422, "purchase_line_id or product_id is required")
        if not row: raise ApiError(404, "purchase line not found")
        return dict(row)

    def _active_row_conn(self, conn, table, org_id, row_id, label):
        row = self._row_conn(conn, table, org_id, row_id, label)
        if row.get("active") == 0:
            raise ApiError(409, label + " is inactive")
        return row

    def _audit(self, conn, ctx, action, entity, entity_id, details=None):
        return self.app.audit( conn, ctx["org_id"], ctx["user_id"], action, entity, entity_id, details or {}, )

    @staticmethod
    def _org_tax_bps(conn, org_id):
        row = conn.execute("SELECT tax_bps FROM orgs WHERE id=?", (org_id,)).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _touch(conn, table, org_id, row_id):
        conn.execute( "UPDATE %s SET version=version+1,updated_at=? WHERE org_id=? AND id=?" % table, (_now_text(), org_id, row_id), )

    def _transition(self, ctx, table, row_id, label, role, allowed, updates, action, detail, guard=None, audit_details=None, error=None, versioned=True):
        """Apply one guarded status transition with audit in the same transaction."""
        self._require(ctx, role, "write")
        with self.db.tx() as conn:
            row = self._row_conn(conn, table, ctx["org_id"], row_id, label)
            if allowed is not None and row.get("status") not in allowed:
                raise ApiError(409, error or (label + " cannot change status now"))
            if guard: guard(conn, row)
            values = {key: value(ctx, row) if callable(value) else value for key, value in updates.items()}
            sets = ",".join(key + "=?" for key in values)
            params = list(values.values())
            if versioned:
                sets += ",version=version+1,updated_at=?"; params.append(_now_text())
            conn.execute("UPDATE %s SET %s WHERE org_id=? AND id=?" % (table, sets), params + [ctx["org_id"], row_id])
            details = audit_details(row) if callable(audit_details) else (audit_details or {})
            self._audit(conn, ctx, action, table, row_id, details)
        return detail(ctx, row_id)

    def _create_purchase_order_conn( self, conn, ctx, supplier_id, warehouse_id, lines, expected_date=None, source_type="manual", source_id=None, freight_cents=0, tax_bps=None, contract_id=None, ):
        """Create a core purchase order and its procurement link atomically."""
        self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
        self._active_row_conn(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
        if contract_id:
            contract = self._row_conn( conn, "procurement_supplier_contracts", ctx["org_id"], contract_id, "contract", )
            if contract["supplier_id"] != supplier_id:
                raise ApiError(422, "contract supplier does not match")
        prepared = []
        goods_subtotal = 0
        seen_products = set()
        for line in lines:
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            if product_id in seen_products:
                raise ApiError(422, "product appears more than once")
            seen_products.add(product_id)
            product = self._active_row_conn( conn, "products", ctx["org_id"], product_id, "product" )
            qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
            unit_cost = clean_int( line.get("unit_cost_cents", product["cost_cents"]), "unit_cost_cents", 0, )
            prepared.append((product_id, qty, unit_cost))
            goods_subtotal += qty * unit_cost
        freight_cents = clean_int(freight_cents, "freight_cents", 0)
        subtotal = goods_subtotal + freight_cents
        applied_tax_bps = self._org_tax_bps(conn, ctx["org_id"]) if tax_bps is None else clean_int(tax_bps, "tax_bps", 0, 10000)
        tax_cents = _bps_amount(subtotal, applied_tax_bps)
        purchase_order_id = self._insert(conn, 'purchase_orders', { "org_id": ctx['org_id'], "supplier_id": supplier_id, "warehouse_id": warehouse_id, "status": 'approved', "subtotal_cents": subtotal,
                                "tax_cents": tax_cents, "total_cents": subtotal + tax_cents, "expected_date": clean_date(expected_date, 'expected_date'), "created_by": ctx['user_id'], })
        for product_id, qty, unit_cost in prepared:
            self._insert(conn, 'purchase_lines', { "org_id": ctx['org_id'], "purchase_order_id": purchase_order_id, "product_id": product_id, "qty_ordered": qty, "unit_cost_cents": unit_cost, })
        self._insert(conn, 'procurement_purchase_order_links', { "org_id": ctx['org_id'], "purchase_order_id": purchase_order_id, "supplier_id": supplier_id, "contract_id": contract_id, "source_type": source_type,
            "source_id": source_id, "freight_cents": freight_cents, "tax_bps": applied_tax_bps, "created_by": ctx['user_id'], })
        self._audit( conn, ctx, "procurement.purchase_order.created", "purchase_order", purchase_order_id, { "source_type": source_type, "source_id": source_id, "supplier_id": supplier_id,
                "goods_subtotal_cents": goods_subtotal, "freight_cents": freight_cents, "tax_cents": tax_cents, "total_cents": subtotal + tax_cents, }, )
        return purchase_order_id

    def _purchase_order_summary(self, ctx, purchase_order_id):
        order = self.app.purchase_order_detail(ctx, purchase_order_id)
        link = self.db.one( """SELECT * FROM procurement_purchase_order_links WHERE org_id=? AND purchase_order_id=?""", (ctx["org_id"], purchase_order_id), )
        order["procurement_link"] = link
        return order

    # ==================================================================
    # Routing
    # ==================================================================
    def handle(self, ctx, method, path, query, body):
        """Route procurement requests, returning None for other paths."""
        if path != "/api/procurement" and not str(path).startswith("/api/procurement/"):
            return None
        method = str(method or "GET").upper(); body = self._body(body); query = query or {}
        rest = [part for part in str(path).split("/") if part][2:]
        if not rest:
            if method == "GET": return 200, self.dashboard(ctx)
            raise ApiError(404, "route not found")
        resource = rest[0]
        specials = { ("dashboard", (), "GET"): lambda: (200, self.dashboard(ctx)), ("contracts", ("expiring",), "GET"): lambda: (200, self.expiring_contracts(ctx, query)),
            ("contracts", ("expire_due",), "POST"): lambda: (200, self.expire_due_contracts(ctx, body)), ("price_lookup", (), "GET"): lambda: (200, self.price_lookup(ctx, query)),
            ("contract_alerts", ("generate",), "POST"): lambda: (201, self.generate_contract_alerts(ctx, body)), ("plans", ("preview",), "POST"): lambda: (200, self.preview_plan(ctx, body)),
            ("plans", ("generate",), "POST"): lambda: (201, self.generate_plan(ctx, body)), ("scorecards", (), "GET"): lambda: (200, self.list_scorecards(ctx, query)),
            ("scorecards", ("snapshot",), "POST"): lambda: (201, self.snapshot_scorecard(ctx, body)), }
        special = specials.get((resource, tuple(rest[1:]), method))
        if special: return special()
        if resource == "suppliers" and len(rest) == 3 and rest[1].isdigit() and rest[2] == "scorecard" and method == "GET":
            return 200, self.supplier_scorecard(ctx, int(rest[1]), query)
        collections = { "approval_policies": "create_approval_policy", "requisitions": "create_requisition", "rfqs": "create_rfq", "contracts": "create_contract", "price_lists": "create_price_list",
            "contract_alerts": None, "plans": None, "goods_receipts": "create_goods_receipt", "landed_costs": "create_landed_cost", "supplier_returns": "create_supplier_return",
            "debit_notes": None, "supplier_bills": "create_supplier_bill", "three_way_matches": None, }
        if len(rest) == 1 and resource in collections:
            if method == "GET": return 200, self._list_resource(ctx, resource, query)
            if method == "POST" and collections[resource]:
                return 201, getattr(self, collections[resource])(ctx, body)
        if len(rest) < 2 or not rest[1].isdigit(): raise ApiError(404, "route not found")
        row_id = int(rest[1])
        if resource == "plans" and len(rest) == 5 and rest[2] == "lines" and rest[3].isdigit() and rest[4] == "supplier" and method == "POST":
            return 200, self.assign_plan_line_supplier(ctx, row_id, int(rest[3]), body)
        details = { "requisitions": "requisition_detail", "rfqs": "rfq_detail", "quotes": "quote_detail", "contracts": "contract_detail", "price_lists": "price_list_detail", "plans": "plan_detail",
            "goods_receipts": "goods_receipt_detail", "landed_costs": "landed_cost_detail", "supplier_returns": "supplier_return_detail", "debit_notes": "debit_note_detail",
            "supplier_bills": "supplier_bill_detail", "three_way_matches": "three_way_match_detail", }
        if len(rest) == 2 and method == "GET" and resource in details:
            return 200, getattr(self, details[resource])(ctx, row_id)
        patches = {"requisitions": "update_requisition"}
        if len(rest) == 2 and method == "PATCH" and resource in patches:
            return 200, getattr(self, patches[resource])(ctx, row_id, body)
        if len(rest) == 3 and method == "GET" and resource == "rfqs" and rest[2] == "comparison":
            return 200, self.rfq_comparison(ctx, row_id, query)
        if len(rest) != 3 or method != "POST": raise ApiError(404, "route not found")
        action = rest[2]
        if resource == "requisitions" and action in ("approve", "reject"):
            return 200, self.decide_requisition(ctx, row_id, body, action == "approve")
        if resource == "contracts" and action == "price_lists":
            return 201, self.create_price_list(ctx, body, row_id)
        actions = { ("approval_policies", "deactivate"): ("deactivate_approval_policy", 200), ("requisitions", "submit"): ("submit_requisition", 200), ("requisitions", "cancel"): ("cancel_requisition", 200),
            ("requisitions", "convert_to_rfq"): ("convert_requisition_to_rfq", 201), ("requisitions", "convert_to_purchase_order"): ("convert_requisition_to_purchase_order", 201),
            ("rfqs", "issue"): ("issue_rfq", 200), ("rfqs", "cancel"): ("cancel_rfq", 200), ("rfqs", "invite_suppliers"): ("invite_rfq_suppliers", 200),
            ("rfqs", "quotes"): ("create_quote", 201), ("rfqs", "award"): ("award_rfq", 200), ("quotes", "withdraw"): ("withdraw_quote", 200), ("contracts", "activate"): ("activate_contract", 200),
            ("contracts", "terminate"): ("terminate_contract", 200), ("contracts", "renew"): ("renew_contract", 201), ("price_lists", "activate"): ("activate_price_list", 200),
            ("price_lists", "suspend"): ("suspend_price_list", 200), ("contract_alerts", "acknowledge"): ("acknowledge_contract_alert", 200),
            ("plans", "approve"): ("approve_plan", 200), ("plans", "convert"): ("convert_plan", 201), ("plans", "cancel"): ("cancel_plan", 200), ("goods_receipts", "inspect"): ("inspect_goods_receipt", 200),
            ("goods_receipts", "release_quarantine"): ("release_quarantine", 200), ("goods_receipts", "close"): ("close_goods_receipt", 200), ("goods_receipts", "cancel"): ("cancel_goods_receipt", 200),
            ("landed_costs", "apply"): ("apply_landed_cost", 200), ("landed_costs", "void"): ("void_landed_cost", 200), ("supplier_returns", "approve"): ("approve_supplier_return", 200),
            ("supplier_returns", "ship"): ("ship_supplier_return", 200), ("supplier_returns", "cancel"): ("cancel_supplier_return", 200), ("supplier_returns", "debit_note"): ("issue_debit_note_for_return", 201),
            ("debit_notes", "settle"): ("settle_debit_note", 200), ("debit_notes", "void"): ("void_debit_note", 200), ("supplier_bills", "match"): ("match_supplier_bill", 201),
            ("supplier_bills", "void"): ("void_supplier_bill", 200), ("three_way_matches", "approve_override"): ("approve_match_override", 200), }
        route = actions.get((resource, action))
        if not route: raise ApiError(404, "route not found")
        method_name, status = route
        return status, getattr(self, method_name)(ctx, row_id, body)

    # ==================================================================
    # Approval policies and requisitions
    # ==================================================================

    def _policy_values(self, body, existing=None):
        existing = existing or {}
        name = clean_text(body.get("name", existing.get("name")), "name", max_len=120)
        threshold = body.get("threshold_cents", existing.get("threshold_cents"))
        if threshold is not None:
            threshold = clean_int(threshold, "threshold_cents", 0)
        required = clean_int( body.get("required_approvals", existing.get("required_approvals", 1)), "required_approvals", 1, 10, )
        minimum_role = self._choice( body, "minimum_role", ("staff", "manager", "admin", "owner"), existing.get("minimum_role", "manager"), )
        requires_admin = body.get("requires_admin", bool(existing.get("requires_admin")))
        requires_owner = body.get("requires_owner", bool(existing.get("requires_owner")))
        if not isinstance(requires_admin, bool) or not isinstance(requires_owner, bool):
            raise ApiError(422, "approval flags must be true or false")
        if requires_owner:
            requires_admin = True
        return { "name": name, "threshold_cents": threshold, "required_approvals": required, "minimum_role": minimum_role, "requires_admin": 1 if requires_admin else 0, "requires_owner": 1 if requires_owner else 0, }

    def create_approval_policy(self, ctx, body):
        self._require(ctx, "admin", "write")
        values = self._policy_values(body)
        try:
            with self.db.tx() as conn:
                policy_id = self._insert(conn, 'procurement_approval_policies', { "org_id": ctx['org_id'], "name": values['name'], "threshold_cents": values['threshold_cents'],
                                "required_approvals": values['required_approvals'], "minimum_role": values['minimum_role'], "requires_admin": values['requires_admin'], "requires_owner": values['requires_owner'],
                                "created_by": ctx['user_id'], })
                self._audit(conn, ctx, "procurement.approval_policy.created", "procurement_approval_policy", policy_id, values)
        except sqlite3.IntegrityError:
            raise ApiError(409, "approval policy name already exists")
        return self._row("procurement_approval_policies", ctx["org_id"], policy_id, "approval policy")

    def deactivate_approval_policy(self, ctx, policy_id, body=None):
        def guard(conn, row):
            if not row["active"]: raise ApiError(409, "approval policy is already inactive")
        return self._transition(ctx, "procurement_approval_policies", policy_id, "approval policy", "admin", None, {"active": 0}, "procurement.approval_policy.deactivated",
            lambda c, i: self._row("procurement_approval_policies", c["org_id"], i, "approval policy"), guard=guard)

    def _approval_rule_conn(self, conn, org_id, total_cents):
        policy = conn.execute( """SELECT * FROM procurement_approval_policies WHERE org_id=? AND active=1 AND (threshold_cents IS NULL OR threshold_cents>=?) ORDER BY threshold_cents IS NULL,threshold_cents,id
               LIMIT 1""", (org_id, total_cents), ).fetchone()
        if policy:
            policy = dict(policy)
            return { "approval_policy_id": policy["id"], "required_approvals": policy["required_approvals"], "minimum_approval_role": policy["minimum_role"], "requires_admin_approval": policy["requires_admin"],
                "requires_owner_approval": policy["requires_owner"], "source": "policy", }
        if total_cents <= 100_000:
            return { "approval_policy_id": None, "required_approvals": 1, "minimum_approval_role": "manager", "requires_admin_approval": 0, "requires_owner_approval": 0, "source": "default", }
        if total_cents <= 1_000_000:
            return { "approval_policy_id": None, "required_approvals": 2, "minimum_approval_role": "manager", "requires_admin_approval": 1, "requires_owner_approval": 0, "source": "default", }
        return { "approval_policy_id": None, "required_approvals": 3, "minimum_approval_role": "manager", "requires_admin_approval": 1, "requires_owner_approval": 1, "source": "default", }

    def _requisition_lines_conn(self, conn, ctx, body):
        prepared = []
        seen = set()
        total = 0
        for line in self._lines(body):
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            if product_id in seen:
                raise ApiError(422, "product appears more than once")
            seen.add(product_id)
            product = self._active_row_conn(conn, "products", ctx["org_id"], product_id, "product")
            qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
            unit_cost = clean_int( line.get("estimated_unit_cost_cents", product["cost_cents"]), "estimated_unit_cost_cents", 0, )
            line_total = qty * unit_cost
            total += line_total
            prepared.append( { "product_id": product_id, "qty": qty, "estimated_unit_cost_cents": unit_cost, "line_total_cents": line_total, "note": self._optional_text(line, "note", 300), } )
        return prepared, total

    def _insert_requisition_lines_conn(self, conn, org_id, requisition_id, lines):
        self._insert_lines(conn, "procurement_requisition_lines", org_id, "requisition_id", requisition_id, lines)

    def create_requisition(self, ctx, body):
        self._require(ctx, "staff", "write")
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        title = clean_text(body.get("title"), "title", max_len=200)
        priority = self._choice(body, "priority", ("low", "normal", "high", "urgent"), "normal")
        needed_date = clean_date(body.get("needed_date"), "needed_date")
        with self.db.tx() as conn:
            self._active_row_conn(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            lines, total = self._requisition_lines_conn(conn, ctx, body)
            requisition_id = self._insert(conn, 'procurement_requisitions', { "org_id": ctx['org_id'], "warehouse_id": warehouse_id, "title": title, "department": self._optional_text(body, 'department', 120),
                                 "justification": self._optional_text(body, 'justification', 1000), "priority": priority, "requested_by": ctx['user_id'], "needed_date": needed_date, "estimated_total_cents": total, })
            self._insert_requisition_lines_conn(conn, ctx["org_id"], requisition_id, lines)
            self._audit(conn, ctx, "procurement.requisition.created", "procurement_requisition", requisition_id, {"estimated_total_cents": total, "lines": len(lines)})
        return self.requisition_detail(ctx, requisition_id)

    def requisition_detail(self, ctx, requisition_id):
        self._require(ctx, "viewer", "read")
        requisition = self._row( "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
        requisition["lines"] = self.db.query( """SELECT l.*,p.sku,p.name AS product_name,p.unit FROM procurement_requisition_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id
               WHERE l.org_id=? AND l.requisition_id=? ORDER BY l.id""", (ctx["org_id"], requisition_id), )
        requisition["approvals"] = self.db.query( """SELECT a.*,u.name AS approver_name FROM procurement_requisition_approvals a JOIN users u ON u.id=a.approver_id
               WHERE a.org_id=? AND a.requisition_id=? ORDER BY a.id""", (ctx["org_id"], requisition_id), )
        current = [ item for item in requisition["approvals"] if item["approval_round"] == requisition["approval_round"] and item["decision"] == "approved" ]
        requisition["approval_progress"] = { "round": requisition["approval_round"], "approvals": len(current), "required_approvals": requisition["required_approvals"],
            "minimum_role": requisition["minimum_approval_role"], "admin_approved": any(ROLE_RANK[item["approver_role"]] >= ROLE_RANK["admin"] for item in current),
            "owner_approved": any(item["approver_role"] == "owner" for item in current), "requires_admin": bool(requisition["requires_admin_approval"]), "requires_owner": bool(requisition["requires_owner_approval"]), }
        return requisition

    def update_requisition(self, ctx, requisition_id, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
            if requisition["status"] not in ("draft", "rejected"):
                raise ApiError(409, "only a draft or rejected requisition can be edited")
            if requisition["requested_by"] != ctx["user_id"] and ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"]:
                raise ApiError(403, "only the requester or a manager can edit this requisition")
            if "version" in body and body["version"] != requisition["version"]:
                raise ApiError(409, "record changed since you loaded it")
            title = clean_text(body.get("title", requisition["title"]), "title", max_len=200)
            warehouse_id = clean_int(body.get("warehouse_id", requisition["warehouse_id"]), "warehouse_id", 1)
            self._active_row_conn(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            priority = self._choice( body, "priority", ("low", "normal", "high", "urgent"), requisition["priority"] )
            needed_date = clean_date(body.get("needed_date", requisition["needed_date"]), "needed_date")
            total = requisition["estimated_total_cents"]
            if "lines" in body:
                lines, total = self._requisition_lines_conn(conn, ctx, body)
                conn.execute( "DELETE FROM procurement_requisition_lines WHERE org_id=? AND requisition_id=?", (ctx["org_id"], requisition_id), )
                self._insert_requisition_lines_conn(conn, ctx["org_id"], requisition_id, lines)
            conn.execute( """UPDATE procurement_requisitions SET warehouse_id=?,title=?,department=?,justification=?,priority=?, needed_date=?,estimated_total_cents=?,status='draft',
                       rejection_reason='',version=version+1,updated_at=? WHERE org_id=? AND id=?""", ( warehouse_id, title,
                    self._optional_text(body, "department", 120) if "department" in body else requisition["department"],
                    self._optional_text(body, "justification", 1000) if "justification" in body else requisition["justification"], priority, needed_date, total, _now_text(), ctx["org_id"], requisition_id, ), )
            self._audit(conn, ctx, "procurement.requisition.updated", "procurement_requisition", requisition_id, {"estimated_total_cents": total})
        return self.requisition_detail(ctx, requisition_id)

    def submit_requisition(self, ctx, requisition_id, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
            if requisition["status"] not in ("draft", "rejected"):
                raise ApiError(409, "requisition cannot be submitted now")
            if requisition["requested_by"] != ctx["user_id"] and ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"]:
                raise ApiError(403, "only the requester or a manager can submit this requisition")
            line_count = conn.execute( "SELECT COUNT(*) FROM procurement_requisition_lines WHERE org_id=? AND requisition_id=?", (ctx["org_id"], requisition_id), ).fetchone()[0]
            if not line_count:
                raise ApiError(422, "requisition lines are required")
            rule = self._approval_rule_conn(conn, ctx["org_id"], requisition["estimated_total_cents"])
            approval_round = requisition["approval_round"] + 1
            conn.execute( """UPDATE procurement_requisitions SET status='submitted',approval_policy_id=?,approval_round=?, required_approvals=?,minimum_approval_role=?,
                       requires_admin_approval=?,requires_owner_approval=?, submitted_at=?,rejected_at=NULL,rejection_reason='', version=version+1,updated_at=? WHERE org_id=? AND id=?""", ( rule["approval_policy_id"],
                    approval_round, rule["required_approvals"], rule["minimum_approval_role"], rule["requires_admin_approval"], rule["requires_owner_approval"], _now_text(), _now_text(), ctx["org_id"], requisition_id, ),
            )
            self._audit(conn, ctx, "procurement.requisition.submitted", "procurement_requisition", requisition_id, {"approval_round": approval_round, "rule": rule})
        return self.requisition_detail(ctx, requisition_id)

    def decide_requisition(self, ctx, requisition_id, body, approve):
        self._require(ctx, "staff", "write")
        comment = self._optional_text(body, "comment", 1000)
        if not approve and not comment:
            comment = self._optional_text(body, "reason", 1000)
            if not comment:
                raise ApiError(422, "rejection reason is required")
        with self.db.tx() as conn:
            requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
            if requisition["status"] != "submitted":
                raise ApiError(409, "requisition is not awaiting approval")
            if requisition["requested_by"] == ctx["user_id"]:
                raise ApiError(403, "requester cannot decide their own requisition")
            minimum = requisition["minimum_approval_role"]
            if ROLE_RANK[ctx["role"]] < ROLE_RANK[minimum]:
                raise ApiError(403, "your role cannot decide this requisition")
            existing = conn.execute( """SELECT id FROM procurement_requisition_approvals WHERE org_id=? AND requisition_id=? AND approval_round=? AND approver_id=?""",
                (ctx["org_id"], requisition_id, requisition["approval_round"], ctx["user_id"]), ).fetchone()
            if existing:
                raise ApiError(409, "you have already decided this requisition")
            decision = "approved" if approve else "rejected"
            self._insert(conn, 'procurement_requisition_approvals', { "org_id": ctx['org_id'], "requisition_id": requisition_id, "approval_round": requisition['approval_round'], "approver_id": ctx['user_id'],
                "approver_role": ctx['role'], "decision": decision, "comment": comment, })
            if not approve:
                conn.execute( """UPDATE procurement_requisitions SET status='rejected',rejected_at=?,rejection_reason=?, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                    (_now_text(), comment, _now_text(), ctx["org_id"], requisition_id), )
                new_status = "rejected"
            else:
                approvals = conn.execute( """SELECT approver_role FROM procurement_requisition_approvals WHERE org_id=? AND requisition_id=? AND approval_round=? AND decision='approved'""",
                    (ctx["org_id"], requisition_id, requisition["approval_round"]), ).fetchall()
                roles = [row[0] for row in approvals]
                count_ready = len(roles) >= requisition["required_approvals"]
                admin_ready = ( not requisition["requires_admin_approval"] or any(ROLE_RANK[role] >= ROLE_RANK["admin"] for role in roles) )
                owner_ready = ( not requisition["requires_owner_approval"] or "owner" in roles )
                new_status = "approved" if count_ready and admin_ready and owner_ready else "submitted"
                conn.execute( """UPDATE procurement_requisitions SET status=?,approved_at=CASE WHEN ?='approved' THEN ? ELSE approved_at END, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                    (new_status, new_status, _now_text(), _now_text(), ctx["org_id"], requisition_id), )
            self._audit( conn, ctx, "procurement.requisition." + decision, "procurement_requisition", requisition_id, {"status": new_status, "comment": comment}, )
        return self.requisition_detail(ctx, requisition_id)

    def cancel_requisition(self, ctx, requisition_id, body):
        def guard(conn, row):
            if row["requested_by"] != ctx["user_id"] and ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"]:
                raise ApiError(403, "only the requester or a manager can cancel this requisition")
        return self._transition(ctx, "procurement_requisitions", requisition_id, "requisition", "staff", ("draft", "submitted", "approved", "rejected", "sourcing"), {"status": "cancelled"},
            "procurement.requisition.cancelled", self.requisition_detail, guard=guard, audit_details={"reason": self._optional_text(body, "reason", 500)}, error="requisition cannot be cancelled now")

    def convert_requisition_to_rfq(self, ctx, requisition_id, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
            if requisition["requested_by"] == ctx["user_id"]:
                raise ApiError(403, "requester cannot convert their own requisition")
            if requisition["status"] not in ("approved", "sourcing"):
                raise ApiError(409, "only an approved requisition can become an RFQ")
            if requisition["converted_rfq_id"]:
                prior = conn.execute( "SELECT status FROM procurement_rfqs WHERE org_id=? AND id=?", (ctx["org_id"], requisition["converted_rfq_id"]), ).fetchone()
                if prior and prior[0] != "cancelled":
                    raise ApiError(409, "requisition already has an RFQ")
            lines = conn.execute( "SELECT * FROM procurement_requisition_lines WHERE org_id=? AND requisition_id=? ORDER BY id", (ctx["org_id"], requisition_id), ).fetchall()
            rfq_body = { "title": body.get("title") or requisition["title"], "warehouse_id": body.get("warehouse_id", requisition["warehouse_id"]), "requisition_id": requisition_id, "due_date": body.get("due_date"),
                "issue_date": body.get("issue_date"), "notes": body.get("notes", requisition["justification"]), "supplier_ids": body.get("supplier_ids") or [], "lines": [ { "product_id": line["product_id"],
                        "qty": line["qty"], "target_unit_cost_cents": line["estimated_unit_cost_cents"], "note": line["note"], } for line in lines ], }
            rfq_id = self._create_rfq_conn(conn, ctx, rfq_body)
            if self._flag(body, "issue", False):
                self._issue_rfq_conn(conn, ctx, rfq_id, body)
            conn.execute( """UPDATE procurement_requisitions SET status='sourcing',converted_rfq_id=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (rfq_id, _now_text(), ctx["org_id"], requisition_id), )
            self._audit(conn, ctx, "procurement.requisition.converted_to_rfq", "procurement_requisition", requisition_id, {"rfq_id": rfq_id})
        return self.rfq_detail(ctx, rfq_id)

    def convert_requisition_to_purchase_order(self, ctx, requisition_id, body):
        self._require(ctx, "staff", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        order_date = _parse_day(body.get("order_date"), "order_date") or _today()
        contract_id = self._optional_id(body, "contract_id")
        with self.db.tx() as conn:
            requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
            if requisition["requested_by"] == ctx["user_id"]:
                raise ApiError(403, "requester cannot convert their own requisition")
            if requisition["status"] not in ("approved", "sourcing"):
                raise ApiError(409, "only an approved requisition can become a purchase order")
            if requisition["converted_purchase_order_id"]:
                raise ApiError(409, "requisition already has a purchase order")
            self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
            if contract_id:
                contract = self._row_conn( conn, "procurement_supplier_contracts", ctx["org_id"], contract_id, "contract" )
                if contract["supplier_id"] != supplier_id:
                    raise ApiError(422, "contract supplier does not match")
                if contract["status"] != "active":
                    raise ApiError(409, "contract is not active")
                if not (contract["starts_on"] <= order_date.isoformat() <= contract["ends_on"]):
                    raise ApiError(409, "contract is not effective on the order date")
            lines = conn.execute( "SELECT * FROM procurement_requisition_lines WHERE org_id=? AND requisition_id=? ORDER BY id", (ctx["org_id"], requisition_id), ).fetchall()
            purchase_lines = []
            price_sources = []
            for line in lines:
                price = self._best_price_conn( conn, ctx["org_id"], line["product_id"], line["qty"], order_date, supplier_id=supplier_id, contract_id=contract_id, )
                unit_cost = price["unit_cost_cents"] if price else line["estimated_unit_cost_cents"]
                purchase_lines.append( { "product_id": line["product_id"], "qty": line["qty"], "unit_cost_cents": unit_cost, } )
                price_sources.append( { "product_id": line["product_id"], "unit_cost_cents": unit_cost, "source": "price_list" if price else "requisition_estimate",
                        "price_list_id": price["price_list_id"] if price else None, } )
            warehouse_id = clean_int( body.get("warehouse_id", requisition["warehouse_id"]), "warehouse_id", 1 )
            purchase_order_id = self._create_purchase_order_conn( conn, ctx, supplier_id, warehouse_id, purchase_lines, expected_date=body.get("expected_date") or requisition["needed_date"], source_type="requisition",
                source_id=requisition_id, freight_cents=body.get("freight_cents", 0), contract_id=contract_id, )
            conn.execute( """UPDATE procurement_requisitions SET status='converted',converted_purchase_order_id=?, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                (purchase_order_id, _now_text(), ctx["org_id"], requisition_id), )
            self._audit(conn, ctx, "procurement.requisition.converted_to_purchase_order", "procurement_requisition", requisition_id, {"purchase_order_id": purchase_order_id, "price_sources": price_sources})
        result = self._purchase_order_summary(ctx, purchase_order_id)
        result["price_sources"] = price_sources
        result["requisition_id"] = requisition_id
        return result

    # ==================================================================
    # RFQs and supplier quotes
    # ==================================================================
    def _supplier_ids(self, body):
        supplier_ids = body.get("supplier_ids") or []
        if not isinstance(supplier_ids, list) or len(supplier_ids) > 100:
            raise ApiError(422, "supplier_ids must be a list")
        cleaned = []
        for supplier_id in supplier_ids:
            supplier_id = clean_int(supplier_id, "supplier_id", 1)
            if supplier_id not in cleaned:
                cleaned.append(supplier_id)
        return cleaned

    def _invite_suppliers_conn(self, conn, ctx, rfq_id, supplier_ids):
        added = 0
        for supplier_id in supplier_ids:
            self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
            cursor = conn.execute( """INSERT OR IGNORE INTO procurement_rfq_suppliers(org_id,rfq_id,supplier_id) VALUES(?,?,?)""", (ctx["org_id"], rfq_id, supplier_id), )
            added += cursor.rowcount
        return added

    def _create_rfq_conn(self, conn, ctx, body):
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        self._active_row_conn(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
        requisition_id = self._optional_id(body, "requisition_id")
        if requisition_id:
            requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], requisition_id, "requisition" )
            if requisition["status"] not in ("approved", "sourcing"):
                raise ApiError(409, "linked requisition is not approved")
        title = clean_text(body.get("title"), "title", max_len=200)
        issue_date = clean_date(body.get("issue_date"), "issue_date")
        due_date = clean_date(body.get("due_date"), "due_date")
        if issue_date and due_date and due_date < issue_date:
            raise ApiError(422, "due date cannot be before issue date")
        prepared = []
        seen = set()
        for line in self._lines(body):
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            if product_id in seen:
                raise ApiError(422, "product appears more than once")
            seen.add(product_id)
            product = self._active_row_conn(conn, "products", ctx["org_id"], product_id, "product")
            prepared.append({"product_id": product_id, "qty": clean_int(line.get("qty"), "qty", 1, 1_000_000),
                "target_unit_cost_cents": clean_int(line.get("target_unit_cost_cents", product["cost_cents"]), "target_unit_cost_cents", 0), "note": self._optional_text(line, "note", 300)})
        rfq_id = self._insert(conn, 'procurement_rfqs', { "org_id": ctx['org_id'], "requisition_id": requisition_id, "warehouse_id": warehouse_id, "title": title, "issue_date": issue_date, "due_date": due_date,
                     "notes": self._optional_text(body, 'notes', 1000), "created_by": ctx['user_id'], })
        self._insert_lines(conn, "procurement_rfq_lines", ctx["org_id"], "rfq_id", rfq_id, prepared)
        invited = self._invite_suppliers_conn(conn, ctx, rfq_id, self._supplier_ids(body))
        self._audit(conn, ctx, "procurement.rfq.created", "procurement_rfq", rfq_id, {"lines": len(prepared), "invited_suppliers": invited, "requisition_id": requisition_id})
        return rfq_id

    def create_rfq(self, ctx, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            rfq_id = self._create_rfq_conn(conn, ctx, body)
            if self._flag(body, "issue", False):
                self._issue_rfq_conn(conn, ctx, rfq_id, body)
        return self.rfq_detail(ctx, rfq_id)

    def rfq_detail(self, ctx, rfq_id):
        self._require(ctx, "viewer", "read")
        rfq = self._row("procurement_rfqs", ctx["org_id"], rfq_id, "RFQ")
        rfq["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name,p.unit,l.qty*l.target_unit_cost_cents AS target_total_cents
            FROM procurement_rfq_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id WHERE l.org_id=? AND l.rfq_id=? ORDER BY l.id""", (ctx["org_id"], rfq_id))
        rfq["suppliers"] = self.db.query("""SELECT i.*,s.name AS supplier_name,s.email AS supplier_email FROM procurement_rfq_suppliers i JOIN suppliers s ON s.id=i.supplier_id AND s.org_id=i.org_id
            WHERE i.org_id=? AND i.rfq_id=? ORDER BY s.name,i.id""", (ctx["org_id"], rfq_id))
        rfq["quotes"] = self.db.query("""SELECT q.*,s.name AS supplier_name FROM procurement_supplier_quotes q JOIN suppliers s ON s.id=q.supplier_id AND s.org_id=q.org_id
            WHERE q.org_id=? AND q.rfq_id=? ORDER BY q.total_cents,q.id""", (ctx["org_id"], rfq_id))
        rfq["target_total_cents"] = sum(line["target_total_cents"] for line in rfq["lines"])
        return rfq

    def _issue_rfq_conn(self, conn, ctx, rfq_id, body):
        rfq = self._row_conn(conn, "procurement_rfqs", ctx["org_id"], rfq_id, "RFQ")
        if rfq["status"] != "draft":
            raise ApiError(409, "only a draft RFQ can be issued")
        supplier_count = conn.execute( "SELECT COUNT(*) FROM procurement_rfq_suppliers WHERE org_id=? AND rfq_id=?", (ctx["org_id"], rfq_id), ).fetchone()[0]
        if not supplier_count:
            raise ApiError(422, "invite at least one supplier before issuing the RFQ")
        issue_date = _parse_day(body.get("issue_date") or rfq["issue_date"], "issue_date") or _today()
        due_date = _parse_day(body.get("due_date") or rfq["due_date"], "due_date")
        if due_date and due_date < issue_date:
            raise ApiError(422, "due date cannot be before issue date")
        conn.execute( """UPDATE procurement_rfqs SET status='open',issue_date=?,due_date=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (issue_date.isoformat(), due_date.isoformat() if due_date else None,
             _now_text(), ctx["org_id"], rfq_id), )
        self._audit(conn, ctx, "procurement.rfq.issued", "procurement_rfq", rfq_id, {"issue_date": issue_date.isoformat(), "due_date": due_date.isoformat() if due_date else None, "suppliers": supplier_count})

    def issue_rfq(self, ctx, rfq_id, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            self._issue_rfq_conn(conn, ctx, rfq_id, body)
        return self.rfq_detail(ctx, rfq_id)

    def invite_rfq_suppliers(self, ctx, rfq_id, body):
        self._require(ctx, "staff", "write")
        supplier_ids = self._supplier_ids(body)
        if not supplier_ids:
            raise ApiError(422, "supplier_ids are required")
        with self.db.tx() as conn:
            rfq = self._row_conn(conn, "procurement_rfqs", ctx["org_id"], rfq_id, "RFQ")
            if rfq["status"] not in ("draft", "open"):
                raise ApiError(409, "suppliers cannot be invited now")
            added = self._invite_suppliers_conn(conn, ctx, rfq_id, supplier_ids)
            self._touch(conn, "procurement_rfqs", ctx["org_id"], rfq_id)
            self._audit(conn, ctx, "procurement.rfq.suppliers_invited", "procurement_rfq", rfq_id, {"added": added, "supplier_ids": supplier_ids})
        result = self.rfq_detail(ctx, rfq_id)
        result["added_suppliers"] = added
        return result

    def cancel_rfq(self, ctx, rfq_id, body):
        def guard(conn, row):
            conn.execute("UPDATE procurement_supplier_quotes SET status='rejected',updated_at=? WHERE org_id=? AND rfq_id=? AND status='submitted'", (_now_text(), ctx["org_id"], rfq_id))
        return self._transition(ctx, "procurement_rfqs", rfq_id, "RFQ", "manager", ("draft", "open", "closed"), {"status": "cancelled"}, "procurement.rfq.cancelled", self.rfq_detail, guard=guard,
            audit_details={"reason": self._optional_text(body, "reason", 500)}, error="RFQ cannot be cancelled now")

    def create_quote(self, ctx, rfq_id, body):
        self._require(ctx, "staff", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        quoted_date = _parse_day(body.get("quoted_date"), "quoted_date") or _today()
        valid_until = _parse_day(body.get("valid_until"), "valid_until", required=True)
        if valid_until < quoted_date:
            raise ApiError(422, "valid until cannot be before quoted date")
        lead_time_days = clean_int(body.get("lead_time_days", 0), "lead_time_days", 0, 3650)
        freight_cents = clean_int(body.get("freight_cents", 0), "freight_cents", 0)
        tax_bps = clean_int(body.get("tax_bps", 0), "tax_bps", 0, 10000)
        payment_terms_days = clean_int(body.get("payment_terms_days", 0), "payment_terms_days", 0, 3650)
        try:
            with self.db.tx() as conn:
                rfq = self._row_conn(conn, "procurement_rfqs", ctx["org_id"], rfq_id, "RFQ")
                if rfq["status"] != "open":
                    raise ApiError(409, "quotes are only accepted for an open RFQ")
                self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
                invited = conn.execute( """SELECT id FROM procurement_rfq_suppliers WHERE org_id=? AND rfq_id=? AND supplier_id=?""", (ctx["org_id"], rfq_id, supplier_id), ).fetchone()
                if not invited:
                    raise ApiError(403, "supplier was not invited to this RFQ")
                if rfq["due_date"] and quoted_date.isoformat() > rfq["due_date"]:
                    if not self._flag(body, "allow_late", False) or ROLE_RANK[ctx["role"]] < ROLE_RANK["manager"]:
                        raise ApiError(409, "quote is after the RFQ due date")
                rfq_lines = { row["id"]: dict(row) for row in conn.execute( "SELECT * FROM procurement_rfq_lines WHERE org_id=? AND rfq_id=?", (ctx["org_id"], rfq_id), ).fetchall() }
                by_product = {line["product_id"]: line for line in rfq_lines.values()}
                prepared = []
                seen = set()
                goods_subtotal = 0
                for line in self._lines(body):
                    rfq_line_id = self._optional_id(line, "rfq_line_id")
                    product_id = self._optional_id(line, "product_id")
                    rfq_line = None
                    if rfq_line_id:
                        rfq_line = rfq_lines.get(rfq_line_id)
                    elif product_id:
                        rfq_line = by_product.get(product_id)
                    if not rfq_line:
                        raise ApiError(422, "quote line does not belong to this RFQ")
                    if rfq_line["id"] in seen:
                        raise ApiError(422, "quote line appears more than once")
                    seen.add(rfq_line["id"])
                    qty = clean_int(line.get("qty", rfq_line["qty"]), "qty", 1, 1_000_000)
                    if qty != rfq_line["qty"]:
                        raise ApiError(422, "quote quantity must match the RFQ quantity")
                    unit_cost = clean_int(line.get("unit_cost_cents"), "unit_cost_cents", 0)
                    line_total = qty * unit_cost
                    goods_subtotal += line_total
                    prepared.append( { "rfq_line_id": rfq_line["id"], "product_id": rfq_line["product_id"], "qty": qty, "unit_cost_cents": unit_cost, "line_total_cents": line_total,
                            "minimum_qty": clean_int(line.get("minimum_qty", 1), "minimum_qty", 1, 1_000_000), "note": self._optional_text(line, "note", 300), } )
                tax_cents = _bps_amount(goods_subtotal + freight_cents, tax_bps)
                total_cents = goods_subtotal + freight_cents + tax_cents
                quote_id = self._insert(conn, 'procurement_supplier_quotes', { "org_id": ctx['org_id'], "rfq_id": rfq_id, "supplier_id": supplier_id, "quoted_date": quoted_date.isoformat(),
                               "valid_until": valid_until.isoformat(), "lead_time_days": lead_time_days, "goods_subtotal_cents": goods_subtotal, "freight_cents": freight_cents, "tax_bps": tax_bps, "tax_cents": tax_cents,
                               "total_cents": total_cents, "payment_terms_days": payment_terms_days, "notes": self._optional_text(body, 'notes', 1000), "submitted_by": ctx['user_id'], })
                self._insert_lines(conn, "procurement_supplier_quote_lines", ctx["org_id"], "quote_id", quote_id, prepared)
                conn.execute( """UPDATE procurement_rfq_suppliers SET status='quoted' WHERE org_id=? AND rfq_id=? AND supplier_id=?""", (ctx["org_id"], rfq_id, supplier_id), )
                self._audit(conn, ctx, "procurement.quote.created", "procurement_supplier_quote", quote_id, {"rfq_id": rfq_id, "supplier_id": supplier_id,
                             "total_cents": total_cents, "complete": len(prepared) == len(rfq_lines)})
        except sqlite3.IntegrityError:
            raise ApiError(409, "supplier already has a quote for this RFQ")
        return self.quote_detail(ctx, quote_id)

    def quote_detail(self, ctx, quote_id):
        quote = self._detail_row(ctx, """SELECT q.*,s.name AS supplier_name,r.title AS rfq_title,r.status AS rfq_status FROM procurement_supplier_quotes q JOIN suppliers s ON s.id=q.supplier_id AND s.org_id=q.org_id
            JOIN procurement_rfqs r ON r.id=q.rfq_id AND r.org_id=q.org_id WHERE q.org_id=? AND q.id=?""", quote_id, "quote")
        quote["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name FROM procurement_supplier_quote_lines l
            JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id WHERE l.org_id=? AND l.quote_id=? ORDER BY l.id""", (ctx["org_id"], quote_id))
        quote["rfq_line_count"] = self.db.one("SELECT COUNT(*) AS c FROM procurement_rfq_lines WHERE org_id=? AND rfq_id=?", (ctx["org_id"], quote["rfq_id"]))["c"]
        quote["complete"] = len(quote["lines"]) == quote["rfq_line_count"]
        return quote

    def withdraw_quote(self, ctx, quote_id, body):
        def guard(conn, row):
            conn.execute("UPDATE procurement_rfq_suppliers SET status='declined' WHERE org_id=? AND rfq_id=? AND supplier_id=?", (ctx["org_id"], row["rfq_id"], row["supplier_id"]))
        return self._transition(ctx, "procurement_supplier_quotes", quote_id, "quote", "staff", ("submitted",), {"status": "withdrawn"}, "procurement.quote.withdrawn", self.quote_detail, guard=guard,
            audit_details={"reason": self._optional_text(body, "reason", 500)}, error="only a submitted quote can be withdrawn")

    def _comparison_rows(self, ctx, rfq_id, as_of):
        rfq = self._row("procurement_rfqs", ctx["org_id"], rfq_id, "RFQ")
        rfq_lines = self.db.query( "SELECT * FROM procurement_rfq_lines WHERE org_id=? AND rfq_id=? ORDER BY id", (ctx["org_id"], rfq_id), )
        quotes = self.db.query( """SELECT q.*,s.name AS supplier_name FROM procurement_supplier_quotes q JOIN suppliers s ON s.id=q.supplier_id AND s.org_id=q.org_id
               WHERE q.org_id=? AND q.rfq_id=? AND q.status IN ('submitted','accepted') ORDER BY q.id""", (ctx["org_id"], rfq_id), )
        for quote in quotes:
            quote["lines"] = self.db.query( """SELECT l.*,p.sku,p.name AS product_name FROM procurement_supplier_quote_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id
                   WHERE l.org_id=? AND l.quote_id=? ORDER BY l.id""", (ctx["org_id"], quote["id"]), )
            quote["complete"] = len(quote["lines"]) == len(rfq_lines)
            quote["expired"] = quote["valid_until"] < as_of.isoformat()
            quote["eligible"] = bool(quote["complete"] and not quote["expired"])
            quote["valid_days_remaining"] = ( date.fromisoformat(quote["valid_until"]) - as_of ).days
        eligible = [quote for quote in quotes if quote["eligible"]]
        lowest_total = min((quote["total_cents"] for quote in eligible), default=None)
        fastest_lead = min((max(quote["lead_time_days"], 1) for quote in eligible), default=None)
        target_total = sum(line["qty"] * line["target_unit_cost_cents"] for line in rfq_lines)
        for quote in quotes:
            if quote["eligible"] and lowest_total is not None:
                price_points = 60.0 if quote["total_cents"] == 0 else 60.0 * lowest_total / quote["total_cents"]
                lead_points = 25.0 * fastest_lead / max(quote["lead_time_days"], 1)
                validity_points = 10.0 * min(max(quote["valid_days_remaining"], 0), 30) / 30.0
                completeness_points = 5.0
            else:
                price_points = 0.0
                lead_points = 0.0
                validity_points = 0.0
                completeness_points = 5.0 * len(quote["lines"]) / len(rfq_lines) if rfq_lines else 0.0
            score = price_points + lead_points + validity_points + completeness_points
            quote["score"] = round(score, 2)
            quote["score_bps"] = int(round(score * 100))
            quote["score_parts"] = { "price": round(price_points, 2), "lead_time": round(lead_points, 2), "validity": round(validity_points, 2), "completeness": round(completeness_points, 2), }
            quote["variance_to_target_cents"] = quote["total_cents"] - target_total
            quote["variance_to_lowest_cents"] = ( quote["total_cents"] - lowest_total if lowest_total is not None else None )
        quotes.sort(key=lambda item: (not item["eligible"], -item["score_bps"], item["total_cents"], item["id"]))
        for index, quote in enumerate(quotes, start=1):
            quote["rank"] = index
        return rfq, rfq_lines, quotes, target_total, lowest_total

    def rfq_comparison(self, ctx, rfq_id, query):
        self._require(ctx, "viewer", "read")
        as_of = _parse_day(self._query_value(query, "as_of"), "as_of") or _today()
        rfq, rfq_lines, quotes, target_total, lowest_total = self._comparison_rows(ctx, rfq_id, as_of)
        return { "rfq": rfq, "as_of": as_of.isoformat(), "target_total_cents": target_total, "lowest_eligible_total_cents": lowest_total, "rfq_lines": rfq_lines, "quotes": quotes,
            "recommended_quote_id": next((q["id"] for q in quotes if q["eligible"]), None), "scoring": { "price_points": 60, "lead_time_points": 25, "validity_points": 10, "completeness_points": 5, }, }

    def award_rfq(self, ctx, rfq_id, body):
        self._require(ctx, "manager", "write")
        quote_id = clean_int(body.get("quote_id"), "quote_id", 1)
        award_date = _parse_day(body.get("award_date"), "award_date") or _today()
        reason = self._optional_text(body, "reason", 1000)
        create_order = self._flag(body, "create_purchase_order", True)
        comparison = self.rfq_comparison(ctx, rfq_id, {"as_of": [award_date.isoformat()]})
        selected = next((quote for quote in comparison["quotes"] if quote["id"] == quote_id), None)
        if not selected:
            raise ApiError(404, "quote not found for this RFQ")
        if not selected["eligible"]:
            raise ApiError(409, "quote is incomplete or expired")
        recommended_id = comparison["recommended_quote_id"]
        lowest_id = min( (quote for quote in comparison["quotes"] if quote["eligible"]), key=lambda quote: quote["total_cents"], )["id"]
        if quote_id not in (recommended_id, lowest_id) and not reason:
            raise ApiError(422, "award reason is required when not choosing the recommended or lowest quote")
        purchase_order_id = None
        with self.db.tx() as conn:
            rfq = self._row_conn(conn, "procurement_rfqs", ctx["org_id"], rfq_id, "RFQ")
            if rfq["status"] != "open":
                raise ApiError(409, "only an open RFQ can be awarded")
            if rfq["created_by"] == ctx["user_id"]:
                raise ApiError(403, "RFQ creator cannot award their own RFQ")
            if rfq["requisition_id"]:
                requisition = self._row_conn( conn, "procurement_requisitions", ctx["org_id"], rfq["requisition_id"], "requisition" )
                if requisition["requested_by"] == ctx["user_id"]:
                    raise ApiError(403, "requester cannot award this RFQ")
            quote = self._row_conn(conn, "procurement_supplier_quotes", ctx["org_id"], quote_id, "quote")
            if quote["rfq_id"] != rfq_id or quote["status"] != "submitted":
                raise ApiError(409, "quote cannot be awarded")
            if quote["valid_until"] < award_date.isoformat():
                raise ApiError(409, "quote has expired")
            if create_order:
                quote_lines = conn.execute( "SELECT * FROM procurement_supplier_quote_lines WHERE org_id=? AND quote_id=? ORDER BY id", (ctx["org_id"], quote_id), ).fetchall()
                expected_date = body.get("expected_date") or ( award_date + timedelta(days=quote["lead_time_days"]) ).isoformat()
                purchase_order_id = self._create_purchase_order_conn( conn, ctx, quote["supplier_id"], rfq["warehouse_id"], [ { "product_id": line["product_id"], "qty": line["qty"],
                            "unit_cost_cents": line["unit_cost_cents"], } for line in quote_lines ], expected_date=expected_date, source_type="rfq", source_id=rfq_id, freight_cents=quote["freight_cents"],
                    tax_bps=quote["tax_bps"], )
            conn.execute( """UPDATE procurement_supplier_quotes SET status=CASE WHEN id=? THEN 'accepted' ELSE 'rejected' END,updated_at=? WHERE org_id=? AND rfq_id=? AND status='submitted'""",
                (quote_id, _now_text(), ctx["org_id"], rfq_id), )
            conn.execute( """UPDATE procurement_rfq_suppliers SET status=CASE WHEN supplier_id=? THEN 'awarded' ELSE 'not_awarded' END WHERE org_id=? AND rfq_id=? AND status IN ('invited','quoted')""",
                (quote["supplier_id"], ctx["org_id"], rfq_id), )
            conn.execute( """UPDATE procurement_rfqs SET status='awarded',awarded_quote_id=?,awarded_supplier_id=?, awarded_purchase_order_id=?,award_reason=?,award_score_bps=?,
                       awarded_by=?,awarded_at=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", ( quote_id, quote["supplier_id"], purchase_order_id, reason, selected["score_bps"], ctx["user_id"], _now_text(),
                    _now_text(), ctx["org_id"], rfq_id, ), )
            if rfq["requisition_id"]:
                conn.execute( """UPDATE procurement_requisitions SET status='converted',converted_purchase_order_id=?, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                    (purchase_order_id, _now_text(), ctx["org_id"], rfq["requisition_id"]), )
            self._audit(conn, ctx, "procurement.rfq.awarded", "procurement_rfq", rfq_id, {"quote_id": quote_id, "supplier_id": quote["supplier_id"], "purchase_order_id": purchase_order_id, "reason": reason,
                         "score_bps": selected["score_bps"]})
        result = self.rfq_detail(ctx, rfq_id)
        result["comparison"] = comparison
        result["purchase_order"] = ( self._purchase_order_summary(ctx, purchase_order_id) if purchase_order_id else None )
        return result

    # ==================================================================
    # Supplier contracts, price lists and expiry alerts
    # ==================================================================
    def create_contract(self, ctx, body):
        self._require(ctx, "staff", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        starts_on = _parse_day(body.get("starts_on"), "starts_on", required=True)
        ends_on = _parse_day(body.get("ends_on"), "ends_on", required=True)
        if ends_on < starts_on:
            raise ApiError(422, "contract end cannot be before contract start")
        reference = self._optional_text(body, "reference", 120)
        renewed_from_id = self._optional_id(body, "renewed_from_id")
        if not reference:
            reference = "CON" + secrets.token_hex(5).upper()
        try:
            with self.db.tx() as conn:
                self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
                if renewed_from_id:
                    prior = self._row_conn(conn, "procurement_supplier_contracts", ctx["org_id"], renewed_from_id, "contract")
                    if prior["supplier_id"] != supplier_id: raise ApiError(422, "renewed contract supplier does not match")
                contract_id = self._insert(conn, 'procurement_supplier_contracts', { "org_id": ctx['org_id'], "supplier_id": supplier_id, "title": clean_text(body.get('title'), 'title', max_len=200),
                                  "reference": reference, "starts_on": starts_on.isoformat(), "ends_on": ends_on.isoformat(), "auto_renew": 1 if self._flag(body, 'auto_renew', False) else 0,
                                  "notice_days": clean_int(body.get('notice_days', 30), 'notice_days', 0, 3650), "payment_terms_days": clean_int(body.get('payment_terms_days', 30), 'payment_terms_days', 0, 3650),
                                  "rebate_bps": clean_int(body.get('rebate_bps', 0), 'rebate_bps', 0, 10000), "currency": self._optional_text(body, 'currency', 3).upper(),
                                  "notes": self._optional_text(body, 'notes', 1000), "renewed_from_id": renewed_from_id, "created_by": ctx['user_id'], })
                self._audit(conn, ctx, "procurement.contract.created", "procurement_supplier_contract", contract_id, {"supplier_id": supplier_id, "reference": reference,
                             "starts_on": starts_on.isoformat(), "ends_on": ends_on.isoformat()})
        except sqlite3.IntegrityError:
            raise ApiError(409, "contract reference already exists for this supplier")
        return self.contract_detail(ctx, contract_id)

    def contract_detail(self, ctx, contract_id):
        contract = self._detail_row(ctx, """SELECT c.*,s.name AS supplier_name FROM procurement_supplier_contracts c
            JOIN suppliers s ON s.id=c.supplier_id AND s.org_id=c.org_id WHERE c.org_id=? AND c.id=?""", contract_id, "contract")
        contract["price_lists"] = self.db.query("SELECT * FROM procurement_price_lists WHERE org_id=? AND contract_id=? ORDER BY effective_from,id", (ctx["org_id"], contract_id))
        for price_list in contract["price_lists"]:
            price_list["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name FROM procurement_price_list_lines l
                JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id WHERE l.org_id=? AND l.price_list_id=? ORDER BY l.product_id,l.minimum_qty""", (ctx["org_id"], price_list["id"]))
        contract["days_remaining"] = (date.fromisoformat(contract["ends_on"]) - _today()).days
        return contract

    def activate_contract(self, ctx, contract_id, body):
        activation_date = _parse_day(body.get("activation_date"), "activation_date") or _today()
        def guard(conn, row):
            if activation_date.isoformat() > row["ends_on"]: raise ApiError(409, "contract has already ended")
            self._active_row_conn(conn, "suppliers", ctx["org_id"], row["supplier_id"], "supplier")
        return self._transition(ctx, "procurement_supplier_contracts", contract_id, "contract", "manager", ("draft",), {"status": "active", "activated_by": ctx["user_id"]}, "procurement.contract.activated",
            self.contract_detail, guard=guard, audit_details={"activation_date": activation_date.isoformat()}, error="only a draft contract can be activated")

    def terminate_contract(self, ctx, contract_id, body):
        reason = clean_text(body.get("reason"), "reason", max_len=1000)
        def guard(conn, row):
            conn.execute("UPDATE procurement_price_lists SET status='suspended',version=version+1,updated_at=? WHERE org_id=? AND contract_id=? AND status='active'", (_now_text(), ctx["org_id"], contract_id))
            conn.execute("UPDATE procurement_contract_alerts SET status='resolved' WHERE org_id=? AND contract_id=? AND status='open'", (ctx["org_id"], contract_id))
        return self._transition(ctx, "procurement_supplier_contracts", contract_id, "contract", "manager", ("draft", "active"), {"status": "terminated", "terminated_by": ctx["user_id"], "termination_reason": reason},
            "procurement.contract.terminated", self.contract_detail, guard=guard, audit_details={"reason": reason}, error="contract cannot be terminated now")

    def renew_contract(self, ctx, contract_id, body):
        self._require(ctx, "staff", "write")
        starts_on = _parse_day(body.get("starts_on"), "starts_on", required=True)
        ends_on = _parse_day(body.get("ends_on"), "ends_on", required=True)
        if ends_on < starts_on:
            raise ApiError(422, "contract end cannot be before contract start")
        copy_price_lists = self._flag(body, "copy_price_lists", True)
        title = self._optional_text(body, "title", 200)
        reference = self._optional_text(body, "reference", 120)
        try:
            with self.db.tx() as conn:
                old = self._row_conn( conn, "procurement_supplier_contracts", ctx["org_id"], contract_id, "contract" )
                if old["status"] == "terminated":
                    raise ApiError(409, "a terminated contract cannot be renewed")
                if not reference:
                    reference = old["reference"] + "R" + secrets.token_hex(3).upper()
                new_id = self._insert(conn, 'procurement_supplier_contracts', { "org_id": ctx['org_id'], "supplier_id": old['supplier_id'], "title": title or old['title'], "reference": reference,
                             "starts_on": starts_on.isoformat(), "ends_on": ends_on.isoformat(), "auto_renew": old['auto_renew'], "notice_days": old['notice_days'], "payment_terms_days": old['payment_terms_days'],
                             "rebate_bps": old['rebate_bps'], "currency": old['currency'], "notes": old['notes'], "renewed_from_id": contract_id, "created_by": ctx['user_id'], })
                copied_lists = 0
                copied_lines = 0
                if copy_price_lists:
                    old_lists = conn.execute( """SELECT * FROM procurement_price_lists WHERE org_id=? AND contract_id=? AND status IN ('active','expired') ORDER BY effective_from,id""", (ctx["org_id"], contract_id),
                    ).fetchall()
                    for old_list in old_lists:
                        new_list_id = self._insert(conn, 'procurement_price_lists', { "org_id": ctx['org_id'], "supplier_id": old['supplier_id'], "contract_id": new_id, "name": old_list['name'], "status": 'draft',
                                          "effective_from": starts_on.isoformat(), "effective_to": ends_on.isoformat(), "currency": old_list['currency'], "created_by": ctx['user_id'], })
                        copied_lists += 1
                        lines = conn.execute( "SELECT * FROM procurement_price_list_lines WHERE org_id=? AND price_list_id=?", (ctx["org_id"], old_list["id"]), ).fetchall()
                        self._insert_lines(conn, "procurement_price_list_lines", ctx["org_id"], "price_list_id", new_list_id,
                            [{key: line[key] for key in ("product_id", "unit_cost_cents", "minimum_qty", "lead_time_days", "note")} for line in lines])
                        copied_lines += len(lines)
                self._audit(conn, ctx, "procurement.contract.renewed", "procurement_supplier_contract", new_id, {"renewed_from_id": contract_id, "copied_price_lists": copied_lists, "copied_price_lines": copied_lines})
        except sqlite3.IntegrityError:
            raise ApiError(409, "contract reference already exists for this supplier")
        return self.contract_detail(ctx, new_id)

    def expire_due_contracts(self, ctx, body):
        self._require(ctx, "manager", "write")
        as_of = _parse_day(body.get("as_of"), "as_of") or _today()
        with self.db.tx() as conn:
            contracts = conn.execute( """SELECT id FROM procurement_supplier_contracts WHERE org_id=? AND status='active' AND ends_on<? ORDER BY id""", (ctx["org_id"], as_of.isoformat()), ).fetchall()
            contract_ids = [row[0] for row in contracts]
            expired_price_lists = 0
            for contract_id in contract_ids:
                conn.execute( """UPDATE procurement_supplier_contracts SET status='expired',version=version+1,updated_at=? WHERE org_id=? AND id=?""", (_now_text(), ctx["org_id"], contract_id), )
                expired_price_lists += conn.execute( """UPDATE procurement_price_lists SET status='expired',version=version+1,updated_at=? WHERE org_id=? AND contract_id=? AND status='active'""", (_now_text(), ctx["org_id"], contract_id), ).rowcount
            price_lists = conn.execute( """SELECT id FROM procurement_price_lists WHERE org_id=? AND status='active' AND effective_to IS NOT NULL AND effective_to<?""", (ctx["org_id"], as_of.isoformat()), ).fetchall()
            for row in price_lists:
                conn.execute( """UPDATE procurement_price_lists SET status='expired',version=version+1,updated_at=? WHERE org_id=? AND id=?""", (_now_text(), ctx["org_id"], row[0]), )
            self._audit(conn, ctx, "procurement.contracts.expired", "procurement_supplier_contract", None, {"as_of": as_of.isoformat(), "contract_ids": contract_ids, "price_lists_expired": expired_price_lists + len(price_lists)})
        return { "as_of": as_of.isoformat(), "expired_contract_ids": contract_ids, "expired_price_lists": expired_price_lists + len(price_lists), }

    def _price_lines_conn(self, conn, ctx, body):
        prepared = []
        seen = set()
        for line in self._lines(body):
            product_id = clean_int(line.get("product_id"), "product_id", 1)
            minimum_qty = clean_int(line.get("minimum_qty", 1), "minimum_qty", 1, 1_000_000)
            key = (product_id, minimum_qty)
            if key in seen:
                raise ApiError(422, "price tier appears more than once")
            seen.add(key)
            self._active_row_conn(conn, "products", ctx["org_id"], product_id, "product")
            prepared.append( { "product_id": product_id, "unit_cost_cents": clean_int(line.get("unit_cost_cents"), "unit_cost_cents", 0), "minimum_qty": minimum_qty,
                    "lead_time_days": clean_int(line.get("lead_time_days", 0), "lead_time_days", 0, 3650), "note": self._optional_text(line, "note", 300), } )
        return prepared

    def _insert_price_lines_conn(self, conn, org_id, price_list_id, lines):
        self._insert_lines(conn, "procurement_price_list_lines", org_id, "price_list_id", price_list_id, lines)

    def create_price_list(self, ctx, body, contract_id=None):
        self._require(ctx, "staff", "write")
        contract_id = contract_id or self._optional_id(body, "contract_id")
        effective_from = _parse_day(body.get("effective_from"), "effective_from", required=True)
        effective_to = _parse_day(body.get("effective_to"), "effective_to")
        if effective_to and effective_to < effective_from:
            raise ApiError(422, "effective end cannot be before effective start")
        try:
            with self.db.tx() as conn:
                contract = None
                supplier_id = self._optional_id(body, "supplier_id")
                if contract_id:
                    contract = self._row_conn( conn, "procurement_supplier_contracts", ctx["org_id"], contract_id, "contract" )
                    if supplier_id and supplier_id != contract["supplier_id"]:
                        raise ApiError(422, "price list supplier does not match the contract")
                    supplier_id = contract["supplier_id"]
                    if effective_from.isoformat() < contract["starts_on"]:
                        raise ApiError(422, "price list starts before the contract")
                    if effective_to and effective_to.isoformat() > contract["ends_on"]:
                        raise ApiError(422, "price list ends after the contract")
                if not supplier_id:
                    raise ApiError(422, "supplier_id is required")
                self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
                lines = self._price_lines_conn(conn, ctx, body) if body.get("lines") else []
                price_list_id = self._insert(conn, 'procurement_price_lists', { "org_id": ctx['org_id'], "supplier_id": supplier_id, "contract_id": contract_id, "name": clean_text(body.get('name'), 'name', max_len=160),
                                    "effective_from": effective_from.isoformat(), "effective_to": effective_to.isoformat() if effective_to else None, "currency": self._optional_text(body, 'currency', 3).upper(),
                                    "created_by": ctx['user_id'], })
                self._insert_price_lines_conn(conn, ctx["org_id"], price_list_id, lines)
                self._audit(conn, ctx, "procurement.price_list.created", "procurement_price_list", price_list_id, {"supplier_id": supplier_id, "contract_id": contract_id, "lines": len(lines)})
        except sqlite3.IntegrityError:
            raise ApiError(409, "price tier already exists")
        return self.price_list_detail(ctx, price_list_id)

    def price_list_detail(self, ctx, price_list_id):
        price_list = self._detail_row(ctx, """SELECT p.*,s.name AS supplier_name,c.reference AS contract_reference FROM procurement_price_lists p JOIN suppliers s ON s.id=p.supplier_id AND s.org_id=p.org_id
            LEFT JOIN procurement_supplier_contracts c ON c.id=p.contract_id AND c.org_id=p.org_id WHERE p.org_id=? AND p.id=?""", price_list_id, "price list")
        price_list["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name FROM procurement_price_list_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id WHERE l.org_id=? AND l.price_list_id=?
            ORDER BY l.product_id,l.minimum_qty""", (ctx["org_id"], price_list_id))
        return price_list

    def activate_price_list(self, ctx, price_list_id, body):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            price_list = self._row_conn( conn, "procurement_price_lists", ctx["org_id"], price_list_id, "price list" )
            if price_list["status"] not in ("draft", "suspended"):
                raise ApiError(409, "price list cannot be activated now")
            line_count = conn.execute( "SELECT COUNT(*) FROM procurement_price_list_lines WHERE org_id=? AND price_list_id=?", (ctx["org_id"], price_list_id), ).fetchone()[0]
            if not line_count:
                raise ApiError(422, "price list lines are required")
            if price_list["contract_id"]:
                contract = self._row_conn( conn, "procurement_supplier_contracts", ctx["org_id"], price_list["contract_id"], "contract", )
                if contract["status"] != "active":
                    raise ApiError(409, "linked contract is not active")
            overlaps = conn.execute( """SELECT other.id,other.name,line.product_id,line.minimum_qty FROM procurement_price_lists other JOIN procurement_price_list_lines other_line
                     ON other_line.price_list_id=other.id AND other_line.org_id=other.org_id JOIN procurement_price_list_lines line ON line.price_list_id=? AND line.org_id=other.org_id
                    AND line.product_id=other_line.product_id AND line.minimum_qty=other_line.minimum_qty WHERE other.org_id=? AND other.supplier_id=? AND other.id<>? AND other.status='active'
                     AND other.effective_from<=COALESCE(?, '9999-12-31') AND COALESCE(other.effective_to,'9999-12-31')>=? LIMIT 1""", ( price_list_id, ctx["org_id"], price_list["supplier_id"], price_list_id,
                    price_list["effective_to"], price_list["effective_from"], ), ).fetchone()
            if overlaps:
                raise ApiError(409, "an active price tier already covers this product and date range")
            conn.execute( """UPDATE procurement_price_lists SET status='active',activated_by=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (ctx["user_id"], _now_text(), ctx["org_id"], price_list_id), )
            self._audit(conn, ctx, "procurement.price_list.activated", "procurement_price_list", price_list_id, {})
        return self.price_list_detail(ctx, price_list_id)

    def suspend_price_list(self, ctx, price_list_id, body):
        return self._transition(ctx, "procurement_price_lists", price_list_id, "price list", "manager", ("active",), {"status": "suspended"}, "procurement.price_list.suspended", self.price_list_detail,
            audit_details={"reason": self._optional_text(body, "reason", 500)}, error="only an active price list can be suspended")

    def _best_price_conn(self, conn, org_id, product_id, qty, as_of, supplier_id=None, contract_id=None):
        sql = """SELECT l.*,p.name AS price_list_name,p.supplier_id,p.contract_id, p.effective_from,p.effective_to,s.name AS supplier_name FROM procurement_price_list_lines l JOIN procurement_price_lists p
                   ON p.id=l.price_list_id AND p.org_id=l.org_id JOIN suppliers s ON s.id=p.supplier_id AND s.org_id=p.org_id LEFT JOIN procurement_supplier_contracts c ON c.id=p.contract_id AND c.org_id=p.org_id
                 WHERE l.org_id=? AND l.product_id=? AND l.minimum_qty<=? AND p.status='active' AND p.effective_from<=? AND (p.effective_to IS NULL OR p.effective_to>=?) AND (p.contract_id IS NULL OR
                        (c.status='active' AND c.starts_on<=? AND c.ends_on>=?))"""
        params = [org_id, product_id, qty, as_of.isoformat(), as_of.isoformat(), as_of.isoformat(), as_of.isoformat()]
        if supplier_id:
            sql += " AND p.supplier_id=?"
            params.append(supplier_id)
        if contract_id:
            sql += " AND p.contract_id=?"
            params.append(contract_id)
        if supplier_id:
            sql += " ORDER BY l.minimum_qty DESC,p.effective_from DESC,l.unit_cost_cents,l.id LIMIT 1"
        else:
            sql += " ORDER BY l.unit_cost_cents,l.minimum_qty DESC,p.effective_from DESC,l.id LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def price_lookup(self, ctx, query):
        self._require(ctx, "viewer", "read")
        product_id = self._query_value(query, "product_id")
        if product_id is None:
            raise ApiError(422, "product_id is required")
        try:
            product_id = int(product_id)
            qty = int(self._query_value(query, "qty", "1"))
            supplier_raw = self._query_value(query, "supplier_id")
            supplier_id = int(supplier_raw) if supplier_raw else None
        except ValueError:
            raise ApiError(422, "product, supplier and quantity must be numbers")
        if product_id < 1 or qty < 1 or (supplier_id is not None and supplier_id < 1):
            raise ApiError(422, "product, supplier and quantity must be positive")
        self._row("products", ctx["org_id"], product_id, "product")
        if supplier_id:
            self._row("suppliers", ctx["org_id"], supplier_id, "supplier")
        as_of = _parse_day(self._query_value(query, "as_of"), "as_of") or _today()
        price = self._best_price_conn( self.db.connect(), ctx["org_id"], product_id, qty, as_of, supplier_id=supplier_id )
        return { "product_id": product_id, "supplier_id": supplier_id, "qty": qty, "as_of": as_of.isoformat(), "found": price is not None, "price": price, }

    @staticmethod
    def _alert_bucket(days_remaining):
        if days_remaining < 0:
            return 0, "expired"
        if days_remaining <= 7:
            return 7, "critical"
        if days_remaining <= 30:
            return 30, "high"
        if days_remaining <= 60:
            return 60, "medium"
        return 90, "low"

    def expiring_contracts(self, ctx, query):
        self._require(ctx, "viewer", "read")
        as_of = _parse_day(self._query_value(query, "as_of"), "as_of") or _today()
        try:
            within_days = int(self._query_value(query, "within_days", "90"))
        except ValueError:
            raise ApiError(422, "within_days must be a number")
        if within_days < 0 or within_days > 3650:
            raise ApiError(422, "within_days is outside the allowed range")
        rows = self.db.query( """SELECT c.*,s.name AS supplier_name FROM procurement_supplier_contracts c JOIN suppliers s ON s.id=c.supplier_id AND s.org_id=c.org_id
               WHERE c.org_id=? AND c.status='active' AND c.ends_on<=? ORDER BY c.ends_on,c.id""", (ctx["org_id"], (as_of + timedelta(days=within_days)).isoformat()), )
        items = []
        for row in rows:
            days_remaining = (date.fromisoformat(row["ends_on"]) - as_of).days
            threshold, severity = self._alert_bucket(days_remaining)
            row["days_remaining"] = days_remaining
            row["alert_threshold_days"] = threshold
            row["severity"] = severity
            row["notice_due"] = days_remaining <= row["notice_days"]
            items.append(row)
        return {"as_of": as_of.isoformat(), "within_days": within_days, "items": items, "total": len(items)}

    def generate_contract_alerts(self, ctx, body):
        self._require(ctx, "manager", "write")
        as_of = _parse_day(body.get("as_of"), "as_of") or _today()
        within_days = clean_int(body.get("within_days", 90), "within_days", 0, 3650)
        created = []
        existing = 0
        with self.db.tx() as conn:
            contracts = conn.execute( """SELECT * FROM procurement_supplier_contracts WHERE org_id=? AND status='active' AND ends_on<=? ORDER BY ends_on,id""",
                (ctx["org_id"], (as_of + timedelta(days=within_days)).isoformat()), ).fetchall()
            for contract in contracts:
                days_remaining = (date.fromisoformat(contract["ends_on"]) - as_of).days
                threshold, severity = self._alert_bucket(days_remaining)
                cursor = conn.execute( """INSERT OR IGNORE INTO procurement_contract_alerts( org_id,contract_id,supplier_id,threshold_days,days_remaining, severity,alert_date) VALUES(?,?,?,?,?,?,?)""", (
                        ctx["org_id"], contract["id"], contract["supplier_id"], threshold, days_remaining, severity, as_of.isoformat(), ), )
                if cursor.rowcount:
                    created.append(cursor.lastrowid)
                else:
                    existing += 1
            self._audit(conn, ctx, "procurement.contract_alerts.generated", "procurement_contract_alert", None, {"as_of": as_of.isoformat(), "created": len(created), "existing": existing})
        alerts = self.db.query( """SELECT a.*,c.title AS contract_title,c.reference AS contract_reference, c.ends_on,s.name AS supplier_name FROM procurement_contract_alerts a
               JOIN procurement_supplier_contracts c ON c.id=a.contract_id AND c.org_id=a.org_id JOIN suppliers s ON s.id=a.supplier_id AND s.org_id=a.org_id
               WHERE a.org_id=? AND a.status='open' ORDER BY a.days_remaining,a.id""", (ctx["org_id"],), )
        return { "as_of": as_of.isoformat(), "created": len(created), "existing": existing, "created_alert_ids": created, "items": alerts, }

    def acknowledge_contract_alert(self, ctx, alert_id, body):
        def detail(c, i):
            return self.db.one("""SELECT a.*,c.title AS contract_title,c.ends_on,s.name AS supplier_name
                FROM procurement_contract_alerts a JOIN procurement_supplier_contracts c ON c.id=a.contract_id AND c.org_id=a.org_id
                JOIN suppliers s ON s.id=a.supplier_id AND s.org_id=a.org_id WHERE a.org_id=? AND a.id=?""", (c["org_id"], i))
        return self._transition(ctx, "procurement_contract_alerts", alert_id, "contract alert", "manager", ("open",), {"status": "acknowledged", "acknowledged_by": ctx["user_id"], "acknowledged_at": _now_text()},
            "procurement.contract_alert.acknowledged", detail, versioned=False, audit_details={"note": self._optional_text(body, "note", 500)}, error="contract alert is not open")

    # ==================================================================
    # Purchase planning from reorder levels and demand
    # ==================================================================
    def _plan_inputs(self, body):
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        as_of = _parse_day(body.get("as_of"), "as_of") or _today()
        horizon_days = clean_int(body.get("horizon_days", 30), "horizon_days", 1, 3650)
        lead_time_days = clean_int(body.get("lead_time_days", 7), "lead_time_days", 0, 3650)
        safety_days = clean_int(body.get("safety_days", 0), "safety_days", 0, 3650)
        demand_window_days = clean_int( body.get("demand_window_days", 30), "demand_window_days", 1, 3650 )
        include_all = self._flag(body, "include_all", False)
        product_ids = body.get("product_ids") or []
        if not isinstance(product_ids, list) or len(product_ids) > 500:
            raise ApiError(422, "product_ids must be a list")
        product_ids = [clean_int(value, "product_id", 1) for value in product_ids]
        return { "warehouse_id": warehouse_id, "as_of": as_of, "horizon_days": horizon_days, "lead_time_days": lead_time_days, "safety_days": safety_days, "demand_window_days": demand_window_days,
            "include_all": include_all, "product_ids": product_ids, "title": self._optional_text(body, "title", 200), }

    def _compute_plan_lines(self, ctx, inputs):
        conn = self.db.connect()
        warehouse = self._active_row_conn( conn, "warehouses", ctx["org_id"], inputs["warehouse_id"], "warehouse" )
        products = conn.execute( """SELECT * FROM products WHERE org_id=? AND active=1 ORDER BY name,id""", (ctx["org_id"],), ).fetchall()
        if inputs["product_ids"]:
            wanted = set(inputs["product_ids"])
            products = [product for product in products if product["id"] in wanted]
            if len(products) != len(wanted):
                raise ApiError(404, "product not found")
        balances = self.app.batch_balances( conn, ctx["org_id"], warehouse_id=inputs["warehouse_id"] )
        stock = {}
        for batch in balances:
            item = stock.setdefault( batch["product_id"], {"on_hand": 0, "reserved": 0, "available": 0} )
            item["on_hand"] += batch["on_hand"]
            item["reserved"] += batch["reserved"]
            item["available"] += batch["available"]
        demand_start = inputs["as_of"] - timedelta(days=inputs["demand_window_days"] - 1)
        demand = self._grouped_qty( """SELECT l.product_id,COALESCE(SUM(l.qty),0) AS qty FROM sales_lines l JOIN sales_orders o ON o.id=l.sales_order_id AND o.org_id=l.org_id
               WHERE l.org_id=? AND o.warehouse_id=? AND o.status IN ('reserved','shipped') AND substr(o.created_at,1,10) BETWEEN ? AND ? GROUP BY l.product_id""",
            (ctx["org_id"], inputs["warehouse_id"], demand_start.isoformat(), inputs["as_of"].isoformat()))
        open_qty = self._grouped_qty( """SELECT l.product_id,COALESCE(SUM(l.qty_ordered-l.qty_received),0) AS qty FROM purchase_lines l JOIN purchase_orders o ON o.id=l.purchase_order_id AND o.org_id=l.org_id
               WHERE l.org_id=? AND o.warehouse_id=? AND o.status IN ('approved','partly_received','draft') GROUP BY l.product_id""", (ctx["org_id"], inputs["warehouse_id"]))
        arrived_unaccepted = self._grouped_qty( """SELECT rl.product_id,COALESCE(SUM(rl.qty_received-rl.qty_accepted-rl.qty_rejected-rl.qty_returned),0) AS qty FROM procurement_goods_receipt_lines rl
               JOIN procurement_goods_receipts r ON r.id=rl.receipt_id AND r.org_id=rl.org_id WHERE rl.org_id=? AND r.warehouse_id=? AND r.status<>'cancelled' GROUP BY rl.product_id""",
            (ctx["org_id"], inputs["warehouse_id"]))
        cover_days = inputs["horizon_days"] + inputs["lead_time_days"] + inputs["safety_days"]
        lines = []
        for product_row in products:
            product = dict(product_row)
            item = stock.get(product["id"], {"on_hand": 0, "reserved": 0, "available": 0})
            demand_qty = demand.get(product["id"], 0)
            daily_demand = demand_qty / inputs["demand_window_days"]
            forecast_qty = ceil(daily_demand * cover_days) if demand_qty else 0
            target_stock = max(product["reorder_level"], forecast_qty)
            incoming_qty = max( open_qty.get(product["id"], 0) - arrived_unaccepted.get(product["id"], 0), 0, )
            projected_stock = item["available"] + incoming_qty
            suggested_qty = max(target_stock - projected_stock, 0)
            reasons = []
            if item["available"] <= product["reorder_level"]:
                reasons.append("at_or_below_reorder")
            if forecast_qty > product["reorder_level"]:
                reasons.append("forecast_demand")
            if item["available"] <= 0:
                reasons.append("no_available_stock")
            if incoming_qty:
                reasons.append("incoming_stock_counted")
            if item["reserved"]:
                reasons.append("reserved_stock_excluded")
            if not reasons:
                reasons.append("stock_cover_adequate")
            price = None
            supplier_id = None
            price_source = "product_cost"
            unit_cost = product["cost_cents"]
            if suggested_qty:
                price = self._best_price_conn( conn, ctx["org_id"], product["id"], suggested_qty, inputs["as_of"], )
                if price:
                    supplier_id = price["supplier_id"]
                    unit_cost = price["unit_cost_cents"]
                    price_source = "price_list"
                else:
                    recent = conn.execute( """SELECT o.supplier_id,l.unit_cost_cents FROM purchase_lines l JOIN purchase_orders o ON o.id=l.purchase_order_id AND o.org_id=l.org_id WHERE l.org_id=? AND l.product_id=?
                             AND o.status<>'cancelled' ORDER BY o.id DESC,l.id DESC LIMIT 1""", (ctx["org_id"], product["id"]), ).fetchone()
                    if recent:
                        supplier_id = recent["supplier_id"]
                        unit_cost = recent["unit_cost_cents"]
                        price_source = "recent_purchase_order"
            line = { "product_id": product["id"], "sku": product["sku"], "product_name": product["name"], "supplier_id": supplier_id, "on_hand": item["on_hand"], "reserved": item["reserved"],
                "available": item["available"], "reorder_level": product["reorder_level"], "demand_qty": demand_qty, "demand_window_days": inputs["demand_window_days"], "daily_demand": round(daily_demand, 4),
                "forecast_qty": forecast_qty, "incoming_qty": incoming_qty, "arrived_unaccepted_qty": arrived_unaccepted.get(product["id"], 0), "target_stock": target_stock, "projected_stock": projected_stock,
                "suggested_qty": suggested_qty, "estimated_unit_cost_cents": unit_cost, "estimated_total_cents": suggested_qty * unit_cost, "price_source": price_source,
                "price_list_id": price["price_list_id"] if price else None, "reason_codes": ",".join(reasons), "reasons": reasons, }
            if inputs["include_all"] or suggested_qty > 0:
                lines.append(line)
        lines.sort(key=lambda item: (-item["suggested_qty"], item["product_name"].lower()))
        return warehouse, lines

    def preview_plan(self, ctx, body):
        self._require(ctx, "viewer", "read")
        inputs = self._plan_inputs(body)
        warehouse, lines = self._compute_plan_lines(ctx, inputs)
        return { "warehouse": warehouse, "as_of": inputs["as_of"].isoformat(), "horizon_days": inputs["horizon_days"], "lead_time_days": inputs["lead_time_days"], "safety_days": inputs["safety_days"],
            "demand_window_days": inputs["demand_window_days"], "lines": lines, "estimated_total_cents": sum(line["estimated_total_cents"] for line in lines),
            "suggested_units": sum(line["suggested_qty"] for line in lines), }

    def generate_plan(self, ctx, body):
        self._require(ctx, "staff", "write")
        inputs = self._plan_inputs(body)
        warehouse, lines = self._compute_plan_lines(ctx, inputs)
        title = inputs["title"] or ("Purchase plan " + inputs["as_of"].isoformat())
        estimated_total = sum(line["estimated_total_cents"] for line in lines)
        with self.db.tx() as conn:
            plan_id = self._insert(conn, 'procurement_purchase_plans', { "org_id": ctx['org_id'], "warehouse_id": inputs['warehouse_id'], "title": title, "as_of_date": inputs['as_of'].isoformat(),
                          "horizon_days": inputs['horizon_days'], "lead_time_days": inputs['lead_time_days'], "safety_days": inputs['safety_days'], "demand_window_days": inputs['demand_window_days'],
                          "estimated_total_cents": estimated_total, "created_by": ctx['user_id'], })
            self._insert_lines(conn, "procurement_purchase_plan_lines", ctx["org_id"], "plan_id", plan_id, [{key: line[key] for key in ("product_id", "supplier_id", "on_hand", "reserved", "available",
                    "reorder_level", "demand_qty", "forecast_qty", "incoming_qty", "target_stock", "projected_stock",
                    "suggested_qty", "estimated_unit_cost_cents", "estimated_total_cents", "price_source", "reason_codes")} for line in lines])
            self._audit(conn, ctx, "procurement.plan.generated", "procurement_purchase_plan", plan_id, {"warehouse_id": warehouse["id"], "lines": len(lines), "estimated_total_cents": estimated_total})
        return self.plan_detail(ctx, plan_id)

    def plan_detail(self, ctx, plan_id):
        plan = self._detail_row(ctx, """SELECT p.*,w.name AS warehouse_name FROM procurement_purchase_plans p
            JOIN warehouses w ON w.id=p.warehouse_id AND w.org_id=p.org_id WHERE p.org_id=? AND p.id=?""", plan_id, "purchase plan")
        plan["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name,s.name AS supplier_name FROM procurement_purchase_plan_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id
            LEFT JOIN suppliers s ON s.id=l.supplier_id AND s.org_id=l.org_id WHERE l.org_id=? AND l.plan_id=? ORDER BY l.suggested_qty DESC,p.name,l.id""", (ctx["org_id"], plan_id))
        for line in plan["lines"]: line["reasons"] = [item for item in line["reason_codes"].split(",") if item]
        plan["purchase_orders"] = self.db.query("""SELECT o.*,s.name AS supplier_name FROM procurement_purchase_order_links link JOIN purchase_orders o ON o.id=link.purchase_order_id AND o.org_id=link.org_id
            JOIN suppliers s ON s.id=o.supplier_id AND s.org_id=o.org_id WHERE link.org_id=? AND link.source_type='purchase_plan' AND link.source_id=? ORDER BY o.id""", (ctx["org_id"], plan_id))
        return plan

    def approve_plan(self, ctx, plan_id, body):
        def guard(conn, row):
            if row["created_by"] == ctx["user_id"]: raise ApiError(403, "plan creator cannot approve their own plan")
        return self._transition(ctx, "procurement_purchase_plans", plan_id, "purchase plan", "manager", ("generated",), {"status": "approved", "approved_by": ctx["user_id"], "approved_at": _now_text()},
            "procurement.plan.approved", self.plan_detail, guard=guard, audit_details={"note": self._optional_text(body, "note", 500)}, error="only a generated plan can be approved")

    def cancel_plan(self, ctx, plan_id, body):
        def guard(conn, row):
            converted = conn.execute("SELECT COUNT(*) FROM procurement_purchase_plan_lines WHERE org_id=? AND plan_id=? AND converted_purchase_order_id IS NOT NULL", (ctx["org_id"], plan_id)).fetchone()[0]
            if converted: raise ApiError(409, "partly converted plan cannot be cancelled")
        return self._transition(ctx, "procurement_purchase_plans", plan_id, "purchase plan", "manager", ("generated", "approved", "partly_converted"), {"status": "cancelled"},
            "procurement.plan.cancelled", self.plan_detail, guard=guard, audit_details={"reason": self._optional_text(body, "reason", 500)}, error="purchase plan cannot be cancelled now")

    def assign_plan_line_supplier(self, ctx, plan_id, line_id, body):
        self._require(ctx, "staff", "write")
        supplier_id = self._optional_id(body, "supplier_id")
        with self.db.tx() as conn:
            plan = self._row_conn( conn, "procurement_purchase_plans", ctx["org_id"], plan_id, "purchase plan" )
            if plan["status"] not in ("generated", "approved", "partly_converted"):
                raise ApiError(409, "plan supplier cannot be changed now")
            line = conn.execute( """SELECT * FROM procurement_purchase_plan_lines WHERE org_id=? AND plan_id=? AND id=?""", (ctx["org_id"], plan_id, line_id), ).fetchone()
            if not line:
                raise ApiError(404, "plan line not found")
            if line["converted_purchase_order_id"]:
                raise ApiError(409, "plan line is already converted")
            if supplier_id:
                self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
            unit_cost = line["estimated_unit_cost_cents"]
            price_source = line["price_source"]
            if supplier_id:
                price = self._best_price_conn( conn, ctx["org_id"], line["product_id"], max(line["suggested_qty"], 1), date.fromisoformat(plan["as_of_date"]), supplier_id=supplier_id, )
                if price:
                    unit_cost = price["unit_cost_cents"]
                    price_source = "price_list"
            conn.execute( """UPDATE procurement_purchase_plan_lines SET supplier_id=?,estimated_unit_cost_cents=?, estimated_total_cents=suggested_qty*?,price_source=? WHERE org_id=? AND id=?""",
                (supplier_id, unit_cost, unit_cost, price_source, ctx["org_id"], line_id), )
            total = conn.execute( """SELECT COALESCE(SUM(estimated_total_cents),0) FROM procurement_purchase_plan_lines WHERE org_id=? AND plan_id=?""", (ctx["org_id"], plan_id), ).fetchone()[0]
            conn.execute( """UPDATE procurement_purchase_plans SET estimated_total_cents=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (total, _now_text(), ctx["org_id"], plan_id), )
            self._audit(conn, ctx, "procurement.plan.supplier_assigned", "procurement_purchase_plan", plan_id, {"line_id": line_id, "supplier_id": supplier_id})
        return self.plan_detail(ctx, plan_id)

    def convert_plan(self, ctx, plan_id, body):
        self._require(ctx, "staff", "write")
        mode = self._choice(body, "mode", ("purchase_orders", "requisition"), "purchase_orders")
        expected_date = clean_date(body.get("expected_date"), "expected_date")
        title = self._optional_text(body, "title", 200)
        purchase_order_ids = []
        requisition_id = None
        skipped_line_ids = []
        with self.db.tx() as conn:
            plan = self._row_conn( conn, "procurement_purchase_plans", ctx["org_id"], plan_id, "purchase plan" )
            if plan["status"] not in ("approved", "partly_converted"):
                raise ApiError(409, "only an approved plan can be converted")
            lines = conn.execute( """SELECT * FROM procurement_purchase_plan_lines WHERE org_id=? AND plan_id=? AND suggested_qty>0 AND converted_purchase_order_id IS NULL ORDER BY id""", (ctx["org_id"], plan_id),
            ).fetchall()
            if mode == "requisition":
                if plan["converted_requisition_id"]:
                    raise ApiError(409, "plan already has a requisition")
                if not lines:
                    raise ApiError(409, "plan has no lines to convert")
                total = sum(line["suggested_qty"] * line["estimated_unit_cost_cents"] for line in lines)
                requisition_id = self._insert(conn, 'procurement_requisitions', { "org_id": ctx['org_id'], "warehouse_id": plan['warehouse_id'], "title": title or plan['title'],
                                     "justification": 'Created from purchase plan ' + str(plan_id), "requested_by": ctx['user_id'], "needed_date": expected_date, "estimated_total_cents": total, })
                self._insert_requisition_lines_conn( conn, ctx["org_id"], requisition_id, [ { "product_id": line["product_id"], "qty": line["suggested_qty"],
                            "estimated_unit_cost_cents": line["estimated_unit_cost_cents"], "line_total_cents": line["suggested_qty"] * line["estimated_unit_cost_cents"], "note": line["reason_codes"], } for line in lines
                    ], )
                conn.execute( """UPDATE procurement_purchase_plans SET status='converted',converted_requisition_id=?, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                    (requisition_id, _now_text(), ctx["org_id"], plan_id), )
            else:
                grouped = {}
                for line in lines:
                    if not line["supplier_id"]:
                        skipped_line_ids.append(line["id"])
                        continue
                    grouped.setdefault(line["supplier_id"], []).append(line)
                if not grouped:
                    raise ApiError(409, "assign a supplier to at least one plan line")
                for supplier_id, supplier_lines in grouped.items():
                    purchase_order_id = self._create_purchase_order_conn( conn, ctx, supplier_id, plan["warehouse_id"], [ { "product_id": line["product_id"], "qty": line["suggested_qty"],
                                "unit_cost_cents": line["estimated_unit_cost_cents"], } for line in supplier_lines ], expected_date=expected_date, source_type="purchase_plan", source_id=plan_id, )
                    purchase_order_ids.append(purchase_order_id)
                    for line in supplier_lines:
                        conn.execute( """UPDATE procurement_purchase_plan_lines SET converted_purchase_order_id=? WHERE org_id=? AND id=?""", (purchase_order_id, ctx["org_id"], line["id"]), )
                remaining = conn.execute( """SELECT COUNT(*) FROM procurement_purchase_plan_lines WHERE org_id=? AND plan_id=? AND suggested_qty>0 AND converted_purchase_order_id IS NULL""", (ctx["org_id"], plan_id),
                ).fetchone()[0]
                status = "partly_converted" if remaining else "converted"
                conn.execute( """UPDATE procurement_purchase_plans SET status=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (status, _now_text(), ctx["org_id"], plan_id), )
            self._audit(conn, ctx, "procurement.plan.converted", "procurement_purchase_plan", plan_id, {"mode": mode, "purchase_order_ids": purchase_order_ids, "requisition_id": requisition_id,
                         "skipped_line_ids": skipped_line_ids})
        result = self.plan_detail(ctx, plan_id)
        result["mode"] = mode
        result["created_purchase_order_ids"] = purchase_order_ids
        result["created_requisition_id"] = requisition_id
        result["skipped_line_ids"] = skipped_line_ids
        return result

    # ==================================================================
    # Goods receipts, quality inspection and quarantine
    # ==================================================================
    def create_goods_receipt(self, ctx, body):
        self._require(ctx, "staff", "write")
        purchase_order_id = self._optional_id(body, "purchase_order_id")
        received_date = _parse_day(body.get("received_date"), "received_date") or _today()
        with self.db.tx() as conn:
            purchase_order = None
            supplier_id = self._optional_id(body, "supplier_id")
            warehouse_id = self._optional_id(body, "warehouse_id")
            if purchase_order_id:
                purchase_order = self._row_conn( conn, "purchase_orders", ctx["org_id"], purchase_order_id, "purchase order" )
                if purchase_order["status"] in ("received", "cancelled"):
                    raise ApiError(409, "purchase order is closed")
                if supplier_id and supplier_id != purchase_order["supplier_id"]:
                    raise ApiError(422, "receipt supplier does not match the purchase order")
                if warehouse_id and warehouse_id != purchase_order["warehouse_id"]:
                    raise ApiError(422, "receipt warehouse does not match the purchase order")
                supplier_id = purchase_order["supplier_id"]
                warehouse_id = purchase_order["warehouse_id"]
            if not supplier_id or not warehouse_id:
                raise ApiError(422, "supplier_id and warehouse_id are required")
            self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
            self._active_row_conn(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            prepared = []
            seen_purchase_lines = set()
            seen_products = set()
            for line in self._lines(body):
                qty_received = clean_int( line.get("qty_received", line.get("qty")), "qty_received", 1, 1_000_000 )
                purchase_line_id = self._optional_id(line, "purchase_line_id")
                product_id = self._optional_id(line, "product_id")
                unit_cost = line.get("unit_cost_cents")
                if purchase_order_id:
                    purchase_line = self._purchase_line_conn(conn, ctx["org_id"], purchase_order_id, purchase_line_id, product_id)
                    if purchase_line["id"] in seen_purchase_lines:
                        raise ApiError(422, "purchase line appears more than once")
                    seen_purchase_lines.add(purchase_line["id"])
                    product_id = purchase_line["product_id"]
                    purchase_line_id = purchase_line["id"]
                    if unit_cost is None:
                        unit_cost = purchase_line["unit_cost_cents"]
                    unaccepted = conn.execute( """SELECT COALESCE(SUM(rl.qty_received-rl.qty_accepted -rl.qty_rejected-rl.qty_returned),0) FROM procurement_goods_receipt_lines rl JOIN procurement_goods_receipts r
                             ON r.id=rl.receipt_id AND r.org_id=rl.org_id WHERE rl.org_id=? AND rl.purchase_line_id=? AND r.status<>'cancelled'""", (ctx["org_id"], purchase_line_id), ).fetchone()[0]
                    remaining = ( purchase_line["qty_ordered"] - purchase_line["qty_received"] - int(unaccepted) )
                    if qty_received > remaining:
                        raise ApiError(409, "receiving more than the purchase order still allows")
                else:
                    if not product_id:
                        raise ApiError(422, "product_id is required")
                    if product_id in seen_products:
                        raise ApiError(422, "product appears more than once")
                    seen_products.add(product_id)
                    product = self._active_row_conn( conn, "products", ctx["org_id"], product_id, "product" )
                    if unit_cost is None:
                        unit_cost = product["cost_cents"]
                product = self._active_row_conn( conn, "products", ctx["org_id"], product_id, "product" )
                expiry_date = clean_date(line.get("expiry_date"), "expiry_date")
                if product["track_expiry"] and expiry_date and expiry_date < received_date.isoformat():
                    # Expired goods may be recorded so inspection can reject them.
                    pass
                prepared.append( { "purchase_line_id": purchase_line_id, "product_id": product_id, "qty_received": qty_received, "unit_cost_cents": clean_int(unit_cost, "unit_cost_cents", 0),
                        "weight_grams_per_unit": clean_int( line.get("weight_grams_per_unit", 0), "weight_grams_per_unit", 0, 10_000_000, ), "lot": self._optional_text(line, "lot", 80), "expiry_date": expiry_date,
                        "note": self._optional_text(line, "note", 300), } )
            receipt_id = self._insert(conn, 'procurement_goods_receipts', { "org_id": ctx['org_id'], "purchase_order_id": purchase_order_id, "supplier_id": supplier_id, "warehouse_id": warehouse_id,
                             "received_date": received_date.isoformat(), "delivery_note": self._optional_text(body, 'delivery_note', 120), "carrier": self._optional_text(body, 'carrier', 120),
                             "notes": self._optional_text(body, 'notes', 1000), "created_by": ctx['user_id'], })
            self._insert_lines(conn, "procurement_goods_receipt_lines", ctx["org_id"], "receipt_id", receipt_id, prepared)
            self._audit(conn, ctx, "procurement.goods_receipt.created", "procurement_goods_receipt", receipt_id, {"purchase_order_id": purchase_order_id, "supplier_id": supplier_id,
                         "qty_received": sum(line["qty_received"] for line in prepared)})
        return self.goods_receipt_detail(ctx, receipt_id)

    def goods_receipt_detail(self, ctx, receipt_id):
        self._require(ctx, "viewer", "read")
        receipt = self.db.one( """SELECT r.*,s.name AS supplier_name,w.name AS warehouse_name FROM procurement_goods_receipts r JOIN suppliers s ON s.id=r.supplier_id AND s.org_id=r.org_id
               JOIN warehouses w ON w.id=r.warehouse_id AND w.org_id=r.org_id WHERE r.org_id=? AND r.id=?""", (ctx["org_id"], receipt_id), )
        if not receipt:
            raise ApiError(404, "goods receipt not found")
        receipt["lines"] = self.db.query( """SELECT l.*,p.sku,p.name AS product_name,p.track_expiry, l.qty_received-l.qty_accepted-l.qty_rejected -l.qty_quarantined-l.qty_returned AS qty_pending,
                      COALESCE((SELECT SUM(allocated_cents) FROM procurement_landed_cost_lines landed JOIN procurement_landed_costs cost ON cost.id=landed.landed_cost_id AND cost.org_id=landed.org_id
                                WHERE landed.org_id=l.org_id AND landed.receipt_line_id=l.id AND cost.status<>'void'),0) AS landed_allocated_cents FROM procurement_goods_receipt_lines l
               JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id WHERE l.org_id=? AND l.receipt_id=? ORDER BY l.id""", (ctx["org_id"], receipt_id), )
        for line in receipt["lines"]:
            line["accepted_value_cents"] = line["qty_accepted"] * line["unit_cost_cents"]
            line["quarantine_value_cents"] = line["qty_quarantined"] * line["unit_cost_cents"]
            if line["qty_accepted"]:
                line["landed_unit_cost_cents"] = line["unit_cost_cents"] + int( round(line["landed_allocated_cents"] / line["qty_accepted"]) )
            else:
                line["landed_unit_cost_cents"] = line["unit_cost_cents"]
        receipt["inspections"] = self.db.query( """SELECT i.*,u.name AS inspector_name FROM procurement_inspections i JOIN users u ON u.id=i.inspector_id WHERE i.org_id=? AND i.receipt_id=? ORDER BY i.id""",
            (ctx["org_id"], receipt_id), )
        receipt["totals"] = { "qty_received": sum(line["qty_received"] for line in receipt["lines"]), "qty_accepted": sum(line["qty_accepted"] for line in receipt["lines"]),
            "qty_rejected": sum(line["qty_rejected"] for line in receipt["lines"]), "qty_quarantined": sum(line["qty_quarantined"] for line in receipt["lines"]),
            "qty_returned": sum(line["qty_returned"] for line in receipt["lines"]), "qty_pending": sum(line["qty_pending"] for line in receipt["lines"]),
            "accepted_value_cents": sum(line["accepted_value_cents"] for line in receipt["lines"]), "quarantine_value_cents": sum(line["quarantine_value_cents"] for line in receipt["lines"]), }
        return receipt

    def _receipt_status_conn(self, conn, org_id, receipt_id):
        totals = conn.execute( """SELECT COALESCE(SUM(qty_received),0) AS received, COALESCE(SUM(qty_accepted),0) AS accepted, COALESCE(SUM(qty_rejected),0) AS rejected, COALESCE(SUM(qty_quarantined),0) AS quarantined,
                      COALESCE(SUM(qty_returned),0) AS returned FROM procurement_goods_receipt_lines WHERE org_id=? AND receipt_id=?""", (org_id, receipt_id), ).fetchone()
        pending = ( totals["received"] - totals["accepted"] - totals["rejected"] - totals["quarantined"] - totals["returned"] )
        if pending > 0 and totals["accepted"] + totals["rejected"] + totals["quarantined"] + totals["returned"] == 0:
            status = "awaiting_inspection"
        elif pending > 0:
            status = "partly_inspected"
        elif totals["quarantined"] > 0:
            status = "quarantined"
        elif totals["accepted"] == totals["received"]:
            status = "accepted"
        elif totals["accepted"] > 0:
            status = "partly_accepted"
        else:
            status = "rejected"
        completed_at = _now_text() if pending == 0 and totals["quarantined"] == 0 else None
        conn.execute( """UPDATE procurement_goods_receipts SET status=?,completed_at=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (status, completed_at, _now_text(), org_id, receipt_id), )
        return status

    def _sync_purchase_order_conn(self, conn, org_id, purchase_order_id):
        if not purchase_order_id:
            return None
        totals = conn.execute( """SELECT COALESCE(SUM(qty_ordered),0) AS ordered, COALESCE(SUM(qty_received),0) AS received FROM purchase_lines WHERE org_id=? AND purchase_order_id=?""", (org_id, purchase_order_id),
        ).fetchone()
        if totals["ordered"] and totals["received"] >= totals["ordered"]:
            status = "received"
        elif totals["received"]:
            status = "partly_received"
        else:
            status = "approved"
        conn.execute( "UPDATE purchase_orders SET status=?,version=version+1 WHERE org_id=? AND id=?", (status, org_id, purchase_order_id), )
        return status

    def _accept_receipt_qty_conn(self, conn, ctx, receipt, line, qty, lot, expiry_date):
        product = self._active_row_conn( conn, "products", ctx["org_id"], line["product_id"], "product" )
        lot = lot or line["lot"] or ("GR%dL%d" % (receipt["id"], line["id"]))
        lot = clean_text(lot, "lot", max_len=80)
        expiry_date = expiry_date or line["expiry_date"]
        if product["track_expiry"]:
            if not expiry_date:
                raise ApiError(422, "expiry_date is required for this product")
            if expiry_date < receipt["received_date"]:
                raise ApiError(422, "expired goods cannot be accepted")
        batch = self.app.get_or_create_batch( conn, ctx["org_id"], line["product_id"], receipt["warehouse_id"], lot, expiry_date, line["unit_cost_cents"], )
        self.app.move_stock( conn, ctx, line["product_id"], receipt["warehouse_id"], batch["id"], qty, "goods_receipt_accepted", "procurement_goods_receipt", receipt["id"], "Accepted after quality inspection", )
        if line["purchase_line_id"]:
            conn.execute( "UPDATE purchase_lines SET qty_received=qty_received+? WHERE org_id=? AND id=?", (qty, ctx["org_id"], line["purchase_line_id"]), )
        return batch["id"], lot, expiry_date

    def inspect_goods_receipt(self, ctx, receipt_id, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            receipt = self._row_conn( conn, "procurement_goods_receipts", ctx["org_id"], receipt_id, "goods receipt" )
            if receipt["status"] in ("closed", "cancelled", "accepted", "rejected", "partly_accepted"):
                raise ApiError(409, "goods receipt cannot be inspected now")
            if receipt["created_by"] == ctx["user_id"]:
                raise ApiError(403, "receiver cannot inspect their own goods receipt")
            seen = set()
            for item in self._lines(body):
                line_id = clean_int(item.get("receipt_line_id"), "receipt_line_id", 1)
                if line_id in seen:
                    raise ApiError(422, "receipt line appears more than once")
                seen.add(line_id)
                line = conn.execute( """SELECT * FROM procurement_goods_receipt_lines WHERE org_id=? AND receipt_id=? AND id=?""", (ctx["org_id"], receipt_id, line_id), ).fetchone()
                if not line:
                    raise ApiError(404, "receipt line not found")
                line = dict(line)
                accept_qty = clean_int(item.get("accept_qty", 0), "accept_qty", 0, 1_000_000)
                reject_qty = clean_int(item.get("reject_qty", 0), "reject_qty", 0, 1_000_000)
                quarantine_qty = clean_int( item.get("quarantine_qty", 0), "quarantine_qty", 0, 1_000_000 )
                inspected_qty = accept_qty + reject_qty + quarantine_qty
                if inspected_qty <= 0:
                    raise ApiError(422, "inspection quantity is required")
                pending = ( line["qty_received"] - line["qty_accepted"] - line["qty_rejected"] - line["qty_quarantined"] - line["qty_returned"] )
                if inspected_qty > pending:
                    raise ApiError(409, "inspection quantity exceeds pending quantity")
                sampled_qty = clean_int(item.get("sampled_qty", 0), "sampled_qty", 0, 1_000_000)
                defect_qty = clean_int(item.get("defect_qty", 0), "defect_qty", 0, 1_000_000)
                if sampled_qty > inspected_qty:
                    raise ApiError(422, "sampled quantity cannot exceed inspected quantity")
                if defect_qty > sampled_qty:
                    raise ApiError(422, "defect quantity cannot exceed sampled quantity")
                batch_id = line["batch_id"]
                lot = self._optional_text(item, "lot", 80) or line["lot"]
                expiry_date = clean_date(item.get("expiry_date"), "expiry_date") or line["expiry_date"]
                if accept_qty:
                    batch_id, lot, expiry_date = self._accept_receipt_qty_conn( conn, ctx, receipt, line, accept_qty, lot, expiry_date )
                conn.execute( """UPDATE procurement_goods_receipt_lines SET qty_accepted=qty_accepted+?,qty_rejected=qty_rejected+?, qty_quarantined=qty_quarantined+?,lot=?,expiry_date=?, batch_id=?,updated_at=?
                       WHERE org_id=? AND id=?""", ( accept_qty, reject_qty, quarantine_qty, lot, expiry_date, batch_id, _now_text(), ctx["org_id"], line_id, ), )
                self._insert(conn, 'procurement_inspections', { "org_id": ctx['org_id'], "receipt_id": receipt_id, "receipt_line_id": line_id, "inspector_id": ctx['user_id'], "action": 'inspect',
                    "accept_qty": accept_qty, "reject_qty": reject_qty, "quarantine_qty": quarantine_qty, "sampled_qty": sampled_qty, "defect_qty": defect_qty, "defect_code": self._optional_text(item, 'defect_code', 80),
                    "notes": self._optional_text(item, 'notes', 1000), })
            status = self._receipt_status_conn(conn, ctx["org_id"], receipt_id)
            purchase_order_status = self._sync_purchase_order_conn( conn, ctx["org_id"], receipt["purchase_order_id"] )
            self._audit(conn, ctx, "procurement.goods_receipt.inspected", "procurement_goods_receipt", receipt_id, {"status": status, "purchase_order_status": purchase_order_status})
        return self.goods_receipt_detail(ctx, receipt_id)

    def release_quarantine(self, ctx, receipt_id, body):
        self._require(ctx, "manager", "write")
        with self.db.tx() as conn:
            receipt = self._row_conn( conn, "procurement_goods_receipts", ctx["org_id"], receipt_id, "goods receipt" )
            if receipt["status"] in ("closed", "cancelled"):
                raise ApiError(409, "goods receipt is closed")
            if receipt["created_by"] == ctx["user_id"]:
                raise ApiError(403, "receiver cannot release their own quarantine")
            seen = set()
            for item in self._lines(body):
                line_id = clean_int(item.get("receipt_line_id"), "receipt_line_id", 1)
                if line_id in seen:
                    raise ApiError(422, "receipt line appears more than once")
                seen.add(line_id)
                decision = self._choice(item, "decision", ("accept", "reject"))
                qty = clean_int(item.get("qty"), "qty", 1, 1_000_000)
                line = conn.execute( """SELECT * FROM procurement_goods_receipt_lines WHERE org_id=? AND receipt_id=? AND id=?""", (ctx["org_id"], receipt_id, line_id), ).fetchone()
                if not line:
                    raise ApiError(404, "receipt line not found")
                line = dict(line)
                if qty > line["qty_quarantined"]:
                    raise ApiError(409, "release quantity exceeds quarantined quantity")
                batch_id = line["batch_id"]
                lot = self._optional_text(item, "lot", 80) or line["lot"]
                expiry_date = clean_date(item.get("expiry_date"), "expiry_date") or line["expiry_date"]
                accept_qty = qty if decision == "accept" else 0
                reject_qty = qty if decision == "reject" else 0
                if accept_qty:
                    batch_id, lot, expiry_date = self._accept_receipt_qty_conn( conn, ctx, receipt, line, accept_qty, lot, expiry_date )
                conn.execute( """UPDATE procurement_goods_receipt_lines SET qty_quarantined=qty_quarantined-?, qty_accepted=qty_accepted+?,qty_rejected=qty_rejected+?, lot=?,expiry_date=?,batch_id=?,updated_at=?
                       WHERE org_id=? AND id=?""", ( qty, accept_qty, reject_qty, lot, expiry_date, batch_id, _now_text(), ctx["org_id"], line_id, ), )
                self._insert(conn, 'procurement_inspections', { "org_id": ctx['org_id'], "receipt_id": receipt_id, "receipt_line_id": line_id, "inspector_id": ctx['user_id'],
                    "action": 'release_accept' if decision == 'accept' else 'release_reject', "accept_qty": accept_qty, "reject_qty": reject_qty, "quarantine_qty": 0,
                    "sampled_qty": clean_int(item.get('sampled_qty', 0), 'sampled_qty', 0, 1000000), "defect_qty": clean_int(item.get('defect_qty', 0), 'defect_qty', 0, 1000000),
                    "defect_code": self._optional_text(item, 'defect_code', 80), "notes": self._optional_text(item, 'notes', 1000), })
            status = self._receipt_status_conn(conn, ctx["org_id"], receipt_id)
            purchase_order_status = self._sync_purchase_order_conn( conn, ctx["org_id"], receipt["purchase_order_id"] )
            self._audit(conn, ctx, "procurement.goods_receipt.quarantine_released", "procurement_goods_receipt", receipt_id, {"status": status, "purchase_order_status": purchase_order_status})
        return self.goods_receipt_detail(ctx, receipt_id)

    def close_goods_receipt(self, ctx, receipt_id, body):
        def guard(conn, row):
            totals = conn.execute("""SELECT COALESCE(SUM(qty_received-qty_accepted-qty_rejected-qty_quarantined-qty_returned),0) AS pending,
                COALESCE(SUM(qty_quarantined),0) AS quarantined FROM procurement_goods_receipt_lines WHERE org_id=? AND receipt_id=?""", (ctx["org_id"], receipt_id)).fetchone()
            if totals["pending"] or totals["quarantined"]: raise ApiError(409, "pending or quarantined goods remain")
            if not row["completed_at"]:
                conn.execute("UPDATE procurement_goods_receipts SET completed_at=? WHERE org_id=? AND id=?", (_now_text(), ctx["org_id"], receipt_id))
        return self._transition(ctx, "procurement_goods_receipts", receipt_id, "goods receipt", "manager", ("awaiting_inspection", "partly_inspected", "quarantined", "partly_accepted", "accepted", "rejected"),
            {"status": "closed"}, "procurement.goods_receipt.closed", self.goods_receipt_detail, guard=guard, audit_details={"note": self._optional_text(body, "note", 500)}, error="goods receipt is already closed")

    def cancel_goods_receipt(self, ctx, receipt_id, body):
        def guard(conn, row):
            inspected = conn.execute("SELECT COALESCE(SUM(qty_accepted+qty_rejected+qty_quarantined+qty_returned),0) FROM procurement_goods_receipt_lines WHERE org_id=? AND receipt_id=?",
                                     (ctx["org_id"], receipt_id)).fetchone()[0]
            if inspected: raise ApiError(409, "inspected goods receipt cannot be cancelled")
        return self._transition(ctx, "procurement_goods_receipts", receipt_id, "goods receipt", "manager", ("awaiting_inspection", "partly_inspected", "quarantined", "partly_accepted", "accepted", "rejected", "closed"),
            {"status": "cancelled"}, "procurement.goods_receipt.cancelled", self.goods_receipt_detail, guard=guard,
            audit_details={"reason": self._optional_text(body, "reason", 500)}, error="goods receipt is already cancelled")

    # ==================================================================
    # Landed cost allocation
    # ==================================================================
    def create_landed_cost(self, ctx, body):
        self._require(ctx, "staff", "write")
        basis = self._choice(body, "allocation_basis", ("value", "weight", "quantity"), "value")
        category = self._choice( body, "category", ("freight", "duty", "insurance", "handling", "other"), "freight" )
        total_cents = clean_int(body.get("total_cents"), "total_cents", 1)
        receipt_id = self._optional_id(body, "goods_receipt_id")
        purchase_order_id = self._optional_id(body, "purchase_order_id")
        fallback_quantity = self._flag(body, "fallback_to_quantity", False)
        with self.db.tx() as conn:
            receipt = None
            supplier_id = self._optional_id(body, "supplier_id")
            if receipt_id:
                receipt = self._row_conn( conn, "procurement_goods_receipts", ctx["org_id"], receipt_id, "goods receipt" )
                if purchase_order_id and receipt["purchase_order_id"] != purchase_order_id:
                    raise ApiError(422, "receipt purchase order does not match")
                purchase_order_id = receipt["purchase_order_id"]
                if supplier_id and supplier_id != receipt["supplier_id"]:
                    raise ApiError(422, "landed cost supplier does not match the receipt")
                supplier_id = receipt["supplier_id"]
            if purchase_order_id:
                order = self._row_conn( conn, "purchase_orders", ctx["org_id"], purchase_order_id, "purchase order" )
                if supplier_id and supplier_id != order["supplier_id"]:
                    raise ApiError(422, "landed cost supplier does not match the purchase order")
                supplier_id = order["supplier_id"]
            prepared = []
            seen = set()
            for item in self._lines(body):
                line_id = clean_int(item.get("receipt_line_id"), "receipt_line_id", 1)
                if line_id in seen:
                    raise ApiError(422, "receipt line appears more than once")
                seen.add(line_id)
                line = conn.execute( """SELECT rl.*,r.purchase_order_id,r.supplier_id FROM procurement_goods_receipt_lines rl JOIN procurement_goods_receipts r ON r.id=rl.receipt_id AND r.org_id=rl.org_id
                       WHERE rl.org_id=? AND rl.id=? AND r.status<>'cancelled'""", (ctx["org_id"], line_id), ).fetchone()
                if not line:
                    raise ApiError(404, "receipt line not found")
                line = dict(line)
                if receipt_id and line["receipt_id"] != receipt_id:
                    raise ApiError(422, "receipt line belongs to another receipt")
                if purchase_order_id and line["purchase_order_id"] != purchase_order_id:
                    raise ApiError(422, "receipt line belongs to another purchase order")
                if supplier_id and line["supplier_id"] != supplier_id:
                    raise ApiError(422, "receipt line supplier does not match")
                if not receipt_id:
                    receipt_id = line["receipt_id"]
                if not purchase_order_id:
                    purchase_order_id = line["purchase_order_id"]
                if not supplier_id:
                    supplier_id = line["supplier_id"]
                qty = clean_int(item.get("qty", line["qty_accepted"]), "qty", 1, 1_000_000)
                if qty > line["qty_accepted"]:
                    raise ApiError(409, "landed cost quantity exceeds accepted quantity")
                weight = clean_int( item.get("weight_grams_per_unit", line["weight_grams_per_unit"]), "weight_grams_per_unit", 0, 10_000_000, )
                if basis == "value":
                    basis_amount = qty * line["unit_cost_cents"]
                elif basis == "weight":
                    if not weight:
                        raise ApiError(422, "weight is required for weight allocation")
                    basis_amount = qty * weight
                else:
                    basis_amount = qty
                prepared.append( { "receipt_line_id": line_id, "product_id": line["product_id"], "batch_id": line["batch_id"], "qty": qty, "unit_cost_cents": line["unit_cost_cents"], "basis_amount": basis_amount, } )
            if sum(item["basis_amount"] for item in prepared) <= 0:
                if not fallback_quantity:
                    raise ApiError(422, "allocation basis must be greater than zero")
                for item in prepared:
                    item["basis_amount"] = item["qty"]
                basis = "quantity"
            allocations = allocate_cents( total_cents, [item["basis_amount"] for item in prepared] )
            landed_cost_id = self._insert(conn, 'procurement_landed_costs', { "org_id": ctx['org_id'], "goods_receipt_id": receipt_id, "purchase_order_id": purchase_order_id, "supplier_id": supplier_id,
                                 "title": clean_text(body.get('title'), 'title', max_len=200), "category": category, "allocation_basis": basis, "total_cents": total_cents,
                                 "reference": self._optional_text(body, 'reference', 120), "created_by": ctx['user_id'], })
            for item, allocated in zip(prepared, allocations):
                item["allocated_cents"] = allocated
                item["landed_unit_cost_cents"] = item.pop("unit_cost_cents") + int(round(allocated / item["qty"]))
            self._insert_lines(conn, "procurement_landed_cost_lines", ctx["org_id"], "landed_cost_id", landed_cost_id, prepared)
            self._audit(conn, ctx, "procurement.landed_cost.allocated", "procurement_landed_cost", landed_cost_id, {"basis": basis, "total_cents": total_cents, "lines": len(prepared), "goods_receipt_id": receipt_id})
        return self.landed_cost_detail(ctx, landed_cost_id)

    def landed_cost_detail(self, ctx, landed_cost_id):
        landed = self._detail_row(ctx, """SELECT l.*,s.name AS supplier_name FROM procurement_landed_costs l LEFT JOIN suppliers s ON s.id=l.supplier_id AND s.org_id=l.org_id WHERE l.org_id=? AND l.id=?""",
            landed_cost_id, "landed cost")
        landed["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name,rl.unit_cost_cents,rl.qty_accepted FROM procurement_landed_cost_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id
            JOIN procurement_goods_receipt_lines rl ON rl.id=l.receipt_line_id AND rl.org_id=l.org_id WHERE l.org_id=? AND l.landed_cost_id=? ORDER BY l.id""", (ctx["org_id"], landed_cost_id))
        landed["allocated_cents"] = sum(line["allocated_cents"] for line in landed["lines"])
        return landed

    def apply_landed_cost(self, ctx, landed_cost_id, body):
        self._require(ctx, "manager", "write")
        updated_batches = []
        skipped_batches = []
        with self.db.tx() as conn:
            landed = self._row_conn( conn, "procurement_landed_costs", ctx["org_id"], landed_cost_id, "landed cost" )
            if landed["status"] != "allocated":
                raise ApiError(409, "only an allocated landed cost can be applied")
            lines = conn.execute( "SELECT * FROM procurement_landed_cost_lines WHERE org_id=? AND landed_cost_id=? ORDER BY id", (ctx["org_id"], landed_cost_id), ).fetchall()
            for line in lines:
                batch_id = line["batch_id"]
                if not batch_id:
                    skipped_batches.append(None)
                    continue
                on_hand = conn.execute( "SELECT COALESCE(SUM(delta),0) FROM movements WHERE org_id=? AND batch_id=?", (ctx["org_id"], batch_id), ).fetchone()[0]
                receipt_lines_for_batch = conn.execute( """SELECT COUNT(*) FROM procurement_goods_receipt_lines WHERE org_id=? AND batch_id=? AND qty_accepted>0""", (ctx["org_id"], batch_id), ).fetchone()[0]
                if int(on_hand) == line["qty"] and receipt_lines_for_batch == 1:
                    conn.execute( "UPDATE batches SET cost_cents=? WHERE org_id=? AND id=?", (line["landed_unit_cost_cents"], ctx["org_id"], batch_id), )
                    conn.execute( """UPDATE procurement_landed_cost_lines SET batch_cost_updated=1 WHERE org_id=? AND id=?""", (ctx["org_id"], line["id"]), )
                    updated_batches.append(batch_id)
                else:
                    skipped_batches.append(batch_id)
            conn.execute( """UPDATE procurement_landed_costs SET status='applied',applied_by=?,applied_at=?, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                (ctx["user_id"], _now_text(), _now_text(), ctx["org_id"], landed_cost_id), )
            self._audit(conn, ctx, "procurement.landed_cost.applied", "procurement_landed_cost", landed_cost_id, {"updated_batches": updated_batches, "skipped_batches": skipped_batches})
        result = self.landed_cost_detail(ctx, landed_cost_id)
        result["updated_batches"] = updated_batches
        result["skipped_batches"] = skipped_batches
        return result

    def void_landed_cost(self, ctx, landed_cost_id, body):
        return self._transition(ctx, "procurement_landed_costs", landed_cost_id, "landed cost", "manager", ("allocated",), {"status": "void"}, "procurement.landed_cost.voided", self.landed_cost_detail,
            audit_details={"reason": self._optional_text(body, "reason", 500)}, error="only an unapplied landed cost can be voided")

    # ==================================================================
    # Supplier returns and debit notes
    # ==================================================================
    def create_supplier_return(self, ctx, body):
        self._require(ctx, "staff", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        warehouse_id = clean_int(body.get("warehouse_id"), "warehouse_id", 1)
        purchase_order_id = self._optional_id(body, "purchase_order_id")
        goods_receipt_id = self._optional_id(body, "goods_receipt_id")
        reason = clean_text(body.get("reason"), "reason", max_len=1000)
        with self.db.tx() as conn:
            self._active_row_conn(conn, "suppliers", ctx["org_id"], supplier_id, "supplier")
            self._active_row_conn(conn, "warehouses", ctx["org_id"], warehouse_id, "warehouse")
            if purchase_order_id:
                order = self._row_conn( conn, "purchase_orders", ctx["org_id"], purchase_order_id, "purchase order" )
                if order["supplier_id"] != supplier_id or order["warehouse_id"] != warehouse_id:
                    raise ApiError(422, "return supplier or warehouse does not match the purchase order")
            if goods_receipt_id:
                receipt = self._row_conn( conn, "procurement_goods_receipts", ctx["org_id"], goods_receipt_id, "goods receipt" )
                if receipt["supplier_id"] != supplier_id or receipt["warehouse_id"] != warehouse_id:
                    raise ApiError(422, "return supplier or warehouse does not match the receipt")
                if purchase_order_id and receipt["purchase_order_id"] != purchase_order_id:
                    raise ApiError(422, "receipt purchase order does not match")
                purchase_order_id = purchase_order_id or receipt["purchase_order_id"]
            balances = { batch["id"]: batch for batch in self.app.batch_balances(conn, ctx["org_id"], warehouse_id=warehouse_id) }
            prepared = []
            seen_stock = {}
            seen_quarantine = {}
            goods_total = 0
            for line in self._lines(body):
                source_type = self._choice(line, "source_type", ("stock", "quarantine"), "stock")
                qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
                batch_id = self._optional_id(line, "batch_id")
                receipt_line_id = self._optional_id(line, "receipt_line_id")
                product_id = self._optional_id(line, "product_id")
                unit_cost = line.get("unit_cost_cents")
                if source_type == "quarantine":
                    if not receipt_line_id:
                        raise ApiError(422, "receipt_line_id is required for a quarantine return")
                    receipt_line = conn.execute( """SELECT rl.*,r.supplier_id,r.warehouse_id,r.purchase_order_id FROM procurement_goods_receipt_lines rl JOIN procurement_goods_receipts r
                             ON r.id=rl.receipt_id AND r.org_id=rl.org_id WHERE rl.org_id=? AND rl.id=? AND r.status<>'cancelled'""", (ctx["org_id"], receipt_line_id), ).fetchone()
                    if not receipt_line:
                        raise ApiError(404, "receipt line not found")
                    if receipt_line["supplier_id"] != supplier_id or receipt_line["warehouse_id"] != warehouse_id:
                        raise ApiError(422, "quarantine supplier or warehouse does not match")
                    if goods_receipt_id and receipt_line["receipt_id"] != goods_receipt_id:
                        raise ApiError(422, "receipt line belongs to another receipt")
                    goods_receipt_id = goods_receipt_id or receipt_line["receipt_id"]
                    purchase_order_id = purchase_order_id or receipt_line["purchase_order_id"]
                    product_id = receipt_line["product_id"]
                    batch_id = None
                    if unit_cost is None:
                        unit_cost = receipt_line["unit_cost_cents"]
                    seen_quarantine[receipt_line_id] = seen_quarantine.get(receipt_line_id, 0) + qty
                    if seen_quarantine[receipt_line_id] > receipt_line["qty_quarantined"]:
                        raise ApiError(409, "return quantity exceeds quarantined quantity")
                else:
                    if receipt_line_id:
                        receipt_line = conn.execute( """SELECT rl.*,r.supplier_id,r.warehouse_id,r.purchase_order_id FROM procurement_goods_receipt_lines rl JOIN procurement_goods_receipts r
                                 ON r.id=rl.receipt_id AND r.org_id=rl.org_id WHERE rl.org_id=? AND rl.id=?""", (ctx["org_id"], receipt_line_id), ).fetchone()
                        if not receipt_line:
                            raise ApiError(404, "receipt line not found")
                        if receipt_line["supplier_id"] != supplier_id:
                            raise ApiError(422, "receipt line supplier does not match")
                        product_id = receipt_line["product_id"]
                        batch_id = batch_id or receipt_line["batch_id"]
                        if unit_cost is None:
                            unit_cost = receipt_line["unit_cost_cents"]
                        goods_receipt_id = goods_receipt_id or receipt_line["receipt_id"]
                        purchase_order_id = purchase_order_id or receipt_line["purchase_order_id"]
                    if not batch_id:
                        raise ApiError(422, "batch_id is required for a stock return")
                    batch = balances.get(batch_id)
                    if not batch:
                        raise ApiError(404, "batch not found in warehouse")
                    if product_id and product_id != batch["product_id"]:
                        raise ApiError(422, "batch product does not match")
                    product_id = batch["product_id"]
                    if unit_cost is None:
                        unit_cost = batch["cost_cents"]
                    seen_stock[batch_id] = seen_stock.get(batch_id, 0) + qty
                    if seen_stock[batch_id] > batch["available"]:
                        raise ApiError(409, "return quantity exceeds available stock")
                unit_cost = clean_int(unit_cost, "unit_cost_cents", 0)
                line_total = qty * unit_cost
                goods_total += line_total
                prepared.append( { "product_id": product_id, "batch_id": batch_id, "receipt_line_id": receipt_line_id, "source_type": source_type, "qty": qty, "unit_cost_cents": unit_cost, "line_total_cents": line_total,
                        "reason": self._optional_text(line, "reason", 500), } )
            tax_bps = clean_int( body.get("tax_bps", self._org_tax_bps(conn, ctx["org_id"])), "tax_bps", 0, 10000, )
            tax_cents = _bps_amount(goods_total, tax_bps)
            return_id = self._insert(conn, 'procurement_supplier_returns', { "org_id": ctx['org_id'], "supplier_id": supplier_id, "warehouse_id": warehouse_id, "purchase_order_id": purchase_order_id,
                            "goods_receipt_id": goods_receipt_id, "reason": reason, "goods_total_cents": goods_total, "tax_bps": tax_bps, "tax_cents": tax_cents, "total_cents": goods_total + tax_cents,
                            "created_by": ctx['user_id'], })
            self._insert_lines(conn, "procurement_supplier_return_lines", ctx["org_id"], "return_id", return_id, prepared)
            self._audit(conn, ctx, "procurement.supplier_return.created", "procurement_supplier_return", return_id, {"supplier_id": supplier_id, "total_cents": goods_total + tax_cents, "lines": len(prepared)})
        return self.supplier_return_detail(ctx, return_id)

    def supplier_return_detail(self, ctx, return_id):
        supplier_return = self._detail_row(ctx, """SELECT r.*,s.name AS supplier_name,w.name AS warehouse_name FROM procurement_supplier_returns r JOIN suppliers s ON s.id=r.supplier_id AND s.org_id=r.org_id
            JOIN warehouses w ON w.id=r.warehouse_id AND w.org_id=r.org_id WHERE r.org_id=? AND r.id=?""", return_id, "supplier return")
        supplier_return["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name,b.lot FROM procurement_supplier_return_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id
            LEFT JOIN batches b ON b.id=l.batch_id AND b.org_id=l.org_id WHERE l.org_id=? AND l.return_id=? ORDER BY l.id""", (ctx["org_id"], return_id))
        supplier_return["debit_note"] = self.db.one("SELECT * FROM procurement_debit_notes WHERE org_id=? AND id=?", (ctx["org_id"], supplier_return["debit_note_id"])) if supplier_return["debit_note_id"] else None
        return supplier_return

    def approve_supplier_return(self, ctx, return_id, body):
        def guard(conn, row):
            if row["created_by"] == ctx["user_id"]: raise ApiError(403, "return creator cannot approve their own return")
        return self._transition(ctx, "procurement_supplier_returns", return_id, "supplier return", "manager", ("draft",), {"status": "approved", "approved_by": ctx["user_id"], "approved_at": _now_text()},
            "procurement.supplier_return.approved", self.supplier_return_detail, guard=guard, audit_details={"note": self._optional_text(body, "note", 500)}, error="only a draft supplier return can be approved")

    def _issue_debit_note_conn(self, conn, ctx, supplier_return, body):
        if supplier_return["debit_note_id"]:
            raise ApiError(409, "debit note already exists for this return")
        reference = self._optional_text(body, "reference", 120)
        if not reference:
            reference = "DN" + str(supplier_return["id"]) + secrets.token_hex(3).upper()
        issued_date = _parse_day(body.get("issued_date"), "issued_date") or _today()
        due_date = _parse_day(body.get("due_date"), "due_date")
        if due_date and due_date < issued_date:
            raise ApiError(422, "due date cannot be before issued date")
        try:
            debit_note_id = self._insert(conn, 'procurement_debit_notes', { "org_id": ctx['org_id'], "supplier_id": supplier_return['supplier_id'], "return_id": supplier_return['id'],
                                "purchase_order_id": supplier_return['purchase_order_id'], "reference": reference, "goods_cents": supplier_return['goods_total_cents'], "tax_cents": supplier_return['tax_cents'],
                                "total_cents": supplier_return['total_cents'], "issued_date": issued_date.isoformat(), "due_date": due_date.isoformat() if due_date else None,
                                "notes": self._optional_text(body, 'notes', 1000), "created_by": ctx['user_id'], })
        except sqlite3.IntegrityError:
            raise ApiError(409, "debit note reference already exists")
        conn.execute( """UPDATE procurement_supplier_returns SET debit_note_id=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (debit_note_id, _now_text(), ctx["org_id"], supplier_return["id"]), )
        self._audit(conn, ctx, "procurement.debit_note.issued", "procurement_debit_note", debit_note_id, {"return_id": supplier_return["id"], "reference": reference, "total_cents": supplier_return["total_cents"]})
        return debit_note_id

    def ship_supplier_return(self, ctx, return_id, body):
        self._require(ctx, "staff", "write")
        issue_debit_note = self._flag(body, "issue_debit_note", True)
        debit_note_id = None
        with self.db.tx() as conn:
            supplier_return = self._row_conn( conn, "procurement_supplier_returns", ctx["org_id"], return_id, "supplier return" )
            if supplier_return["status"] != "approved":
                raise ApiError(409, "only an approved supplier return can ship")
            lines = conn.execute( "SELECT * FROM procurement_supplier_return_lines WHERE org_id=? AND return_id=? ORDER BY id", (ctx["org_id"], return_id), ).fetchall()
            balances = { batch["id"]: batch for batch in self.app.batch_balances( conn, ctx["org_id"], warehouse_id=supplier_return["warehouse_id"] ) }
            for line in lines:
                if line["source_type"] == "stock":
                    batch = balances.get(line["batch_id"])
                    if not batch or batch["available"] < line["qty"]:
                        raise ApiError(409, "not enough available stock for supplier return")
                    self.app.move_stock( conn, ctx, line["product_id"], supplier_return["warehouse_id"], line["batch_id"], -line["qty"], "supplier_return", "procurement_supplier_return", return_id,
                        supplier_return["reason"], )
                    batch["available"] -= line["qty"]
                else:
                    receipt_line = conn.execute( """SELECT * FROM procurement_goods_receipt_lines WHERE org_id=? AND id=?""", (ctx["org_id"], line["receipt_line_id"]), ).fetchone()
                    if not receipt_line or receipt_line["qty_quarantined"] < line["qty"]:
                        raise ApiError(409, "not enough quarantined stock for supplier return")
                    conn.execute( """UPDATE procurement_goods_receipt_lines SET qty_quarantined=qty_quarantined-?, qty_returned=qty_returned+?,updated_at=? WHERE org_id=? AND id=?""",
                        (line["qty"], line["qty"], _now_text(), ctx["org_id"], line["receipt_line_id"]), )
                    self._receipt_status_conn(conn, ctx["org_id"], receipt_line["receipt_id"])
            conn.execute( """UPDATE procurement_supplier_returns SET status='shipped',shipped_by=?,shipped_at=?, version=version+1,updated_at=? WHERE org_id=? AND id=?""",
                (ctx["user_id"], _now_text(), _now_text(), ctx["org_id"], return_id), )
            self._audit(conn, ctx, "procurement.supplier_return.shipped", "procurement_supplier_return", return_id, {"total_cents": supplier_return["total_cents"]})
            if issue_debit_note:
                refreshed = self._row_conn( conn, "procurement_supplier_returns", ctx["org_id"], return_id, "supplier return" )
                debit_note_id = self._issue_debit_note_conn(conn, ctx, refreshed, body)
        result = self.supplier_return_detail(ctx, return_id)
        result["issued_debit_note_id"] = debit_note_id
        return result

    def cancel_supplier_return(self, ctx, return_id, body):
        return self._transition(ctx, "procurement_supplier_returns", return_id, "supplier return", "manager", ("draft", "approved"), {"status": "cancelled"}, "procurement.supplier_return.cancelled",
            self.supplier_return_detail, audit_details={"reason": self._optional_text(body, "reason", 500)}, error="supplier return cannot be cancelled now")

    def issue_debit_note_for_return(self, ctx, return_id, body):
        self._require(ctx, "staff", "write")
        with self.db.tx() as conn:
            supplier_return = self._row_conn( conn, "procurement_supplier_returns", ctx["org_id"], return_id, "supplier return" )
            if supplier_return["status"] != "shipped":
                raise ApiError(409, "debit note needs a shipped supplier return")
            debit_note_id = self._issue_debit_note_conn(conn, ctx, supplier_return, body)
        return self.debit_note_detail(ctx, debit_note_id)

    def debit_note_detail(self, ctx, debit_note_id):
        return self._detail_row(ctx, """SELECT d.*,s.name AS supplier_name FROM procurement_debit_notes d JOIN suppliers s ON s.id=d.supplier_id AND s.org_id=d.org_id WHERE d.org_id=? AND d.id=?""",
            debit_note_id, "debit note")

    def settle_debit_note(self, ctx, debit_note_id, body):
        reference = clean_text(body.get("settlement_reference"), "settlement_reference", max_len=160)
        return self._transition(ctx, "procurement_debit_notes", debit_note_id, "debit note", "staff", ("issued",),
            {"status": "settled", "settlement_reference": reference, "settled_by": ctx["user_id"], "settled_at": _now_text()}, "procurement.debit_note.settled", self.debit_note_detail,
            audit_details={"settlement_reference": reference}, error="only an issued debit note can be settled")

    def void_debit_note(self, ctx, debit_note_id, body):
        return self._transition(ctx, "procurement_debit_notes", debit_note_id, "debit note", "manager", ("issued",), {"status": "void"}, "procurement.debit_note.voided", self.debit_note_detail,
            audit_details={"reason": self._optional_text(body, "reason", 500)}, error="only an issued debit note can be voided")

    # ==================================================================
    # Supplier bills and three way matching
    # ==================================================================
    def create_supplier_bill(self, ctx, body):
        self._require(ctx, "staff", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        purchase_order_id = clean_int(body.get("purchase_order_id"), "purchase_order_id", 1)
        reference = clean_text(body.get("reference"), "reference", max_len=160)
        bill_date = _parse_day(body.get("bill_date"), "bill_date") or _today()
        due_date = _parse_day(body.get("due_date"), "due_date")
        if due_date and due_date < bill_date:
            raise ApiError(422, "due date cannot be before bill date")
        freight_cents = clean_int(body.get("freight_cents", 0), "freight_cents", 0)
        tax_cents = clean_int(body.get("tax_cents", 0), "tax_cents", 0)
        try:
            with self.db.tx() as conn:
                order = self._row_conn( conn, "purchase_orders", ctx["org_id"], purchase_order_id, "purchase order" )
                if order["supplier_id"] != supplier_id:
                    raise ApiError(422, "bill supplier does not match the purchase order")
                if order["status"] == "cancelled":
                    raise ApiError(409, "cancelled purchase order cannot take a bill")
                prepared = []
                seen = set()
                goods_subtotal = 0
                for line in self._lines(body):
                    purchase_line_id = self._optional_id(line, "purchase_line_id")
                    product_id = self._optional_id(line, "product_id")
                    purchase_line = self._purchase_line_conn(conn, ctx["org_id"], purchase_order_id, purchase_line_id, product_id)
                    if purchase_line["id"] in seen:
                        raise ApiError(422, "purchase line appears more than once")
                    seen.add(purchase_line["id"])
                    qty = clean_int(line.get("qty"), "qty", 1, 1_000_000)
                    unit_cost = clean_int( line.get("unit_cost_cents", purchase_line["unit_cost_cents"]), "unit_cost_cents", 0, )
                    line_total = qty * unit_cost
                    goods_subtotal += line_total
                    prepared.append( { "purchase_line_id": purchase_line["id"], "product_id": purchase_line["product_id"], "qty": qty, "unit_cost_cents": unit_cost, "line_total_cents": line_total, } )
                total_cents = goods_subtotal + freight_cents + tax_cents
                if "total_cents" in body:
                    supplied_total = clean_int(body.get("total_cents"), "total_cents", 0)
                    if supplied_total != total_cents:
                        raise ApiError(422, "bill total does not equal goods plus freight plus tax")
                bill_id = self._insert(conn, 'procurement_supplier_bills', { "org_id": ctx['org_id'], "supplier_id": supplier_id, "purchase_order_id": purchase_order_id, "reference": reference,
                              "bill_date": bill_date.isoformat(), "due_date": due_date.isoformat() if due_date else None, "goods_subtotal_cents": goods_subtotal, "freight_cents": freight_cents, "tax_cents": tax_cents,
                              "total_cents": total_cents, "notes": self._optional_text(body, 'notes', 1000), "created_by": ctx['user_id'], })
                self._insert_lines(conn, "procurement_supplier_bill_lines", ctx["org_id"], "bill_id", bill_id, prepared)
                self._audit(conn, ctx, "procurement.supplier_bill.created", "procurement_supplier_bill", bill_id, {"supplier_id": supplier_id, "purchase_order_id": purchase_order_id,
                             "reference": reference, "total_cents": total_cents})
        except sqlite3.IntegrityError:
            raise ApiError(409, "bill reference already exists for this supplier")
        return self.supplier_bill_detail(ctx, bill_id)

    def supplier_bill_detail(self, ctx, bill_id):
        bill = self._detail_row(ctx, """SELECT b.*,s.name AS supplier_name FROM procurement_supplier_bills b JOIN suppliers s ON s.id=b.supplier_id AND s.org_id=b.org_id WHERE b.org_id=? AND b.id=?""",
            bill_id, "supplier bill")
        bill["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name,pl.qty_ordered, pl.qty_received AS accepted_qty,pl.unit_cost_cents AS purchase_unit_cost_cents
            FROM procurement_supplier_bill_lines l JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id JOIN purchase_lines pl ON pl.id=l.purchase_line_id AND pl.org_id=l.org_id
            WHERE l.org_id=? AND l.bill_id=? ORDER BY l.id""", (ctx["org_id"], bill_id))
        bill["latest_match"] = self.db.one("SELECT * FROM procurement_three_way_matches WHERE org_id=? AND bill_id=? ORDER BY id DESC LIMIT 1", (ctx["org_id"], bill_id))
        return bill

    def void_supplier_bill(self, ctx, bill_id, body):
        return self._transition(ctx, "procurement_supplier_bills", bill_id, "supplier bill", "manager", ("received", "matched", "exception"), {"status": "void"}, "procurement.supplier_bill.voided",
            self.supplier_bill_detail, audit_details={"reason": self._optional_text(body, "reason", 500)}, error="supplier bill cannot be voided now")

    def match_supplier_bill(self, ctx, bill_id, body):
        self._require(ctx, "staff", "write")
        tolerance_cents = clean_int(body.get("tolerance_cents", 0), "tolerance_cents", 0)
        tolerance_bps = clean_int(body.get("tolerance_bps", 0), "tolerance_bps", 0, 10000)
        with self.db.tx() as conn:
            bill = self._row_conn( conn, "procurement_supplier_bills", ctx["org_id"], bill_id, "supplier bill" )
            if bill["status"] in ("approved_for_payment", "void"):
                raise ApiError(409, "supplier bill cannot be matched now")
            order = self._row_conn( conn, "purchase_orders", ctx["org_id"], bill["purchase_order_id"], "purchase order" )
            link = conn.execute( """SELECT * FROM procurement_purchase_order_links WHERE org_id=? AND purchase_order_id=?""", (ctx["org_id"], order["id"]), ).fetchone()
            order_freight = int(link["freight_cents"]) if link else 0
            order_tax_bps = ( int(link["tax_bps"]) if link and link["tax_bps"] is not None else self._org_tax_bps(conn, ctx["org_id"]) )
            bill_lines = conn.execute( "SELECT * FROM procurement_supplier_bill_lines WHERE org_id=? AND bill_id=? ORDER BY id", (ctx["org_id"], bill_id), ).fetchall()
            purchase_lines = { row["id"]: dict(row) for row in conn.execute( "SELECT * FROM purchase_lines WHERE org_id=? AND purchase_order_id=?", (ctx["org_id"], order["id"]), ).fetchall() }
            receipt_value = sum( line["qty_received"] * line["unit_cost_cents"] for line in purchase_lines.values() )
            order_goods_value = sum( line["qty_ordered"] * line["unit_cost_cents"] for line in purchase_lines.values() )
            expected_goods = 0
            billed_goods_at_order_price = 0
            line_results = []
            has_exception = False
            for bill_line in bill_lines:
                purchase_line = purchase_lines[bill_line["purchase_line_id"]]
                accepted_qty = purchase_line["qty_received"]
                billed_qty = bill_line["qty"]
                payable_qty = min(billed_qty, accepted_qty)
                expected_goods += payable_qty * purchase_line["unit_cost_cents"]
                billed_goods_at_order_price += billed_qty * purchase_line["unit_cost_cents"]
                price_variance = billed_qty * ( bill_line["unit_cost_cents"] - purchase_line["unit_cost_cents"] )
                quantity_variance = billed_qty - accepted_qty
                if quantity_variance > 0:
                    line_status = "billed_more_than_accepted"
                    has_exception = True
                elif price_variance != 0:
                    line_status = "price_variance"
                elif billed_qty < accepted_qty:
                    line_status = "partly_billed"
                else:
                    line_status = "matched"
                line_results.append( { "purchase_line_id": purchase_line["id"], "product_id": purchase_line["product_id"], "ordered_qty": purchase_line["qty_ordered"], "accepted_qty": accepted_qty,
                        "billed_qty": billed_qty, "purchase_unit_cost_cents": purchase_line["unit_cost_cents"], "bill_unit_cost_cents": bill_line["unit_cost_cents"], "price_variance_cents": price_variance,
                        "quantity_variance": quantity_variance, "status": line_status, } )
            if order_goods_value:
                expected_freight = int( round(order_freight * billed_goods_at_order_price / order_goods_value) )
            else:
                expected_freight = order_freight
            expected_tax = _bps_amount(expected_goods + expected_freight, order_tax_bps)
            expected_total = expected_goods + expected_freight + expected_tax
            variance = bill["total_cents"] - expected_total
            allowed_tolerance = tolerance_cents + _bps_amount(expected_total, tolerance_bps)
            if abs(variance) > allowed_tolerance:
                has_exception = True
            if any(abs(line["price_variance_cents"]) > allowed_tolerance for line in line_results):
                has_exception = True
            debit_notes = conn.execute( """SELECT COALESCE(SUM(total_cents),0) FROM procurement_debit_notes WHERE org_id=? AND purchase_order_id=? AND status='issued'""", (ctx["org_id"], order["id"]), ).fetchone()[0]
            status = "exception" if has_exception else "matched"
            match_id = self._insert(conn, 'procurement_three_way_matches', { "org_id": ctx['org_id'], "purchase_order_id": order['id'], "bill_id": bill_id, "status": status,
                           "purchase_order_total_cents": order['total_cents'], "receipt_value_cents": receipt_value, "bill_total_cents": bill['total_cents'], "expected_total_cents": expected_total,
                           "variance_cents": variance, "debit_notes_cents": int(debit_notes), "net_payable_cents": max(bill['total_cents'] - int(debit_notes), 0), "tolerance_cents": tolerance_cents,
                           "tolerance_bps": tolerance_bps, "notes": self._optional_text(body, 'notes', 1000), "matched_by": ctx['user_id'], })
            self._insert_lines(conn, "procurement_three_way_match_lines", ctx["org_id"], "match_id", match_id, line_results)
            conn.execute( """UPDATE procurement_supplier_bills SET status=?,version=version+1,updated_at=? WHERE org_id=? AND id=?""", (status, _now_text(), ctx["org_id"], bill_id), )
            self._audit(conn, ctx, "procurement.supplier_bill.matched", "procurement_three_way_match", match_id, {"bill_id": bill_id, "status": status, "variance_cents": variance, "expected_total_cents": expected_total})
        result = self.three_way_match_detail(ctx, match_id)
        result["expected_freight_cents"] = expected_freight
        result["expected_tax_cents"] = expected_tax
        result["allowed_tolerance_cents"] = allowed_tolerance
        return result

    def three_way_match_detail(self, ctx, match_id):
        match = self._detail_row(ctx, """SELECT m.*,b.reference AS bill_reference,b.status AS bill_status,s.name AS supplier_name
            FROM procurement_three_way_matches m JOIN procurement_supplier_bills b ON b.id=m.bill_id AND b.org_id=m.org_id JOIN suppliers s ON s.id=b.supplier_id AND s.org_id=b.org_id WHERE m.org_id=? AND m.id=?""",
            match_id, "three way match")
        match["lines"] = self.db.query("""SELECT l.*,p.sku,p.name AS product_name FROM procurement_three_way_match_lines l
            JOIN products p ON p.id=l.product_id AND p.org_id=l.org_id WHERE l.org_id=? AND l.match_id=? ORDER BY l.id""", (ctx["org_id"], match_id))
        return match

    def approve_match_override(self, ctx, match_id, body):
        self._require(ctx, "manager", "write")
        reason = clean_text(body.get("reason"), "reason", max_len=1000)
        with self.db.tx() as conn:
            match = self._row_conn( conn, "procurement_three_way_matches", ctx["org_id"], match_id, "three way match" )
            if match["status"] != "exception":
                raise ApiError(409, "only an exception match can be overridden")
            bill = self._row_conn( conn, "procurement_supplier_bills", ctx["org_id"], match["bill_id"], "supplier bill" )
            if ctx["user_id"] in (bill["created_by"], match["matched_by"]):
                raise ApiError(403, "bill creator or matcher cannot override this match")
            latest = conn.execute( """SELECT MAX(id) FROM procurement_three_way_matches WHERE org_id=? AND bill_id=?""", (ctx["org_id"], bill["id"]), ).fetchone()[0]
            if latest != match_id:
                raise ApiError(409, "a newer match exists for this bill")
            conn.execute( """UPDATE procurement_three_way_matches SET status='approved_override',override_by=?,override_reason=?, updated_at=? WHERE org_id=? AND id=?""",
                (ctx["user_id"], reason, _now_text(), ctx["org_id"], match_id), )
            conn.execute( """UPDATE procurement_supplier_bills SET status='approved_for_payment',version=version+1,updated_at=? WHERE org_id=? AND id=?""", (_now_text(), ctx["org_id"], bill["id"]), )
            self._audit(conn, ctx, "procurement.three_way_match.override_approved", "procurement_three_way_match", match_id, {"bill_id": bill["id"], "reason": reason})
        return self.three_way_match_detail(ctx, match_id)

    # ==================================================================
    # Supplier scorecards and dashboard
    # ==================================================================
    def _scorecard_period(self, query=None, body=None):
        query = query or {}
        body = body or {}
        period_from = _parse_day( body.get("period_from") or self._query_value(query, "period_from"), "period_from", )
        period_to = _parse_day( body.get("period_to") or self._query_value(query, "period_to"), "period_to", )
        if period_from and period_to and period_to < period_from:
            raise ApiError(422, "period end cannot be before period start")
        return period_from, period_to

    @staticmethod
    def _period_clause(column, period_from, period_to):
        clauses = []
        params = []
        if period_from:
            clauses.append("substr(%s,1,10)>=?" % column)
            params.append(period_from.isoformat())
        if period_to:
            clauses.append("substr(%s,1,10)<=?" % column)
            params.append(period_to.isoformat())
        return clauses, params

    def _supplier_scorecard_data(self, ctx, supplier, period_from, period_to):
        org_id, supplier_id = ctx["org_id"], supplier["id"]
        def clause(column):
            return self._period_clause(column, period_from, period_to)
        po_clauses, po_params = clause("o.created_at")
        receipt_clauses, receipt_params = clause("r.received_date")
        quote_clauses, quote_params = clause("q.quoted_date")
        bill_clauses, bill_params = clause("b.bill_date")
        receipt_where = " AND ".join(["r.org_id=?", "r.supplier_id=?", "r.status<>'cancelled'"] + receipt_clauses)
        receipt_params = [org_id, supplier_id] + receipt_params
        first_receipt = ("SELECT purchase_order_id,MIN(received_date) AS first_date FROM procurement_goods_receipts r " "WHERE " + receipt_where + " AND r.purchase_order_id IS NOT NULL GROUP BY purchase_order_id")
        order_where = " AND ".join(["o.org_id=?", "o.supplier_id=?", "o.status<>'cancelled'"] + po_clauses)
        orders = self.db.one( """SELECT COUNT(*) AS orders,COALESCE(SUM(o.total_cents),0) AS ordered_value,
                      AVG(CASE WHEN fr.first_date IS NOT NULL THEN MAX(julianday(fr.first_date)-julianday(substr(o.created_at,1,10)),0) END) AS average_lead,
                      SUM(CASE WHEN fr.first_date IS NOT NULL THEN 1 ELSE 0 END) AS lead_samples, SUM(CASE WHEN o.expected_date IS NOT NULL AND fr.first_date IS NOT NULL THEN 1 ELSE 0 END) AS expected_count,
                      SUM(CASE WHEN o.expected_date IS NOT NULL AND fr.first_date<=o.expected_date THEN 1 ELSE 0 END) AS on_time_count
               FROM purchase_orders o LEFT JOIN (""" + first_receipt + """) fr ON fr.purchase_order_id=o.id WHERE """ + order_where, receipt_params + [org_id, supplier_id] + po_params)
        receipt_totals = self.db.one( """SELECT COUNT(DISTINCT r.id) AS receipts,COALESCE(SUM(rl.qty_accepted),0) AS accepted,
                      COALESCE(SUM(rl.qty_rejected),0) AS rejected,COALESCE(SUM(rl.qty_quarantined),0) AS quarantined, COALESCE(SUM(rl.qty_returned),0) AS returned
               FROM procurement_goods_receipts r LEFT JOIN procurement_goods_receipt_lines rl ON rl.receipt_id=r.id AND rl.org_id=r.org_id WHERE """ + receipt_where, receipt_params)
        inspection_totals = self.db.one( """SELECT COALESCE(SUM(i.sampled_qty),0) AS sampled,COALESCE(SUM(i.defect_qty),0) AS defects
               FROM procurement_inspections i JOIN procurement_goods_receipts r ON r.id=i.receipt_id AND r.org_id=i.org_id WHERE """ + receipt_where, receipt_params)
        accepted, rejected = int(receipt_totals["accepted"]), int(receipt_totals["rejected"])
        quarantined, returned = int(receipt_totals["quarantined"]), int(receipt_totals["returned"])
        quality_rate = _rate_bps(accepted, accepted + rejected + quarantined + returned)
        sampled, defects = int(inspection_totals["sampled"]), int(inspection_totals["defects"])
        defect_rate = _rate_bps(defects, sampled)
        average_lead = round(orders["average_lead"], 2) if orders["average_lead"] is not None else None
        on_time_rate = _rate_bps(int(orders["on_time_count"] or 0), int(orders["expected_count"] or 0))
        quote_where = " AND ".join(["q.org_id=?", "q.supplier_id=?", "q.status<>'withdrawn'"] + quote_clauses)
        quotes = self.db.one( """SELECT COUNT(*) AS quotes,SUM(CASE WHEN q.status='accepted' THEN 1 ELSE 0 END) AS won FROM procurement_supplier_quotes q WHERE """ + quote_where, [org_id, supplier_id] + quote_params)
        premium = self.db.one( """SELECT COALESCE(SUM(l.qty*(l.unit_cost_cents-lowest.unit_cost)),0) AS numerator, COALESCE(SUM(l.qty*lowest.unit_cost),0) AS denominator FROM procurement_supplier_quote_lines l
               JOIN procurement_supplier_quotes q ON q.id=l.quote_id AND q.org_id=l.org_id JOIN (SELECT other.rfq_line_id,MIN(other.unit_cost_cents) AS unit_cost FROM procurement_supplier_quote_lines other
                     JOIN procurement_supplier_quotes oq ON oq.id=other.quote_id AND oq.org_id=other.org_id WHERE other.org_id=? AND oq.status<>'withdrawn' GROUP BY other.rfq_line_id) lowest
                 ON lowest.rfq_line_id=l.rfq_line_id WHERE """ + quote_where.replace("q.org_id=?", "l.org_id=?") + " AND lowest.unit_cost>0", [org_id, org_id, supplier_id] + quote_params)
        price_premium = _rate_bps(int(premium["numerator"]), int(premium["denominator"]))
        bill_where = " AND ".join(["b.org_id=?", "b.supplier_id=?", "b.status<>'void'"] + bill_clauses)
        bills = self.db.one( """SELECT COUNT(*) AS bills,SUM(CASE WHEN b.status='exception' THEN 1 ELSE 0 END) AS exceptions FROM procurement_supplier_bills b WHERE """ + bill_where, [org_id, supplier_id] + bill_params)
        bill_count, bill_exceptions = int(bills["bills"]), int(bills["exceptions"] or 0)
        bill_accuracy = _rate_bps(bill_count - bill_exceptions, bill_count)
        quote_count, won_quotes = int(quotes["quotes"]), int(quotes["won"] or 0)
        quote_win_rate = _rate_bps(won_quotes, quote_count)
        returns = self.db.one( """SELECT COUNT(*) AS returns,COALESCE(SUM(total_cents),0) AS value FROM procurement_supplier_returns WHERE org_id=? AND supplier_id=? AND status='shipped'""", (org_id, supplier_id))
        debit = self.db.one( """SELECT COUNT(*) AS notes,COALESCE(SUM(total_cents),0) AS value, COALESCE(SUM(CASE WHEN status='issued' THEN total_cents ELSE 0 END),0) AS outstanding
               FROM procurement_debit_notes WHERE org_id=? AND supplier_id=? AND status IN ('issued','settled')""", (org_id, supplier_id))
        components = {}
        if quality_rate is not None:
            points = 40.0 * quality_rate / 10000.0
            if defect_rate is not None: points = points * 0.75 + 10.0 * (1.0 - defect_rate / 10000.0)
            components["quality"] = round(min(max(points, 0.0), 40.0), 2)
        if on_time_rate is not None or average_lead is not None:
            lead_points = 0.0 if average_lead is None else 10.0 if average_lead <= 3 else 0.0 if average_lead >= 30 else 10.0 * (30.0 - average_lead) / 27.0
            components["delivery"] = round(20.0 * (on_time_rate or 0) / 10000.0 + lead_points, 2)
        if price_premium is not None:
            components["price"] = round(20.0 / (1.0 + max(price_premium, 0) / 10000.0), 2)
        if bill_count or quote_count:
            components["compliance"] = round((5.0 * bill_accuracy / 10000.0 if bill_count else 2.5) + (5.0 * quote_win_rate / 10000.0 if quote_count else 2.5), 2)
        maximums = {"quality": 40.0, "delivery": 30.0, "price": 20.0, "compliance": 10.0}
        overall = round(100.0 * sum(components.values()) / sum(maximums[name] for name in components), 2) if components else None
        return { "supplier_id": supplier_id, "supplier_name": supplier["name"], "period_from": period_from.isoformat() if period_from else None, "period_to": period_to.isoformat() if period_to else None,
            "overall_score": overall, "overall_score_bps": int(round(overall * 100)) if overall is not None else None, "components": components, "component_maximums": maximums,
            "data_completeness_bps": _rate_bps(len(components), len(maximums)), "purchase_orders": int(orders["orders"]), "ordered_value_cents": int(orders["ordered_value"]),
            "goods_receipts": int(receipt_totals["receipts"]), "accepted_qty": accepted, "rejected_qty": rejected, "quarantined_qty": quarantined, "returned_qty": returned,
            "quality_rate_bps": quality_rate, "sampled_qty": sampled, "defect_qty": defects, "defect_rate_bps": defect_rate, "average_lead_time_days": average_lead, "lead_time_samples": int(orders["lead_samples"] or 0),
            "on_time_receipts": int(orders["on_time_count"] or 0), "expected_date_receipts": int(orders["expected_count"] or 0), "on_time_rate_bps": on_time_rate,
            "quotes": quote_count, "won_quotes": won_quotes, "quote_win_rate_bps": quote_win_rate, "price_premium_bps": price_premium, "supplier_bills": bill_count,
            "bill_exceptions": bill_exceptions, "bill_accuracy_bps": bill_accuracy, "shipped_returns": int(returns["returns"]), "return_value_cents": int(returns["value"]),
            "debit_notes": int(debit["notes"]), "debit_note_value_cents": int(debit["value"]), "outstanding_debit_notes_cents": int(debit["outstanding"]), }

    def supplier_scorecard(self, ctx, supplier_id, query):
        self._require(ctx, "viewer", "read")
        supplier = self._row("suppliers", ctx["org_id"], supplier_id, "supplier")
        period_from, period_to = self._scorecard_period(query=query)
        return self._supplier_scorecard_data(ctx, supplier, period_from, period_to)

    def list_scorecards(self, ctx, query):
        self._require(ctx, "viewer", "read")
        period_from, period_to = self._scorecard_period(query=query)
        suppliers = self.db.query( "SELECT * FROM suppliers WHERE org_id=? ORDER BY name,id", (ctx["org_id"],), )
        items = [ self._supplier_scorecard_data(ctx, supplier, period_from, period_to) for supplier in suppliers ]
        items.sort( key=lambda item: ( item["overall_score_bps"] is None, -(item["overall_score_bps"] or 0), item["supplier_name"].lower(), ) )
        for index, item in enumerate(items, start=1):
            item["rank"] = index
        return { "items": items, "total": len(items), "period_from": period_from.isoformat() if period_from else None, "period_to": period_to.isoformat() if period_to else None, "scoring": { "quality_points": 40,
                "delivery_points": 30, "price_points": 20, "compliance_points": 10, }, }

    def snapshot_scorecard(self, ctx, body):
        self._require(ctx, "manager", "write")
        supplier_id = clean_int(body.get("supplier_id"), "supplier_id", 1)
        supplier = self._row("suppliers", ctx["org_id"], supplier_id, "supplier")
        period_from, period_to = self._scorecard_period(body=body)
        scorecard = self._supplier_scorecard_data(ctx, supplier, period_from, period_to)
        with self.db.tx() as conn:
            snapshot_id = self._insert(conn, 'procurement_supplier_scorecards', { "org_id": ctx['org_id'], "supplier_id": supplier_id, "period_from": period_from.isoformat() if period_from else None,
                              "period_to": period_to.isoformat() if period_to else None, "overall_score_bps": scorecard['overall_score_bps'], "metrics_json": json.dumps(scorecard, sort_keys=True),
                              "created_by": ctx['user_id'], })
            self._audit(conn, ctx, "procurement.supplier_scorecard.snapshot", "procurement_supplier_scorecard", snapshot_id, {"supplier_id": supplier_id, "overall_score_bps": scorecard["overall_score_bps"]})
        scorecard["snapshot_id"] = snapshot_id
        return scorecard

    def dashboard(self, ctx):
        self._require(ctx, "viewer", "read")
        org_id = ctx["org_id"]
        row = self.db.one( """SELECT (SELECT COUNT(*) FROM procurement_requisitions WHERE org_id=? AND status='submitted') AS requisitions_awaiting_approval,
                (SELECT COUNT(*) FROM procurement_requisitions WHERE org_id=? AND status IN ('approved','sourcing')) AS approved_requisitions,
                (SELECT COUNT(*) FROM procurement_rfqs WHERE org_id=? AND status='open') AS open_rfqs, (SELECT COUNT(*) FROM procurement_supplier_quotes WHERE org_id=? AND status='submitted') AS submitted_quotes,
                (SELECT COUNT(*) FROM procurement_supplier_contracts WHERE org_id=? AND status='active') AS active_contracts,
                (SELECT COUNT(*) FROM procurement_contract_alerts WHERE org_id=? AND status='open') AS open_contract_alerts,
                (SELECT COUNT(*) FROM procurement_purchase_plans WHERE org_id=? AND status='generated') AS generated_plans,
                (SELECT COUNT(*) FROM procurement_purchase_plans WHERE org_id=? AND status IN ('approved','partly_converted')) AS approved_plans,
                (SELECT COALESCE(SUM(estimated_total_cents),0) FROM procurement_purchase_plans WHERE org_id=? AND status IN ('generated','approved','partly_converted')) AS planned_spend_cents,
                (SELECT COUNT(*) FROM procurement_goods_receipts WHERE org_id=? AND status IN ('awaiting_inspection','partly_inspected')) AS receipts_awaiting_inspection,
                (SELECT COUNT(*) FROM procurement_supplier_returns WHERE org_id=? AND status IN ('draft','approved')) AS open_supplier_returns,
                (SELECT COALESCE(SUM(total_cents),0) FROM procurement_debit_notes WHERE org_id=? AND status='issued') AS outstanding_debit_notes_cents,
                (SELECT COUNT(*) FROM procurement_supplier_bills WHERE org_id=? AND status='exception') AS supplier_bill_exceptions,
                (SELECT COUNT(*) FROM procurement_supplier_bills WHERE org_id=? AND status='received') AS supplier_bills_awaiting_match""", (org_id,) * 14)
        quarantine = self.db.one( """SELECT COALESCE(SUM(rl.qty_quarantined),0) AS qty, COALESCE(SUM(rl.qty_quarantined*rl.unit_cost_cents),0) AS value_cents FROM procurement_goods_receipt_lines rl
               JOIN procurement_goods_receipts r ON r.id=rl.receipt_id AND r.org_id=rl.org_id WHERE rl.org_id=? AND r.status<>'cancelled'""", (org_id,))
        expiring = self.expiring_contracts(ctx, {"within_days": ["30"]})
        result = {key: int(value or 0) for key, value in row.items()}
        result.update({"contracts_expiring_30_days": expiring["total"], "quarantined_qty": int(quarantine["qty"] or 0), "quarantine_value_cents": int(quarantine["value_cents"] or 0),
                       "expiring_contracts": expiring["items"][:20]})
        return result
