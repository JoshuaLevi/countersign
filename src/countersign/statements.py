"""The statement a payer signs.

One statement binds, in a single canonical document: the customer (tenant and
sandbox), the exact OpenShell proposal (chunk id and the gateway's review
token), the one route that proposal opens, and the full order behind that
route. The route's last path segment is the digest of the order, so the three
cannot be mixed and matched.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from countersign.canonical import NonCanonicalError, canonical_json, parse_canonical
from countersign.config import Tenant
from countersign.orders import Order, OrderError
from countersign.routes import RouteGrant

STATEMENT_TYPE = "countersign.order-authorization"
STATEMENT_VERSION = 1
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_FIELDS = (
    "type",
    "version",
    "tenant",
    "sandbox",
    "chunk_id",
    "review_token",
    "route",
    "order",
    "issued_at",
    "expires_at",
)
_ROUTE_FIELDS = ("host", "port", "method", "path")


class StatementError(ValueError):
    """The statement is malformed or internally inconsistent."""


def format_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(TIME_FORMAT)


def parse_time(text: str) -> datetime:
    try:
        return datetime.strptime(text, TIME_FORMAT).replace(tzinfo=UTC)
    except (TypeError, ValueError) as exc:
        raise StatementError(f"bad timestamp {text!r}") from exc


def expected_order_path(order: Order) -> str:
    return f"/accounts/{order.account}/orders/{order.digest()}"


@dataclass(frozen=True)
class OrderStatement:
    tenant: str
    sandbox: str
    chunk_id: str
    review_token: str
    route: RouteGrant
    order: Order
    issued_at: str
    expires_at: str

    def __post_init__(self) -> None:
        if self.route.path != expected_order_path(self.order):
            raise StatementError("route does not match the order shown in the statement")
        parse_time(self.issued_at)
        parse_time(self.expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": STATEMENT_TYPE,
            "version": STATEMENT_VERSION,
            "tenant": self.tenant,
            "sandbox": self.sandbox,
            "chunk_id": self.chunk_id,
            "review_token": self.review_token,
            "route": self.route.to_dict(),
            "order": self.order.to_dict(),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }

    def to_bytes(self) -> bytes:
        return canonical_json(self.to_dict())

    def expired(self, now: datetime) -> bool:
        return now > parse_time(self.expires_at)

    @staticmethod
    def from_bytes(data: bytes) -> OrderStatement:
        try:
            doc = parse_canonical(data)
        except NonCanonicalError as exc:
            raise StatementError(str(exc)) from exc
        return _statement_from_dict(doc)


def _route_from_dict(doc: Any) -> RouteGrant:
    if not isinstance(doc, dict) or set(doc) != set(_ROUTE_FIELDS):
        raise StatementError(f"route must have exactly {_ROUTE_FIELDS}")
    port = doc["port"]
    if isinstance(port, bool) or not isinstance(port, int):
        raise StatementError("route.port must be an integer")
    if not all(isinstance(doc[name], str) for name in ("host", "method", "path")):
        raise StatementError("route host, method and path must be strings")
    return RouteGrant(doc["host"], port, doc["method"], doc["path"])


def _statement_from_dict(doc: Any) -> OrderStatement:
    if not isinstance(doc, dict) or set(doc) != set(_FIELDS):
        raise StatementError(f"statement must have exactly the fields {_FIELDS}")
    if doc["type"] != STATEMENT_TYPE or doc["version"] != STATEMENT_VERSION:
        raise StatementError("unsupported statement type or version")
    text_fields = ("tenant", "sandbox", "chunk_id", "review_token", "issued_at", "expires_at")
    if not all(isinstance(doc[name], str) and doc[name] for name in text_fields):
        raise StatementError("statement text fields must be non-empty strings")
    try:
        order = Order.from_dict(doc["order"])
    except OrderError as exc:
        raise StatementError(f"order: {exc}") from exc
    return OrderStatement(
        tenant=doc["tenant"],
        sandbox=doc["sandbox"],
        chunk_id=doc["chunk_id"],
        review_token=doc["review_token"],
        route=_route_from_dict(doc["route"]),
        order=order,
        issued_at=doc["issued_at"],
        expires_at=doc["expires_at"],
    )


def build_statement(
    *,
    tenant: Tenant,
    sandbox: str,
    chunk_id: str,
    review_token: str,
    route: RouteGrant,
    order: Order,
    now: datetime,
    ttl_seconds: int,
) -> OrderStatement:
    """Assemble the statement for one pending proposal."""
    return OrderStatement(
        tenant=tenant.name,
        sandbox=sandbox,
        chunk_id=chunk_id,
        review_token=review_token,
        route=route,
        order=order,
        issued_at=format_time(now),
        expires_at=format_time(now + timedelta(seconds=ttl_seconds)),
    )
