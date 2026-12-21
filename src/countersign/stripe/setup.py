"""Puts a test card on file for every customer in the settings.

With Stripe's test mode these are real test customers with Stripe's own test
cards. For the offline stand-in the ids are made up here; the stand-in reads
them from the same card file when it starts.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from itertools import cycle
from typing import Protocol

from countersign.cards import CardError, CardOnFile, CardStore
from countersign.config import Settings, Tenant
from countersign.stripe.client import MISSING, StripeError
from countersign.stripe.payments import Payment

DEFAULT_CURRENCY = "usd"
TEST_CARDS = (("pm_card_visa", "Visa ending 4242"), ("pm_card_mastercard", "Mastercard ending 4444"))
OFFLINE_ID_BYTES = 8


class CardDesk(Protocol):
    """The part of Stripe that puts a card on file."""

    def payments(self, card: CardOnFile, limit: int = 50) -> tuple[Payment, ...]: ...
    def add_customer(self, name: str) -> str: ...
    def attach_card(self, customer: str, payment_method: str) -> tuple[str, str]: ...


def _on_file(store: CardStore, tenant: Tenant) -> CardOnFile | None:
    try:
        return store.card(tenant.name)
    except CardError:
        return None


def _known_at(stripe: CardDesk, card: CardOnFile | None) -> bool:
    """Another Stripe account does not know the customers of the previous one."""
    if card is None:
        return False
    try:
        stripe.payments(card, limit=1)
    except StripeError as exc:
        if exc.code == MISSING:
            return False
        raise
    return True


def _dealt(settings: Settings) -> Iterator[tuple[Tenant, tuple[str, str]]]:
    return zip(settings.tenants, cycle(TEST_CARDS), strict=False)


def put_cards_on_file(
    stripe: CardDesk,
    settings: Settings,
    store: CardStore,
    currency: str = DEFAULT_CURRENCY,
    *,
    fresh: bool = False,
) -> tuple[CardOnFile, ...]:
    """One test customer with one test card per tenant.

    What is already there stays, unless ``fresh``: new customers have no charges yet.
    """
    for tenant, (test_card, _) in _dealt(settings):
        if not fresh and _known_at(stripe, _on_file(store, tenant)):
            continue
        customer = stripe.add_customer(tenant.title)
        method, label = stripe.attach_card(customer, test_card)
        store.save([CardOnFile(tenant.name, customer, method, label, currency)])
    return tuple(store.card(tenant.name) for tenant in settings.tenants)


def make_offline_cards(
    settings: Settings, store: CardStore, currency: str = DEFAULT_CURRENCY, *, fresh: bool = False
) -> tuple[CardOnFile, ...]:
    """Cards that only the offline stand-in knows."""
    for tenant, (_, label) in _dealt(settings):
        if fresh or _on_file(store, tenant) is None:
            code = secrets.token_hex(OFFLINE_ID_BYTES)
            store.save([CardOnFile(tenant.name, f"cus_offline{code}", f"pm_offline{code}", label, currency)])
    return tuple(store.card(tenant.name) for tenant in settings.tenants)
