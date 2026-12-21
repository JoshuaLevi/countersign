"""Which card belongs to which customer: Stripe's ids, never a card number."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from countersign.charges import CURRENCIES, CUSTOMER_ID, METHOD_ID
from countersign.files import FileError, read_json, write_json
from countersign.plain_text import hidden_characters

CARDS_FILE_NAME = "cards.json"
_FIELDS = ("tenant", "customer", "payment_method", "label", "currency")


class CardError(Exception):
    """The card file is missing, damaged or does not know this customer."""


@dataclass(frozen=True)
class CardOnFile:
    tenant: str
    customer: str  # cus_...
    payment_method: str  # pm_...
    label: str  # "Visa ending 4242"
    currency: str

    @staticmethod
    def from_dict(doc: Any) -> CardOnFile:
        if not isinstance(doc, dict) or set(doc) != set(_FIELDS):
            raise CardError(f"a card has exactly the fields {', '.join(_FIELDS)}")
        if not all(isinstance(doc[name], str) and doc[name] for name in _FIELDS):
            raise CardError("card fields must be non-empty text")
        if not CUSTOMER_ID.fullmatch(doc["customer"]) or not METHOD_ID.fullmatch(doc["payment_method"]):
            raise CardError("a card needs Stripe's customer and payment method ids")
        if doc["currency"] not in CURRENCIES or hidden_characters(doc["label"]):
            raise CardError("unsupported currency or unreadable card label")
        return CardOnFile(**doc)


class CardStore:
    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir / CARDS_FILE_NAME

    def _all(self) -> tuple[CardOnFile, ...]:
        try:
            doc = read_json(self._path)
        except FileError as exc:
            raise CardError(str(exc)) from exc
        if doc is None:
            return ()
        if not isinstance(doc, dict) or not isinstance(doc.get("cards"), list):
            raise CardError(f"{self._path.name} is damaged")
        return tuple(CardOnFile.from_dict(item) for item in doc["cards"])

    def card(self, tenant: str) -> CardOnFile:
        found = next((card for card in self._all() if card.tenant == tenant), None)
        if found is None:
            raise CardError(f"no card on file for {tenant}; run 'countersign stripe-setup' first")
        return found

    def save(self, cards: Iterable[CardOnFile]) -> None:
        """Add or replace cards; other customers' cards stay."""
        new = tuple(cards)
        names = {card.tenant for card in new}
        kept = tuple(card for card in self._all() if card.tenant not in names)
        try:
            write_json(self._path, {"cards": [asdict(card) for card in (*kept, *new)]})
        except FileError as exc:
            raise CardError(str(exc)) from exc
