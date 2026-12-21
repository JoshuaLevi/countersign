"""A standing permission: what a customer signs once, in advance.

Signing every order is the safe default. A customer who does not want to be
asked for each routine part can sign a mandate instead: a budget, a maximum
number of any one part, the one delivery address, an end date, and the hash of
the boundary policy the agent's sandbox must stay inside. Orders inside it are
approved without a fresh signature; everything else still needs one.

This module is pure: the mandate document and the rules for "inside".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from countersign.canonical import NonCanonicalError, canonical_json, parse_canonical
from countersign.config import NAME_PATTERN, Tenant
from countersign.orders import Order, format_money
from countersign.plain_text import hidden_characters
from countersign.statements import StatementError, format_time, parse_time

MANDATE_TYPE = "countersign.spending-mandate"
MANDATE_VERSION = 1
MAX_DAYS = 90
MAX_ADDRESS_CHARS = 200
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
CURRENCY = re.compile(r"^[A-Z]{3}$")
_TEXT_FIELDS = (
    "tenant", "mandate_id", "account", "boundary_sha256", "currency", "delivery_address",
    "issued_at", "expires_at",
)  # fmt: skip
_NUMBER_FIELDS = ("budget_minor", "max_line_quantity")
_FIELDS = ("type", "version", *_TEXT_FIELDS, *_NUMBER_FIELDS)


class MandateError(ValueError):
    """The mandate is malformed."""


def _same_address(left: str, right: str) -> bool:
    return " ".join(left.split()) == " ".join(right.split())


@dataclass(frozen=True)
class Mandate:
    tenant: str
    mandate_id: str
    account: str
    boundary_sha256: str
    currency: str
    budget_minor: int
    max_line_quantity: int
    delivery_address: str
    issued_at: str
    expires_at: str

    def __post_init__(self) -> None:
        for name in _TEXT_FIELDS:
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise MandateError(f"{name} must be a non-empty string")
            if hidden_characters(getattr(self, name)):
                raise MandateError(f"{name} has hidden or control characters")
        for name in _NUMBER_FIELDS:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise MandateError(f"{name} must be a whole number of at least 1")
        for name in ("tenant", "mandate_id", "account"):
            if not NAME_PATTERN.match(getattr(self, name)):
                raise MandateError(f"{name} has characters that are not allowed")
        if not SHA256_HEX.match(self.boundary_sha256):
            raise MandateError("boundary_sha256 must be a SHA-256 in hex")
        if not CURRENCY.match(self.currency):
            raise MandateError("currency must be a three-letter code")
        if len(self.delivery_address) > MAX_ADDRESS_CHARS:
            raise MandateError("delivery_address is too long")
        try:
            parse_time(self.issued_at)
            parse_time(self.expires_at)
        except StatementError as exc:
            raise MandateError(str(exc)) from exc

    def to_dict(self) -> dict[str, Any]:
        fields = {name: getattr(self, name) for name in (*_TEXT_FIELDS, *_NUMBER_FIELDS)}
        return {"type": MANDATE_TYPE, "version": MANDATE_VERSION, **fields}

    def to_bytes(self) -> bytes:
        """The exact bytes the customer signs."""
        return canonical_json(self.to_dict())

    def expired(self, now: datetime) -> bool:
        return now > parse_time(self.expires_at)

    @staticmethod
    def from_dict(doc: Any) -> Mandate:
        if not isinstance(doc, dict) or set(doc) != set(_FIELDS):
            raise MandateError(f"a mandate has exactly the fields {_FIELDS}")
        if doc["type"] != MANDATE_TYPE or doc["version"] != MANDATE_VERSION:
            raise MandateError("unsupported mandate type or version")
        return Mandate(**{name: doc[name] for name in (*_TEXT_FIELDS, *_NUMBER_FIELDS)})

    @staticmethod
    def from_bytes(data: bytes) -> Mandate:
        try:
            return Mandate.from_dict(parse_canonical(data))
        except NonCanonicalError as exc:
            raise MandateError(str(exc)) from exc


def new_mandate(
    *,
    tenant: Tenant,
    mandate_id: str,
    boundary_sha256: str,
    currency: str,
    budget_minor: int,
    max_line_quantity: int,
    delivery_address: str,
    now: datetime,
    days: int,
) -> Mandate:
    """Draft a mandate for a customer to read and sign."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise MandateError(f"a mandate runs for 1 to {MAX_DAYS} days")
    return Mandate(
        tenant=tenant.name,
        mandate_id=mandate_id,
        account=tenant.account,
        boundary_sha256=boundary_sha256,
        currency=currency,
        budget_minor=budget_minor,
        max_line_quantity=max_line_quantity,
        delivery_address=" ".join(delivery_address.split()),
        issued_at=format_time(now),
        expires_at=format_time(now + timedelta(days=days)),
    )


def breaches(mandate: Mandate, order: Order, spent_minor: int, now: datetime) -> tuple[str, ...]:
    """Every reason this order is outside the mandate; empty means inside."""
    found: list[str] = []
    if mandate.expired(now):
        found.append(f"the standing permission expired at {mandate.expires_at}")
    if order.account != mandate.account:
        found.append("the order is on another account")
    if order.currency != mandate.currency:
        found.append(f"the order is in {order.currency}, the permission in {mandate.currency}")
    for item in order.items:
        if item.quantity > mandate.max_line_quantity:
            found.append(
                f"{item.quantity} x {item.name} ({item.sku}) is more than the "
                f"{mandate.max_line_quantity} per part allowed"
            )
    if not _same_address(order.delivery_address, mandate.delivery_address):
        found.append(f"delivery to {order.delivery_address!r} is not the agreed address")
    left = max(0, mandate.budget_minor - spent_minor)
    if order.currency == mandate.currency and order.total_minor > left:
        found.append(
            f"{format_money(order.total_minor, order.currency)} is more than what is left of the "
            f"budget ({format_money(left, mandate.currency)} of "
            f"{format_money(mandate.budget_minor, mandate.currency)})"
        )
    return tuple(found)
