"""HTTP API of the mock parts supplier.

Paths are scoped per customer account, and the money-moving call names one
immutable quote in its path:

    GET  /catalogue/parts                       free
    POST /accounts/{account}/quotes             free, returns a digest
    GET  /accounts/{account}/quotes/{digest}    free
    POST /accounts/{account}/orders/{digest}    costs money, single use

This mirrors create/confirm checkout APIs: creating is harmless, confirming is
the step a sandbox policy can leave closed.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping
from typing import Any

from countersign.httpkit import HttpError, Request, Response, Router, ok
from countersign.orders import format_money
from countersign.supplier.store import InvalidRequest, QuoteRecord, QuoteStore, SupplierError

ACCOUNT = r"(?P<account>[A-Za-z0-9._-]{1,64})"
DIGEST = r"(?P<digest>[0-9a-f]{64})"
SKU = r"(?P<sku>[A-Za-z0-9._-]{1,64})"
BEARER_PREFIX = "bearer "


def order_path(account: str, digest: str) -> str:
    return f"/accounts/{account}/orders/{digest}"


def _record_view(record: QuoteRecord) -> dict[str, Any]:
    order = record.order
    return {
        "digest": record.digest,
        "status": record.status,
        "order": order.to_dict(),
        "total": format_money(order.total_minor, order.currency),
        "order_path": order_path(order.account, record.digest),
        "order_id": record.order_id,
        "ordered_at": record.ordered_at,
    }


def _account_for(request: Request, keys: Mapping[str, str]) -> str:
    """Resolve the caller's account from its bearer key."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith(BEARER_PREFIX):
        raise HttpError(401, "missing_credentials", "send Authorization: Bearer <key>")
    presented = header[len(BEARER_PREFIX) :].strip().encode()
    matches = [
        account for account, key in keys.items() if hmac.compare_digest(presented, key.encode())
    ]
    if not matches:
        raise HttpError(401, "invalid_credentials", "unknown API key")
    return matches[0]


def _quote_lines(body: Any) -> list[tuple[str, int]]:
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise InvalidRequest("body needs an 'items' list of {sku, quantity}")
    lines = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"sku", "quantity"}:
            raise InvalidRequest("each item needs exactly 'sku' and 'quantity'")
        lines.append((item["sku"], item["quantity"]))
    return lines


def build_router(store: QuoteStore, keys: Mapping[str, str]) -> Router:
    """Wire the supplier routes; ``keys`` maps account name to API key."""

    def guarded(handler: Callable[[Request, str], Response]) -> Callable[[Request], Response]:
        def wrapper(request: Request) -> Response:
            caller = _account_for(request, keys)
            scoped = request.params.get("account")
            if scoped is not None and scoped != caller:
                raise HttpError(403, "wrong_account", "this key belongs to another account")
            try:
                return handler(request, caller)
            except SupplierError as exc:
                raise HttpError(exc.status, exc.code, exc.message) from exc

        return wrapper

    def health(_: Request) -> Response:
        return ok({"status": "ok"})

    def list_parts(request: Request, _: str) -> Response:
        parts = store.catalogue.search(request.query.get("fits"), request.query.get("q"))
        return ok({"currency": store.catalogue.currency, "parts": [p.to_dict() for p in parts]})

    def get_part(request: Request, _: str) -> Response:
        part = store.catalogue.find(request.params["sku"])
        if part is None:
            raise HttpError(404, "unknown_part", "no such part")
        return ok(part.to_dict())

    def create_quote(request: Request, account: str) -> Response:
        body = request.json()
        lines = _quote_lines(body)
        record = store.create_quote(
            account, lines, body.get("delivery_address", ""), body.get("reference", "")
        )
        return ok(_record_view(record), status=201)

    def get_quote(request: Request, account: str) -> Response:
        return ok(_record_view(store.get_quote(account, request.params["digest"])))

    def place_order(request: Request, account: str) -> Response:
        return ok(_record_view(store.place_order(account, request.params["digest"])), status=201)

    def list_orders(_: Request, account: str) -> Response:
        return ok({"orders": [_record_view(r) for r in store.list_orders(account)]})

    return Router(
        [
            ("GET", "/health", health),
            ("GET", "/catalogue/parts", guarded(list_parts)),
            ("GET", f"/catalogue/parts/{SKU}", guarded(get_part)),
            ("POST", f"/accounts/{ACCOUNT}/quotes", guarded(create_quote)),
            ("GET", f"/accounts/{ACCOUNT}/quotes/{DIGEST}", guarded(get_quote)),
            ("POST", f"/accounts/{ACCOUNT}/orders/{DIGEST}", guarded(place_order)),
            ("GET", f"/accounts/{ACCOUNT}/orders", guarded(list_orders)),
        ]
    )
