# Warehouse Operations

Warehouse Operations extends StockVault from stock records into physical warehouse execution. It covers zones, bins, putaway, picking waves, packing, shipments, serial numbers, kits, quality holds, recalls, cycle counting, replenishment and labour productivity.

The core StockVault records remain the source of truth for organisations, warehouses, products, batches, sales orders, reservations and the immutable stock ledger. Warehouse Operations adds location and execution state around those records. Every route is scoped to the signed in organisation. Every write is role checked and recorded in the audit trail. Stock changing work runs in one database transaction, so a failed validation leaves no partial movement behind.

## Integration contract

The parent application imports `SCHEMA` and `WarehouseOpsService` from `stockvault.warehouseops`. It may apply `SCHEMA` during database migration. Constructing the service also applies the schema safely because every table and index uses an existence guard.

The service receives the existing application object and uses its helpers for text validation, whole number validation, date validation, errors, audit entries, role checks, organisation scoped records, batch balances, stock movements and batch creation.

The router accepts the application calling order of method, path, query, body and context. It also accepts context first and keyword forms. Paths outside `/api/warehouseops` return `None`, which lets the parent router continue with its own routes. Warehouse paths return a status and data pair. Unknown warehouse paths raise the shared application error with status 404.

## Roles

* Viewer can read zones, bins, locations, tasks, shipments, reports and the dashboard.
* Staff can run daily warehouse work such as putaway, picking, packing, dispatch, serial transitions, kit orders, cycle count submission, replenishment and labour tasks.
* Manager can configure zones, bins, putaway rules, carriers, kits, cycle plans and replenishment rules. Manager approval also covers quality holds, recalls, cycle count approval, scrap and cancellations that need control.
* Token scope still applies. A read scope token cannot write even when the member role is strong.

## Zones and bins

Create a zone inside a warehouse with `POST /api/warehouseops/zones`. Zone types cover receiving, storage, pick, reserve, bulk, quarantine, chilled, frozen, dispatch and returns. A zone may carry a temperature range, a hazardous goods flag and a priority.

Create a bin inside a zone with `POST /api/warehouseops/bins`. A bin records aisle, bay, level and position. When no explicit pick sequence is supplied, the service derives one from those location parts so route order follows the physical layout.

Capacity can be controlled by units, weight in grams and volume in cubic centimetres. Bin dimensions can derive volume capacity when volume is not supplied. A bin may forbid mixed products or mixed lots. Blocked, maintenance, full and inactive bins cannot receive stock.

Useful reads:

* `GET /api/warehouseops/zones`
* `GET /api/warehouseops/zones/{id}`
* `GET /api/warehouseops/zones/{id}/capacity`
* `GET /api/warehouseops/bins`
* `GET /api/warehouseops/bins/{id}`
* `GET /api/warehouseops/locations`
* `GET /api/warehouseops/capacity`

The locations view reconciles each batch across core stock and bin stock. It shows stock on hand, reserved stock, available stock, quality held stock, located stock, unlocated stock and any location variance. That makes partial location adoption safe. A warehouse can start locating new receipts while older stock remains unlocated and visible.

## Putaway

Putaway rules guide stock by product, category, zone and bin type. Rules carry priority, empty bin requirements, mixed lot control and a maximum quantity per bin.

`POST /api/warehouseops/putaway/suggest` ranks bins for a batch and quantity. Scoring rewards matching product and category rules, stock already located in the same bin, suitable storage types and a good capacity fit. It excludes bins that cannot accept the quantity and keeps quality held stock in quarantine locations.

`POST /api/warehouseops/putaway/tasks` creates work for unlocated stock. Open putaway quantities count against unlocated stock, so two tasks cannot promise the same units. Completing a task writes bin stock and a bin movement, checks capacity again and closes the linked labour task. Partial completion can stay open or close as partly completed when the operator confirms that choice.

## Picking waves

