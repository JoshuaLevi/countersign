"""A payment as Stripe reports it, and the charge it stands for."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from countersign.cards import CardOnFile
from countersign.charges import Charge, ChargeError, items_from_text
from countersign.moments import format_time

WAITING = "requires_confirmation"
PAID = "succeeded"
CANCELED = "canceled"
VISIT_KEY = "visit"
ITEMS_KEY = "items"


class PaymentError(ValueError):
    """Stripe's answer is not a payment this project can work with."""


@dataclass(frozen=True)
class Payment:
    payment_id: str
    status: str
    amount_minor: int
    received_minor: int
    currency: str
    customer: str
    payment_method: str
    description: str
    metadata: Mapping[str, str]
    created_at: str

    @property
    def waiting(self) -> bool:
        """Drafted and not charged yet."""
        return self.status == WAITING and self.received_minor == 0

    @property
    def paid(self) -> bool:
        return self.status == PAID


def _whole(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PaymentError(f"payment without a usable {name}")
    return value


def read_payment(doc: Any) -> Payment:
    if not isinstance(doc, Mapping) or doc.get("object") != "payment_intent":
        raise PaymentError("not a payment")
    metadata = doc.get("metadata") or {}
    texts = {name: doc.get(name) or "" for name in ("id", "status", "currency")}
    if not isinstance(metadata, Mapping) or not all(isinstance(v, str) and v for v in texts.values()):
        raise PaymentError("payment without an id, status or currency")
    return Payment(
        payment_id=texts["id"],
        status=texts["status"],
        amount_minor=_whole(doc.get("amount"), "amount"),
        received_minor=_whole(doc.get("amount_received", 0), "received amount"),
        currency=texts["currency"],
        customer=str(doc.get("customer") or ""),
        payment_method=str(doc.get("payment_method") or ""),
        description=str(doc.get("description") or ""),
        metadata={str(key): str(value) for key, value in metadata.items()},
        created_at=format_time(datetime.fromtimestamp(_whole(doc.get("created"), "date"), UTC)),
    )


def charge_of(payment: Payment, card: CardOnFile) -> Charge:
    """What the customer is asked to sign. Refuses a payment that is not on their card."""
    if (payment.customer, payment.payment_method) != (card.customer, card.payment_method):
        raise ChargeError("this payment is not on this customer's card")
    if payment.currency != card.currency:
        raise ChargeError(f"this payment is in {payment.currency}, the card on file in {card.currency}")
    return Charge.from_dict(
        {
            "payment_id": payment.payment_id,
            "amount_minor": payment.amount_minor,
            "currency": payment.currency,
            "customer": payment.customer,
            "payment_method": payment.payment_method,
            "card": card.label,
            "visit": payment.metadata.get(VISIT_KEY, ""),
            "description": payment.description,
            "items": [
                item.to_dict() for item in items_from_text(payment.metadata.get(ITEMS_KEY, ""))
            ],
            "created_at": payment.created_at,
        }
    )
