"""A standing permission: what a customer signs once, in advance.

Signing every charge is the safe default. A customer who does not want to be
asked about every filter signs a mandate instead: the most one visit may cost,
the most a month may cost, their card, an end date, and the hash of the
boundary policy the agent's sandbox must stay inside. Charges inside it pass
without a fresh signature; everything else still needs one.

This module is pure: the mandate document and the rules for "inside".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from countersign.canonical import NonCanonicalError, canonical_json, parse_canonical
from countersign.cards import CardOnFile
from countersign.charges import (
    CURRENCIES,
    CUSTOMER_ID,
    MAX_CARD_LABEL,
    METHOD_ID,
    Charge,
    format_money,
)
from countersign.config import NAME_PATTERN
from countersign.moments import MomentError, format_time, parse_time
from countersign.plain_text import hidden_characters

MANDATE_TYPE = "countersign.standing-permission"
MANDATE_VERSION = 1
MAX_DAYS = 366
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_PATTERNS = {
    "tenant": NAME_PATTERN,
    "mandate_id": NAME_PATTERN,
    "customer": CUSTOMER_ID,
    "payment_method": METHOD_ID,
    "boundary_sha256": SHA256_HEX,
}
_TEXT_FIELDS = (*_PATTERNS, "card", "currency", "issued_at", "expires_at")
_NUMBER_FIELDS = ("max_charge_minor", "monthly_minor")
_FIELDS = ("type", "version", *_TEXT_FIELDS, *_NUMBER_FIELDS)


class MandateError(ValueError):
    """The mandate is malformed."""


@dataclass(frozen=True)
class Mandate:
    tenant: str
    mandate_id: str
    customer: str
    payment_method: str
    card: str
    boundary_sha256: str
    currency: str
    max_charge_minor: int
    monthly_minor: int
    issued_at: str
    expires_at: str

    def __post_init__(self) -> None:
        for name in _TEXT_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > MAX_CARD_LABEL + 40:
                raise MandateError(f"{name} must be a short, non-empty text")
        for name, pattern in _PATTERNS.items():
            if not pattern.fullmatch(getattr(self, name)):
                raise MandateError(f"{name} is not valid")
        for name in _NUMBER_FIELDS:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise MandateError(f"{name} must be a whole number of at least 1")
        if self.max_charge_minor > self.monthly_minor:
            raise MandateError("one charge may not be more than the monthly limit")
        if self.currency not in CURRENCIES or hidden_characters(self.card):
            raise MandateError("unsupported currency or unreadable card label")
        try:
            parse_time(self.issued_at)
            parse_time(self.expires_at)
        except MomentError as exc:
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
    card: CardOnFile,
    mandate_id: str,
    boundary_sha256: str,
    max_charge_minor: int,
    monthly_minor: int,
    now: datetime,
    days: int,
) -> Mandate:
    """Draft a mandate for a customer to read and sign."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise MandateError(f"a mandate runs for 1 to {MAX_DAYS} days")
    return Mandate(
        tenant=card.tenant,
        mandate_id=mandate_id,
        customer=card.customer,
        payment_method=card.payment_method,
        card=card.label,
        boundary_sha256=boundary_sha256,
        currency=card.currency,
        max_charge_minor=max_charge_minor,
        monthly_minor=monthly_minor,
        issued_at=format_time(now),
        expires_at=format_time(now + timedelta(days=days)),
    )


@dataclass(frozen=True)
class Passed:
    """A charge that already went through under a mandate, and when."""

    at: str
    charge: Charge


def month_of(now: datetime) -> str:
    """The calendar month a limit counts in, for example 2026-12."""
    return format_time(now)[:7]


def spent_in_month(passed: Sequence[Passed], now: datetime) -> int:
    month = month_of(now)
    return sum(item.charge.amount_minor for item in passed if item.at[:7] == month)


def breaches(
    mandate: Mandate, charge: Charge, passed: Sequence[Passed], now: datetime
) -> tuple[str, ...]:
    """Every reason this charge is outside the mandate; empty means inside.

    ``passed`` holds the other charges that went through under this mandate.
    """
    found: list[str] = []
    amount = format_money(charge.amount_minor, charge.currency)
    if mandate.expired(now):
        found.append(f"the standing permission expired at {mandate.expires_at}")
    if (charge.customer, charge.payment_method) != (mandate.customer, mandate.payment_method):
        found.append("the charge is on another card")
    if charge.currency != mandate.currency:
        return (*found, f"the charge is in {charge.currency}, the permission in {mandate.currency}")
    if charge.amount_minor > mandate.max_charge_minor:
        most = format_money(mandate.max_charge_minor, mandate.currency)
        found.append(f"{amount} is more than the {most} allowed for one visit")
    left = max(0, mandate.monthly_minor - spent_in_month(passed, now))
    if charge.amount_minor > left:
        monthly = format_money(mandate.monthly_minor, mandate.currency)
        found.append(
            f"{amount} is more than what is left this month "
            f"({format_money(left, mandate.currency)} of {monthly})"
        )
    if any(item.charge.visit == charge.visit for item in passed):
        # Without this, an agent that runs its day twice bills the same visit twice.
        found.append(f"visit {charge.visit} was already charged under this permission")
    return tuple(found)