Create a wave with `POST /api/warehouseops/waves` and one or more sales order identifiers from one warehouse. Orders may be draft or reserved. An order cannot sit in two active waves.

Releasing a wave allocates stock in first expiry first out order. Draft orders gain core reservations during release. Reserved orders allocate against their existing reservations. Expired batches and quality held batches cannot allocate. If any line is short of available stock, the whole release rolls back and no reservation or allocation remains.

Allocations split across bins when located stock sits in more than one bin. Pick tasks sort by route sequence, then bin code. `GET /api/warehouseops/picking/route?wave_id={id}` returns the route in working order.

Confirm picks with `POST /api/warehouseops/picking/tasks/{id}/confirm`. Partial picks can remain in progress. A short close needs a reason. Picking removes located bin stock and moves the wave through picking, picked or partly picked states. Cancelling an unpicked wave releases only reservations created by that wave and returns affected orders to draft when no reservation remains.

## Packing

Create cartons with `POST /api/warehouseops/packing/cartons`. A carton may link to a sales order and a wave. It records tare weight, maximum weight, dimensions and volume capacity.

Add items with `POST /api/warehouseops/packing/cartons/{id}/items`. When picking exists for the order, packed quantity cannot exceed picked quantity. Without picking, packed quantity cannot exceed ordered quantity. Weight and volume capacity are checked on every item.

Closing a carton calculates gross weight, dimensional weight and billable weight. Dimensional weight uses one gram for each five cubic centimetres of carton volume. A measured gross weight may replace the calculated gross weight. Closed cartons can be reopened by a manager before they join a shipment.

## Carriers and shipments

Create carriers with `POST /api/warehouseops/carriers`. A tracking address template may contain the tracking placeholder, and shipment views return the completed tracking address.

Create a shipment with `POST /api/warehouseops/shipments`. It links one sales order, an optional carrier and closed cartons. Tracking numbers are unique inside the organisation. Recipient details default from the customer record when the order has a customer.

Dispatch is the stock boundary. `POST /api/warehouseops/shipments/{id}/dispatch` checks reservations, picking completeness and quality holds. It removes located bin stock, writes core sale shipment movements, consumes reservations, records cost of goods sold, marks the order shipped, moves cartons and linked serials, updates waves and writes a tracking event. All of that succeeds or fails together.

Tracking events follow a controlled lifecycle from created to dispatched, in transit, out for delivery and delivered. Returned and exception states are also supported. Delivery exceptions record type, severity and description, move the shipment into exception state and can resolve back into transit, out for delivery, delivered or returned.

## Serial numbers

Register one serial with `POST /api/warehouseops/serials`. Register a range or explicit list with `POST /api/warehouseops/serials/bulk`. Serial numbers are unique inside the organisation and a duplicate inside a bulk request rolls back the whole request.

A serial links to product, batch, warehouse, bin, sales order, customer and shipment. Lifecycle moves are controlled:

* Received can move to stock, quarantine, scrap or lost.
* Stock can move to quarantine, reserved, picked, scrap or lost.
* Reserved can move to picked, stock or quarantine.
* Picked can move to packed, stock or quarantine.
* Packed can move to shipped, stock or quarantine.
* Shipped can move to delivered, returned or lost.
* Delivered can move to returned.
* Returned can move to stock, quarantine or scrap.

Every transition writes a serial event. Dispatch and delivery update linked serials automatically.

## Kits and bills of material

Create a kit with `POST /api/warehouseops/kits`. The finished product, yield quantity and component list form the bill of material. Components may carry scrap allowance in basis points. The kit view shows standard cost from current product costs.

Assembly orders consume components in first expiry first out order, exclude expired and quality held stock, remove located bin stock and produce a finished batch with rolled up unit cost. Disassembly consumes finished stock and produces component batches with cost allocated by component value.

Kit order quantity must be a whole multiple of yield. Component availability is checked before consumption begins. Any failure rolls back every component and output movement.

