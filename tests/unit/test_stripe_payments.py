"""An answer of Stripe that is not a clear payment is not used."""

from __future__ import annotations

from typing import Any

import pytest

from countersign.stripe.payments import PaymentError, read_payment

from .factories import CARD_A, PAYMENT_ID

pytestmark = pytest.mark.unit

DOC = {
    "id": PAYMENT_ID, "object": "payment_intent", "status": "requires_confirmation", "amount": 6400,
    "amount_received": 0, "currency": "usd", "customer": CARD_A.customer, "payment_method": CARD_A.payment_method,
    "description": "Filter replaced", "metadata": {"visit": "2026-12-18"}, "created": 1_766_300_000,
}  # fmt: skip


def test_a_draft_reads_back_as_stripe_has_it() -> None:
    payment = read_payment(DOC)
    assert (payment.payment_id, payment.amount_minor, payment.received_minor) == (PAYMENT_ID, 6400, 0)
    assert payment.waiting and not payment.paid and payment.metadata == {"visit": "2026-12-18"}


@pytest.mark.parametrize("doc", [None, [], "x", {}, {**DOC, "object": "charge"}])
def test_something_else_is_not_a_payment(doc: Any) -> None:
    with pytest.raises(PaymentError, match="not a payment"):
        read_payment(doc)


@pytest.mark.parametrize("name", ["id", "status", "currency"])
@pytest.mark.parametrize("value", ["", None, 7])
def test_a_payment_without_its_essentials_is_refused(name: str, value: Any) -> None:
    with pytest.raises(PaymentError, match="without an id, status or currency"):
        read_payment({**DOC, name: value})


@pytest.mark.parametrize("name", ["amount", "amount_received", "created"])
@pytest.mark.parametrize("value", [True, -1, "6400", 64.5, None])
def test_an_amount_is_a_whole_number(name: str, value: Any) -> None:
    with pytest.raises(PaymentError, match="without a usable"):
        read_payment({**DOC, name: value})


def test_metadata_must_be_named_values() -> None:
    with pytest.raises(PaymentError):
        read_payment({**DOC, "metadata": ["visit"]})


def test_what_stripe_leaves_out_is_empty_and_not_the_word_none() -> None:
    bare = {**DOC, "customer": None, "payment_method": None, "description": None, "metadata": None}
    payment = read_payment(bare)
    assert (payment.customer, payment.payment_method, payment.description) == ("", "", "")
    assert payment.metadata == {}


def test_a_payment_that_took_money_does_not_wait() -> None:
    assert not read_payment({**DOC, "amount_received": 1}).waiting
    assert not read_payment({**DOC, "status": "requires_capture"}).waiting
