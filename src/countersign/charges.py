"""The charge a customer signs: one payment on their own card.

Amounts are integer minor units (cents). The lines must add up to the amount,
so the bill on the customer's phone can never differ from what the card is
charged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from countersign.canonical import NonCanonicalError, canonical_json, parse_canonical
from countersign.moments import MomentError, parse_time
from countersign.plain_text import hidden_characters

MINOR_UNITS_PER_MAJOR = 100
# Currencies that Stripe counts in hundredths. Others are refused, not guessed at.
CURRENCIES = frozenset({"aud", "cad", "chf", "dkk", "eur", "gbp", "nok", "nzd", "sek", "usd"})
PAYMENT_ID = re.compile(r"^pi_[A-Za-z0-9]{10,64}$")
CUSTOMER_ID = re.compile(r"^cus_[A-Za-z0-9]{6,64}$")
METHOD_ID = re.compile(r"^pm_[A-Za-z0-9]{6,64}$")
VISIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
MAX_AMOUNT_MINOR = 99_999_999
MAX_DESCRIPTION = 300
MAX_ITEM_TEXT = 80
MAX_ITEMS = 12
MAX_ITEMS_TEXT = 500  # what one Stripe metadata value can hold
MAX_CARD_LABEL = 60
_FIELDS = (
    "payment_id", "amount_minor", "currency", "customer", "payment_method", "card", "visit",
    "description", "items", "created_at",
)  # fmt: skip
_ITEM_FIELDS = ("text", "amount_minor")


class ChargeError(ValueError):
    """The charge is malformed or does not add up."""


def _exactly(doc: Any, fields: tuple[str, ...], what: str) -> dict[str, Any]:
    if not isinstance(doc, dict) or set(doc) != set(fields):
        raise ChargeError(f"{what} has exactly the fields {', '.join(fields)}")
    return doc


def _text(value: Any, name: str, longest: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChargeError(f"{name} must be a non-empty text")
    if len(value) > longest:
        raise ChargeError(f"{name} is longer than {longest} characters")
    hidden = hidden_characters(value)
    if hidden:  # the customer signs what the page shows; see plain_text
        raise ChargeError(f"{name} has hidden or control characters ({', '.join(hidden[:3])})")
    return value


def _matching(value: Any, pattern: re.Pattern[str], name: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ChargeError(f"{name} is not valid")
    return value


def _amount(value: Any, name: str) -> int:
    # bool is a subclass of int; an amount of True must not pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_AMOUNT_MINOR:
        raise ChargeError(f"{name} must be a whole number of cents, at least 1")
    return value


def checked_currency(value: Any) -> str:
    if value not in CURRENCIES:
        raise ChargeError(f"currency must be one of {', '.join(sorted(CURRENCIES))}")
    return value


def checked_visit(value: Any) -> str:
    return _matching(value, VISIT, "visit")


def checked_description(value: Any) -> str:
    return _text(value, "description", MAX_DESCRIPTION)


@dataclass(frozen=True)
class ChargeItem:
    text: str
    amount_minor: int

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "amount_minor": self.amount_minor}

    @staticmethod
    def from_dict(doc: Any) -> ChargeItem:
        fields = _exactly(doc, _ITEM_FIELDS, "a line")
        return ChargeItem(
            _text(fields["text"], "a line", MAX_ITEM_TEXT), _amount(fields["amount_minor"], "a line")
        )


def _items(raw: Any) -> tuple[ChargeItem, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ITEMS:
        raise ChargeError(f"a charge has 1 to {MAX_ITEMS} lines")
    return tuple(ChargeItem.from_dict(item) for item in raw)


def items_to_text(items: tuple[ChargeItem, ...]) -> str:
    """The lines as one text, the way they travel in the payment's metadata."""
    text = canonical_json([item.to_dict() for item in items]).decode("utf-8")
    if len(text) > MAX_ITEMS_TEXT:
        raise ChargeError(f"the lines together are longer than {MAX_ITEMS_TEXT} characters")
    return text


def items_from_text(text: str) -> tuple[ChargeItem, ...]:
    if not isinstance(text, str) or len(text) > MAX_ITEMS_TEXT:
        raise ChargeError("the lines are missing or too long")
    try:
        return _items(parse_canonical(text.encode("utf-8")))
    except NonCanonicalError as exc:
        raise ChargeError(f"the lines are unreadable: {exc}") from exc


def check_sum(items: tuple[ChargeItem, ...], amount_minor: int) -> None:
    total = sum(item.amount_minor for item in items)
    if total != amount_minor:
        raise ChargeError(f"the lines add up to {total}, not to the amount of {amount_minor}")


@dataclass(frozen=True)
class Charge:
    payment_id: str
    amount_minor: int
    currency: str
    customer: str
    payment_method: str
    card: str
    visit: str
    description: str
    items: tuple[ChargeItem, ...]
    created_at: str

    def summary(self) -> str:
        """The charge in one line, for a log or an operator."""
        amount = format_money(self.amount_minor, self.currency)
        return f"{amount} on {self.card} (visit {self.visit})"

    def to_dict(self) -> dict[str, Any]:
        fields = {name: getattr(self, name) for name in _FIELDS}
        return {**fields, "items": [item.to_dict() for item in self.items]}

    @staticmethod
    def from_dict(doc: Any) -> Charge:
        fields = _exactly(doc, _FIELDS, "a charge")
        items = _items(fields["items"])
        amount = _amount(fields["amount_minor"], "amount_minor")
        check_sum(items, amount)
        try:
            parse_time(fields["created_at"])
        except MomentError as exc:
            raise ChargeError(f"created_at: {exc}") from exc
        return Charge(
            payment_id=_matching(fields["payment_id"], PAYMENT_ID, "payment_id"),
            amount_minor=amount,
            currency=checked_currency(fields["currency"]),
            customer=_matching(fields["customer"], CUSTOMER_ID, "customer"),
            payment_method=_matching(fields["payment_method"], METHOD_ID, "payment_method"),
            card=_text(fields["card"], "card", MAX_CARD_LABEL),
            visit=checked_visit(fields["visit"]),
            description=checked_description(fields["description"]),
            items=items,
            created_at=fields["created_at"],
        )


def format_money(minor: int, currency: str) -> str:
    """A readable amount, for example ``USD 1,485.00``."""
    major, cents = divmod(minor, MINOR_UNITS_PER_MAJOR)
    return f"{currency.upper()} {major:,}.{cents:02d}"
