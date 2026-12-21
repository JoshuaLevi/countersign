"""A test card on file for every customer."""

from __future__ import annotations

from pathlib import Path

import pytest

from countersign.cards import CardOnFile, CardStore
from countersign.stripe.client import MISSING, StripeError
from countersign.stripe.payments import Payment
from countersign.stripe.setup import make_offline_cards, put_cards_on_file

from .factories import TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit


class CardDesk:
    """Stripe, as far as setting up goes."""

    def __init__(self, account: str = "one") -> None:
        self.account = account
        self.customers: list[str] = []
        self.down = False

    def payments(self, card: CardOnFile, limit: int = 50) -> tuple[Payment, ...]:
        if self.down:
            raise StripeError("unreachable", "timed out")
        if card.customer not in self.customers:
            raise StripeError(MISSING, "no such customer")
        return ()

    def add_customer(self, name: str) -> str:
        self.customers.append(f"cus_{self.account}{len(self.customers):08d}")
        return self.customers[-1]

    def attach_card(self, customer: str, payment_method: str) -> tuple[str, str]:
        assert customer == self.customers[-1]
        labels = {"pm_card_visa": "Visa ending 4242", "pm_card_mastercard": "Mastercard ending 4444"}
        return f"pm_{self.account}{len(self.customers):08d}", labels[payment_method]


def test_every_customer_gets_a_card_of_their_own_once(tmp_path: Path) -> None:
    stripe, store = CardDesk(), CardStore(tmp_path)
    cards = put_cards_on_file(stripe, make_settings(tmp_path), store)
    assert [(c.tenant, c.label) for c in cards] == [
        (TENANT_A.name, "Visa ending 4242"), (TENANT_B.name, "Mastercard ending 4444"),
    ]  # fmt: skip
    assert len({c.customer for c in cards}) == 2
    assert put_cards_on_file(stripe, make_settings(tmp_path), store) == cards and len(stripe.customers) == 2


def test_a_new_stripe_account_or_a_fresh_start_gets_new_customers(tmp_path: Path) -> None:
    store, settings = CardStore(tmp_path), make_settings(tmp_path)
    first = put_cards_on_file(CardDesk(), settings, store)
    other_account = CardDesk("two")
    second = put_cards_on_file(other_account, settings, store)
    assert {c.customer for c in first}.isdisjoint(c.customer for c in second)
    third = put_cards_on_file(other_account, settings, store, fresh=True)
    assert {c.customer for c in second}.isdisjoint(c.customer for c in third)
    assert store.card(TENANT_A.name) == third[0]


def test_when_stripe_does_not_answer_the_cards_on_file_stay(tmp_path: Path) -> None:
    stripe, store = CardDesk(), CardStore(tmp_path)
    cards = put_cards_on_file(stripe, make_settings(tmp_path), store)
    stripe.down = True
    with pytest.raises(StripeError):
        put_cards_on_file(stripe, make_settings(tmp_path), store)
    assert store.card(TENANT_A.name) == cards[0]


def test_offline_cards_are_made_up_here_and_kept(tmp_path: Path) -> None:
    store, settings = CardStore(tmp_path), make_settings(tmp_path)
    cards = make_offline_cards(settings, store)
    assert make_offline_cards(settings, store) == cards
    assert all(c.customer.startswith("cus_offline") for c in cards) and cards[0] != cards[1]
    assert make_offline_cards(settings, store, fresh=True)[0].customer != cards[0].customer
