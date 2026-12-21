"""Command line interface for StockVault operators and integrators."""

import argparse
import json
import os
import sys

from .client import StockVaultClient, StockVaultError


def print_json(data):
    json.dump(data, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def parse_json_argument(value, label):
    if value is None:
        return {}
    try:
        data = json.loads(value)
    except ValueError as error:
        raise SystemExit(label + " must be valid json: " + str(error))
    if not isinstance(data, dict):
        raise SystemExit(label + " must be a json object")
    return data


def read_text_argument(value, path, label):
    if path:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    if value is not None:
        return value
    raise SystemExit(label + " is required")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="stockvault",
        description="StockVault inventory and money operations client",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("STOCKVAULT_URL", "http://localhost:8000"),
        help="deployment base url",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("STOCKVAULT_TOKEN"),
        help="api token, or set STOCKVAULT_TOKEN",
    )
    parser.add_argument("--timeout", type=float, default=30)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health", help="check service health")
    sub.add_parser("ready", help="check database readiness")
    sub.add_parser("metrics", help="show request metrics")
    sub.add_parser("me", help="show signed in user and organisation")
    sub.add_parser("dashboard", help="show dashboard totals")

    stock = sub.add_parser("stock", help="show stock position")
    stock.add_argument("--warehouse-id", type=int)

    for name in ("warehouses", "products", "suppliers", "customers",
                 "purchase_orders", "sales_orders"):
        item = sub.add_parser(name, help="list " + name.replace("_", " "))
        item.add_argument("--limit", type=int, default=50)
        item.add_argument("--offset", type=int, default=0)
        item.add_argument("--query", default="")

    get = sub.add_parser("get", help="get any api path")
    get.add_argument("path")

    post = sub.add_parser("post", help="post json to any api path")
    post.add_argument("path")
    post.add_argument("--json", default="{}")
    post.add_argument("--idempotency-key")

    patch = sub.add_parser("patch", help="patch json to any api path")
    patch.add_argument("path")
    patch.add_argument("--json", required=True)

    receive = sub.add_parser("receive", help="receive stock into a batch")
    receive.add_argument("--product-id", type=int, required=True)
    receive.add_argument("--warehouse-id", type=int, required=True)
    receive.add_argument("--qty", type=int, required=True)
    receive.add_argument("--lot")
    receive.add_argument("--expiry-date")
    receive.add_argument("--cost-cents", type=int)
    receive.add_argument("--note")
    receive.add_argument("--idempotency-key")

    adjust = sub.add_parser("adjust", help="adjust a batch with a reason")
    adjust.add_argument("--batch-id", type=int, required=True)
    adjust.add_argument("--delta", type=int, required=True)
    adjust.add_argument("--reason", required=True)
    adjust.add_argument("--idempotency-key")

    ship = sub.add_parser("ship", help="ship a reserved sales order")
    ship.add_argument("order_id", type=int)
    ship.add_argument("--idempotency-key")

    pay = sub.add_parser("pay", help="record a sales order payment")
    pay.add_argument("order_id", type=int)
    pay.add_argument("--amount-cents", type=int, required=True)
    pay.add_argument("--method", required=True)
    pay.add_argument("--reference", required=True)
    pay.add_argument("--idempotency-key")

    report = sub.add_parser("report", help="run a named report")
    report.add_argument(
        "kind",
        choices=["valuation", "movements", "sales_by_day", "receivables"],
    )

    import_products = sub.add_parser("import-products", help="import product csv")
    import_products.add_argument("--csv")
    import_products.add_argument("--file")
    import_products.add_argument("--idempotency-key")

    sub.add_parser("export-stock", help="print stock csv")
    sub.add_parser("audit-verify", help="verify the audit hash chain")
    sub.add_parser("members", help="list organisation members")
    sub.add_parser("outbox-process", help="deliver due webhooks")

    token = sub.add_parser("create-token", help="create a scoped api token")
    token.add_argument("--name", required=True)
    token.add_argument(
        "--scope",
        action="append",
        choices=["read", "write", "admin"],
        dest="scopes",
    )

    invite = sub.add_parser("invite", help="invite a team member")
    invite.add_argument("--email", required=True)
    invite.add_argument(
        "--role",
        default="staff",
        choices=["viewer", "staff", "manager", "admin"],
    )
    return parser


def run(args, client):
    command = args.command
    if command == "health":
        return client.health()
    if command == "ready":
        return client.ready()
    if command == "metrics":
        return client.metrics()
    if command == "me":
        return client.me()
    if command == "dashboard":
        return client.dashboard()
    if command == "stock":
        return client.stock(warehouse_id=args.warehouse_id)
    if command in ("warehouses", "products", "suppliers", "customers",
                   "purchase_orders", "sales_orders"):
        params = {"limit": args.limit, "offset": args.offset}
        if args.query:
            params["q"] = args.query
        return client.get("/api/" + command, params=params)
    if command == "get":
        return client.get(args.path)
    if command == "post":
        return client.post(
            args.path,
            parse_json_argument(args.json, "json"),
            idempotency_key=args.idempotency_key,
        )
    if command == "patch":
        return client.patch(args.path, parse_json_argument(args.json, "json"))
    if command == "receive":
        return client.receive_stock(
            args.product_id,
            args.warehouse_id,
            args.qty,
            lot=args.lot,
            expiry_date=args.expiry_date,
            cost_cents=args.cost_cents,
            note=args.note,
            idempotency_key=args.idempotency_key,
        )
    if command == "adjust":
        return client.adjust_stock(
            args.batch_id,
            args.delta,
            args.reason,
            idempotency_key=args.idempotency_key,
        )
    if command == "ship":
        return client.ship_sales_order(
            args.order_id,
            idempotency_key=args.idempotency_key,
        )
    if command == "pay":
        return client.record_payment(
            args.order_id,
            args.amount_cents,
            args.method,
            args.reference,
            idempotency_key=args.idempotency_key,
        )
    if command == "report":
        return client.report(args.kind)
    if command == "import-products":
        text = read_text_argument(args.csv, args.file, "csv")
        return client.import_products_csv(
            text,
            idempotency_key=args.idempotency_key,
        )
    if command == "export-stock":
        sys.stdout.write(client.export_stock_csv())
        return None
    if command == "audit-verify":
        return client.verify_audit()
    if command == "members":
        return client.members()
    if command == "outbox-process":
        return client.process_outbox()
    if command == "create-token":
        return client.create_token(args.name, scopes=args.scopes or ["read"])
    if command == "invite":
        return client.invite_member(args.email, role=args.role)
    raise SystemExit("unknown command")


def main(argv=None, client_factory=StockVaultClient):
    parser = build_parser()
    args = parser.parse_args(argv)
    client = client_factory(
        base_url=args.base_url,
        token=args.token,
        timeout=args.timeout,
    )
    try:
        result = run(args, client)
    except StockVaultError as error:
        print_json({
            "error": error.message,
            "status": error.status,
            "code": error.code,
            "request_id": error.request_id,
        })
        return 1
    if result is not None:
        print_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
