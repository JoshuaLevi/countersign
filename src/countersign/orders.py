"""The order document: what the supplier quotes, what the payer signs.

Amounts are integer minor units (cents). The digest of an order is used as the
last path segment of the one HTTP route that can place it, so a permission for
that route is a permission for exactly this order and nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from countersign.canonical import digest_of
from countersign.plain_text import hidden_characters

MINOR_UNITS_PER_MAJOR = 100
_LINE_FIELDS = ("sku", "name", "quantity", "unit_price_minor")
_ORDER_FIELDS = (
    "quote_id",
    "account",
    "supplier",
    "currency",
    "items",
    "delivery_address",
    "reference",
    "total_minor",
    "created_at",
    "expires_at",
)


class OrderError(ValueError):
    """The order document is malformed or inconsistent."""


def _require_fields(doc: Any, fields: tuple[str, ...], what: str) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise OrderError(f"{what} must be an object")
    missing = [name for name in fields if name not in doc]
    if missing:
        raise OrderError(f"{what} is missing field(s): {', '.join(missing)}")
    unexpected = sorted(set(doc) - set(fields))
    if unexpected:
        raise OrderError(f"{what} has unexpected field(s): {', '.join(unexpected)}")
    return doc


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OrderError(f"{name} must be a non-empty string")
    hidden = hidden_characters(value)
    if hidden:  # the customer signs what the page shows; see plain_text
        raise OrderError(f"{name} has hidden or control characters ({', '.join(hidden[:3])})")
    return value


def _whole_number(value: Any, name: str, minimum: int) -> int:
    # bool is a subclass of int; a quantity of True must not pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise OrderError(f"{name} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True)
class LineItem:
    sku: str
    name: str
    quantity: int
    unit_price_minor: int

    @property
    def line_total_minor(self) -> int:
        return self.quantity * self.unit_price_minor

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in _LINE_FIELDS}

    @staticmethod
    def from_dict(doc: Any) -> LineItem:
        fields = _require_fields(doc, _LINE_FIELDS, "line item")
        return LineItem(
            sku=_text(fields["sku"], "sku"),
            name=_text(fields["name"], "name"),
            quantity=_whole_number(fields["quantity"], "quantity", 1),
            unit_price_minor=_whole_number(fields["unit_price_minor"], "unit_price_minor", 0),
        )


def order_total(items: tuple[LineItem, ...]) -> int:
    return sum(item.line_total_minor for item in items)


@dataclass(frozen=True)
class Order:
    quote_id: str
    account: str
    supplier: str
    currency: str
    items: tuple[LineItem, ...]
    delivery_address: str
    reference: str
    total_minor: int
    created_at: str
    expires_at: str

    def to_dict(self) -> dict[str, Any]:
        doc = {name: getattr(self, name) for name in _ORDER_FIELDS}
        return {**doc, "items": [item.to_dict() for item in self.items]}

    def digest(self) -> str:
        return digest_of(self.to_dict())

    @staticmethod
    def from_dict(doc: Any) -> Order:
        fields = _require_fields(doc, _ORDER_FIELDS, "order")
        raw_items = fields["items"]
        if not isinstance(raw_items, list) or not raw_items:
            raise OrderError("order needs at least one line item")
        items = tuple(LineItem.from_dict(item) for item in raw_items)
        total = _whole_number(fields["total_minor"], "total_minor", 0)
        if total != order_total(items):
            raise OrderError(f"total_minor {total} does not match line items {order_total(items)}")
        return Order(
            quote_id=_text(fields["quote_id"], "quote_id"),
            account=_text(fields["account"], "account"),
            supplier=_text(fields["supplier"], "supplier"),
            currency=_text(fields["currency"], "currency"),
            items=items,
            delivery_address=_text(fields["delivery_address"], "delivery_address"),
            reference=_text(fields["reference"], "reference"),
            total_minor=total,
            created_at=_text(fields["created_at"], "created_at"),
            expires_at=_text(fields["expires_at"], "expires_at"),
        )


def format_money(minor: int, currency: str) -> str:
    """Human-readable amount, e.g. ``EUR 84.50``."""
    major, cents = divmod(minor, MINOR_UNITS_PER_MAJOR)
    return f"{currency} {major:,}.{cents:02d}"
