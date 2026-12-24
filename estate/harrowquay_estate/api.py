"""A small WSGI application exposing the four systems under /oms, /wms, /procurement and /tms.

Standard library only, so the lab image has no dependencies to install. In Chapter 10 the
capability gateway is the only client allowed to call these routes.
"""

from __future__ import annotations

import json
import re
from typing import Callable
from urllib.parse import parse_qs

from .db import events
from .domain import DomainError, Estate

Handler = Callable[[Estate, dict, dict, dict], tuple[int, object]]
ROUTES: list[tuple[str, re.Pattern, Handler]] = []


def route(method: str, pattern: str):
    def register(fn: Handler) -> Handler:
        ROUTES.append((method, re.compile("^" + re.sub(r"{(\w+)}", r"(?P<\1>[^/]+)", pattern) + "$"), fn))
        return fn
    return register


def require(body: dict, *names: str) -> list:
    missing = [n for n in names if n not in body]
    if missing:
        raise DomainError("missing-fields", f"missing fields: {', '.join(missing)}", 400)
    return [body[n] for n in names]


@route("GET", "/healthz")
def health(estate, params, query, body):
    estate.conn.execute("SELECT 1")
    return 200, {"status": "ok"}


@route("GET", "/wms/inventory/{sku}")
def get_inventory(estate, params, query, body):
    return 200, {"sku": params["sku"], "locations": estate.inventory(params["sku"])}


@route("POST", "/wms/holds")
def post_hold(estate, params, query, body):
    sku, location, units, reason = require(body, "sku", "location", "units", "reason")
    return 201, estate.hold(sku, location, int(units), reason)


@route("POST", "/wms/transfers")
def post_transfer(estate, params, query, body):
    sku, origin, destination, units = require(body, "sku", "from", "to", "units")
    return 201, estate.create_transfer(sku, origin, destination, int(units), body.get("booking"))


@route("POST", "/wms/transfers/{transfer}/receipt")
def post_receipt(estate, params, query, body):
    return 200, estate.receive_transfer(params["transfer"])


@route("GET", "/oms/available-to-promise/{sku}")
def get_atp(estate, params, query, body):
    return 200, estate.available_to_promise(params["sku"], query.get("channel", ["web"])[0])


@route("GET", "/oms/inventory-feed/{sku}")
def get_legacy_feed(estate, params, query, body):
    return 200, estate.legacy_inventory_feed(params["sku"])


@route("POST", "/oms/orders")
def post_order(estate, params, query, body):
    channel, sku, quantity = require(body, "channel", "sku", "quantity")
    return 201, estate.place_order(channel, sku, int(quantity))


@route("GET", "/procurement/purchase-orders")
def get_pos(estate, params, query, body):
    return 200, {"purchaseOrders": estate.purchase_orders(query.get("sku", [""])[0])}


@route("POST", "/procurement/purchase-orders")
def post_po(estate, params, query, body):
    supplier, sku, quantity, destination, due = require(body, "supplier", "sku", "quantity", "destination", "due")
    return 201, estate.create_purchase_order(supplier, sku, int(quantity), destination, due)


@route("POST", "/tms/quotes")
def post_quote(estate, params, query, body):
    origin, destination, units, service = require(body, "from", "to", "units", "service")
    return 200, estate.quote(origin, destination, int(units), service)


@route("POST", "/tms/bookings")
def post_booking(estate, params, query, body):
    origin, destination, units, service = require(body, "from", "to", "units", "service")
    return 201, estate.book(origin, destination, int(units), service)


@route("GET", "/events")
def get_events(estate, params, query, body):
    return 200, {"events": events(estate.conn, int(query.get("after", ["0"])[0]))}


def make_app(estate: Estate):
    def app(environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ.get("PATH_INFO", "/")
        query = parse_qs(environ.get("QUERY_STRING", ""))
        status, payload = 404, {"error": "not-found", "message": f"no route for {method} {path}"}
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            body = json.loads(environ["wsgi.input"].read(length) or b"{}") if length else {}
            for m, pattern, handler in ROUTES:
                match = pattern.match(path)
                if match and m == method:
                    status, payload = handler(estate, match.groupdict(), query, body)
                    break
        except DomainError as e:
            status, payload = e.status, {"error": e.code, "message": e.message}
        except (ValueError, json.JSONDecodeError) as e:
            status, payload = 400, {"error": "bad-request", "message": str(e)}
        data = json.dumps(payload).encode()
        reason = {200: "OK", 201: "Created", 400: "Bad Request", 404: "Not Found", 409: "Conflict"}.get(status, "Error")
        start_response(f"{status} {reason}", [("Content-Type", "application/json"), ("Content-Length", str(len(data)))])
        return [data]
    return app
