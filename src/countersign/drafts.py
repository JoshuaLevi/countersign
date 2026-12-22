"""The charge behind a payment id, as Stripe has it right now.

The customer's page, the gateway interceptor and the guard all read it here,
with a key that only this host has. What the agent says a charge is never
counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from countersign.cards import CardError, CardOnFile
from countersign.charges import Charge, ChargeError
from countersign.config import Tenant
from countersign.stripe.client import MISSING, StripeError
from countersign.stripe.payments import CANCELED, Payment, charge_of
from countersign.verdicts import Refused

STRIPE_UNREACHABLE = "stripe_unreachable"  # says nothing about the payment; ask again later
UNKNOWN_PAYMENT = "unknown_payment"


class Payments(Protocol):
    def payment(self, payment_id: str) -> Payment: ...
    def cancel(self, payment_id: str) -> Payment: ...


class Cards(Protocol):
    def card(self, tenant: str) -> CardOnFile: ...


@dataclass(frozen=True)
class Drafts:
    payments: Payments
    cards: Cards

    def card(self, tenant: Tenant) -> CardOnFile:
        try:
            return self.cards.card(tenant.name)
        except CardError as exc:
            raise Refused("no_card", str(exc)) from exc

    def own(self, tenant: Tenant, payment_id: str) -> Payment:
        """A payment of this customer. Somebody else's payment does not exist, as far as they know."""
        card = self.card(tenant)
        try:
            payment = self.payments.payment(payment_id)
        except StripeError as exc:
            if exc.code == MISSING:
                raise _unknown(tenant, payment_id) from exc
            raise Refused(STRIPE_UNREACHABLE, str(exc)) from exc
        if payment.customer != card.customer:
            raise _unknown(tenant, payment_id)
        return payment

    def waiting(self, tenant: Tenant, payment_id: str) -> Charge:
        """The charge, provided it is drafted, complete and not charged yet."""
        payment = self.own(tenant, payment_id)
        if payment.paid:
            raise Refused("already_charged", f"{payment_id} has already been charged")
        if payment.status == CANCELED:
            raise Refused("canceled", f"{payment_id} was withdrawn and can never be charged")
        if not payment.waiting:
            raise Refused("not_waiting", f"{payment_id} is not a draft that waits for a yes ({payment.status})")
        try:
            return charge_of(payment, self.card(tenant))
        except ChargeError as exc:
            raise Refused("bad_charge", f"{payment_id} cannot be shown to the customer: {exc}") from exc

    def withdraw(self, tenant: Tenant, payment_id: str) -> None:
        """Cancel a draft its owner turned down, so that nobody can charge it later."""
        if not self.own(tenant, payment_id).waiting:
            raise Refused("not_waiting", f"{payment_id} is not a draft any more")
        try:
            self.payments.cancel(payment_id)
        except StripeError as exc:
            raise Refused(STRIPE_UNREACHABLE, str(exc)) from exc


def _unknown(tenant: Tenant, payment_id: str) -> Refused:
    return Refused(UNKNOWN_PAYMENT, f"there is no payment {payment_id} on the card of {tenant.title}")
