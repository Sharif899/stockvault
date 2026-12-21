"""OpenAPI description for StockVault core and extension namespaces."""

CORE_PATHS = {
    "/api/health": ["get"],
    "/api/ready": ["get"],
    "/api/metrics": ["get"],
    "/api/register": ["post"],
    "/api/login": ["post"],
    "/api/demo": ["post"],
    "/api/me": ["get"],
    "/api/logout": ["post"],
    "/api/password": ["post"],
    "/api/dashboard": ["get"],
    "/api/stock": ["get"],
    "/api/stock/receive": ["post"],
    "/api/stock/adjust": ["post"],
    "/api/stock/transfer": ["post"],
    "/api/warehouses": ["get", "post"],
    "/api/warehouses/{id}": ["get", "patch"],
    "/api/products": ["get", "post"],
    "/api/products/{id}": ["get", "patch"],
    "/api/suppliers": ["get", "post"],
    "/api/suppliers/{id}": ["get", "patch"],
    "/api/customers": ["get", "post"],
    "/api/customers/{id}": ["get", "patch"],
    "/api/purchase_orders": ["get", "post"],
    "/api/purchase_orders/{id}": ["get"],
    "/api/purchase_orders/{id}/receive": ["post"],
    "/api/purchase_orders/{id}/cancel": ["post"],
    "/api/sales_orders": ["get", "post"],
    "/api/sales_orders/{id}": ["get"],
    "/api/sales_orders/{id}/ship": ["post"],
    "/api/sales_orders/{id}/cancel": ["post"],
    "/api/sales_orders/{id}/payments": ["post"],
    "/api/stocktakes": ["post"],
    "/api/stocktakes/{id}": ["get"],
    "/api/stocktakes/{id}/approve": ["post"],
    "/api/reports/{kind}": ["get"],
    "/api/import/products": ["post"],
    "/api/export/stock.csv": ["get"],
    "/api/audit": ["get"],
    "/api/audit/verify": ["get"],
    "/api/members": ["get"],
    "/api/invites": ["post"],
    "/api/invites/accept": ["post"],
    "/api/tokens": ["get", "post"],
    "/api/tokens/{id}/revoke": ["post"],
    "/api/webhooks": ["get", "post"],
    "/api/outbox/process": ["post"],
}

NAMESPACES = {
    "finance": "Double entry accounting, bills, banking, tax and budgets",
    "procurement": "Requisitions, quotes, contracts, inspection and supplier returns",
    "salesops": "Quotes, pricing, promotions, returns, credit and commissions",
    "warehouseops": "Locations, picking, packing, shipments, serials, kits and recalls",
    "analytics": "Forecasting, planning, classification, alerts and saved reports",
    "platformops": "Workflows, tasks, documents, imports, backups and data quality",
}

ERROR_SCHEMA = {
    "type": "object",
    "properties": {
        "error": {"type": "string"},
        "code": {"type": "string"},
        "request_id": {"type": "string"},
    },
    "required": ["error"],
}

MONEY_SCHEMA = {
    "type": "integer",
    "description": "Money is always integer cents in the organisation currency",
    "minimum": 0,
}


def operation_id(method, path):
    parts = []
    for part in path.strip("/").split("/"):
        cleaned = part.strip("{}").replace("_", " ").title().replace(" ", "")
        parts.append(cleaned)
    return method + "".join(parts)


def path_parameters(path):
    parameters = []
    for part in path.split("/"):
        if part.startswith("{") and part.endswith("}"):
            name = part[1:-1]
            parameters.append({
                "name": name,
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            })
    return parameters


def operation(method, path, tag):
    result = {
        "operationId": operation_id(method, path),
        "tags": [tag],
        "summary": method.upper() + " " + path,
        "responses": {
            "200": {
                "description": "Successful response",
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "additionalProperties": True}
                    }
                },
            },
            "400": {
                "description": "Request could not be processed",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}
                    }
                },
            },
            "401": {
                "description": "Sign in or a valid API token is required",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}
                    }
                },
            },
            "403": {
                "description": "Role or token scope cannot perform this action",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}
                    }
                },
            },
            "409": {
                "description": "Business rule conflict such as overselling",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}
                    }
                },
            },
            "422": {
                "description": "Validation failed",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}
                    }
                },
            },
        },
    }
    parameters = path_parameters(path)
    if method == "get":
        parameters.extend([
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            {
                "name": "offset",
                "in": "query",
                "schema": {"type": "integer", "minimum": 0},
            },
            {
                "name": "q",
                "in": "query",
                "schema": {"type": "string"},
            },
        ])
    if parameters:
        result["parameters"] = parameters
    if method in ("post", "patch", "put"):
        result["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object", "additionalProperties": True}
                }
            },
        }
        result["parameters"] = parameters + [{
            "name": "Idempotency-Key",
            "in": "header",
            "required": False,
            "description": "Reuse for safe retry of stock and money writes",
            "schema": {"type": "string", "maxLength": 200},
        }]
    if path not in ("/api/health", "/api/ready", "/api/metrics",
                    "/api/register", "/api/login", "/api/demo",
                    "/api/invites/accept"):
        result["security"] = [{"bearerAuth": []}, {"cookieAuth": []}]
    return result


def build_openapi(version="2.0.0"):
    paths = {}
    for path, methods in CORE_PATHS.items():
        paths[path] = {
            method: operation(method, path, "core") for method in methods
        }
    for namespace, description in NAMESPACES.items():
        base = "/api/" + namespace
        paths[base] = {
            "get": operation("get", base, namespace),
        }
        paths[base + "/{resource}"] = {
            method: operation(method, base + "/{resource}", namespace)
            for method in ("get", "post")
        }
        paths[base + "/{resource}/{id}"] = {
            method: operation(method, base + "/{resource}/{id}", namespace)
            for method in ("get", "patch", "post")
        }
        paths[base + "/{resource}/{id}/{action}"] = {
            "post": operation(
                "post", base + "/{resource}/{id}/{action}", namespace
            )
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "StockVault API",
            "version": version,
            "description": (
                "Inventory, orders, payments, accounting, procurement, "
                "warehouse operations, analytics and platform workflows. "
                "Money is integer cents. Stock truth comes from an immutable "
                "movement ledger. Every record is organisation scoped."
            ),
            "license": {"name": "MIT"},
        },
        "servers": [{"url": "/", "description": "Current deployment"}],
        "tags": [{"name": "core", "description": "Core inventory and money"}] + [
            {"name": name, "description": description}
            for name, description in NAMESPACES.items()
        ],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Scoped StockVault API token",
                },
                "cookieAuth": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "sv_session",
                    "description": "HttpOnly browser session cookie",
                },
            },
            "schemas": {
                "Error": ERROR_SCHEMA,
                "MoneyCents": MONEY_SCHEMA,
                "Pagination": {
                    "type": "object",
                    "properties": {
                        "items": {"type": "array", "items": {"type": "object"}},
                        "total": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1},
                        "offset": {"type": "integer", "minimum": 0},
                    },
                },
            },
        },
    }
