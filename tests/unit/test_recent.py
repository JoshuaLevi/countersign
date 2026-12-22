"""What the page shows may be a few seconds old. That keeps Stripe's limits free for the decisions."""

from __future__ import annotations

from dataclasses import replace

import pytest

from countersign.stripe.client import StripeError
from countersign.stripe.payments import CANCELED
from countersign.stripe.recent import RecentPayments

from .factories import CARD_A, CARD_B, OTHER_PAYMENT_ID, PAYMENT_ID, make_charge, make_payment
from .worlds import FakePayments

pytestmark = pytest.mark.unit


class Counted(FakePayments):
    def __init__(self) -> None:
        super().__init__()
        self.questions: list[str] = []
        self.known = {
            PAYMENT_ID: make_payment(make_charge()),
            OTHER_PAYMENT_ID: replace(make_payment(make_charge()), payment_id=OTHER_PAYMENT_ID),
        }

    def payment(self, payment_id: str):
        self.questions.append(payment_id)
        return super().payment(payment_id)

    def payments(self, card, limit: int = 50):
        self.questions.append(card.customer)
        return super().payments(card, limit)


class Look:
    def __init__(self) -> None:
        self.now = 100.0
        self.stripe = Counted()
        self.recent = RecentPayments(self.stripe, seconds=15.0, clock=lambda: self.now)


@pytest.fixture
def look() -> Look:
    return Look()


def test_looking_again_within_a_few_seconds_does_not_ask_stripe_again(look: Look) -> None:
    first = look.recent.payment(PAYMENT_ID)
    look.now += 14.9
    assert look.recent.payment(PAYMENT_ID) is first and look.stripe.questions == [PAYMENT_ID]
    look.now += 0.2
    assert look.recent.payment(PAYMENT_ID) == first and look.stripe.questions == [PAYMENT_ID] * 2


def test_every_payment_and_every_card_is_looked_up_on_its_own(look: Look) -> None:
    look.recent.payment(PAYMENT_ID)
    look.recent.payment(OTHER_PAYMENT_ID)
    assert len(look.recent.payments(CARD_A)) == 2 and look.recent.payments(CARD_B) == ()
    look.recent.payments(CARD_A)
    assert look.stripe.questions == [PAYMENT_ID, OTHER_PAYMENT_ID, CARD_A.customer, CARD_B.customer]


def test_a_failure_is_remembered_too_so_that_trouble_is_not_made_worse(look: Look) -> None:
    look.stripe.down = True
    for _ in range(3):
        with pytest.raises(StripeError, match="could not be read"):
            look.recent.payment(PAYMENT_ID)
    assert look.stripe.questions == [PAYMENT_ID]
    look.stripe.down = False
    look.now += 15.1
    assert look.recent.payment(PAYMENT_ID).payment_id == PAYMENT_ID


def test_after_a_charge_or_a_withdrawal_the_next_look_is_a_new_one(look: Look) -> None:
    look.recent.payment(PAYMENT_ID)
    look.recent.payments(CARD_A)
    assert look.recent.cancel(PAYMENT_ID).status == CANCELED
    assert look.recent.payment(PAYMENT_ID).status == CANCELED
    look.stripe.charge(OTHER_PAYMENT_ID)
    look.recent.forget()
    assert [p.paid for p in look.recent.payments(CARD_A)] == [True, False]