## Quality holds

Create a hold with `POST /api/warehouseops/quality/holds`. A hold can cover part or all of a batch and may name a bin. Held stock is excluded from putaway into normal bins, wave allocation, picking, kit consumption, replenishment and dispatch. Linked serials in stock move to quarantine.

Release can be partial or full. Scrap writes a core stock movement, removes located stock and marks quarantined serials as scrapped. Reserved stock cannot be scrapped through a hold.

## Recalls

Create a recall with `POST /api/warehouseops/recalls` using a lot and optional product. The service finds every matching batch, totals warehouse stock, reads sale shipment movements and builds customer impact records by sales order and customer.

Remaining warehouse stock receives a recall quality hold automatically. Impact records track notification, acknowledgement and recovered quantity. A recall cannot close while shipped impacts still await acknowledgement unless a manager forces closure. Closing may release recall holds when the manager confirms that choice.

## Cycle counting

`GET /api/warehouseops/cycle/classify` ranks products by movement value and stock value. Class A covers the leading share of score, class B covers the next share and class C covers the remainder. Expiry risk can lift a stocked class C product into class B. The result includes a recommended count frequency for each class.

Cycle plans target a warehouse, optional zone and ABC class. Generating a plan creates count lines by bin when located stock exists. Blind counts hide expected quantity and variance from staff until submission. Managers can see expected values for control.

Submitting counts records counted quantity by line. Recount can reset selected lines or the whole count. Manager approval compares counted quantity with current bin or batch quantity, protects reservations and quality held stock, then posts core cycle count movements and bin adjustments in one transaction.

## Replenishment

Replenishment rules link a product and pick face bin to minimum and maximum quantities, with an optional reserve zone. Evaluation creates tasks only when current pick face stock is at or below minimum. Open task quantity counts toward the maximum, which prevents duplicate work.

Source stock comes from reserve, storage or bulk bins in first expiry first out order. Expired and quality held batches are skipped. Completing a task moves bin stock from source to pick face after capacity and source checks. Core batch stock does not change because the batch stays in the same warehouse.

## Labour

Operational work creates linked labour tasks for putaway, picking, packing, shipping, kits, quality, recalls, cycle counting and replenishment. Supervisors can also create general labour tasks.

Labour tasks support assignment, start, completion and cancellation. Completion records units and minutes. Productivity reporting groups results by person and task type and shows completed work, open work, overdue work, units, minutes, completion rate and units per hour.

## Dashboard and reports

`GET /api/warehouseops/dashboard` summarises located and unlocated units, held units, open operational work, delivery exceptions, recalls, overdue labour, zone capacity, full bins, blocked bins and stock expiring soon.

Report routes live under `/api/warehouseops/reports/{kind}`. Supported kinds are capacity, locations, labour, abc, holds, recalls, shipments, exceptions, serials and variance.

## Data safety rules

* Tenant scope is checked on every record read and write.
* Warehouse consistency is checked across zones, bins, batches, orders, waves, cartons and shipments.
* Capacity is checked when work is planned and again when stock moves.
* Quality holds and expiry dates are checked at allocation and again at execution.
* Reservations are created, released or consumed only inside the same transaction as the related warehouse state.
* Bin movements explain every location change without changing the immutable core stock ledger.
* Audit entries cover configuration, execution, approval, cancellation and reportable state changes.
* Validation errors use status 422, missing tenant records use status 404, role failures use status 403 and state or stock conflicts use status 409.

## Test coverage

The warehouse test suite covers schema reuse, capacity, tenant isolation, putaway rules, FEFO allocation, route order, short picks, packing limits, dispatch, tracking, delivery exceptions, serial lifecycle, kit assembly and disassembly, quality holds, recall customer impact, ABC classification, blind cycle counts, replenishment, labour productivity, role limits, dashboard reports, rollback behaviour and audit verification.
