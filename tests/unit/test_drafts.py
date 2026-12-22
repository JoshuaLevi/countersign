"""The charge behind a payment id, as Stripe has it right now."""

from __future__ import annotations

from pathlib import Path

import pytest

from countersign.stripe.client import StripeError
from countersign.verdicts import Refused

from .factories import CARD_B, PAYMENT_ID, TENANT_A, TENANT_B, make_charge
from .worlds import World

pytestmark = pytest.mark.unit


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def refusal(world: World, tenant: object = TENANT_A) -> str:
    with pytest.raises(Refused) as caught:
        world.drafts.waiting(tenant, PAYMENT_ID)  # type: ignore[arg-type]
    return caught.value.code


def test_a_waiting_draft_is_read_as_the_charge_the_customer_will_see(world: World) -> None:
    charge = make_charge()
    world.draft(charge)
    assert world.drafts.waiting(TENANT_A, PAYMENT_ID) == charge


def test_a_payment_of_someone_else_does_not_exist_for_this_customer(world: World) -> None:
    world.draft(make_charge(card=CARD_B))
    assert refusal(world, TENANT_A) == "unknown_payment"
    assert world.drafts.waiting(TENANT_B, PAYMENT_ID).customer == CARD_B.customer


def test_an_unknown_payment_and_an_unreachable_stripe_are_told_apart(world: World) -> None:
    assert refusal(world) == "unknown_payment"
    world.payments.down = True
    assert refusal(world) == "stripe_unreachable"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("succeeded", "already_charged"),
        ("canceled", "canceled"),
        ("requires_payment_method", "not_waiting"),
        ("processing", "not_waiting"),
        ("requires_capture", "not_waiting"),
    ],
)
def test_only_a_draft_that_waits_can_be_charged(world: World, status: str, code: str) -> None:
    world.draft(make_charge(), status=status)
    assert refusal(world) == code


def test_a_draft_with_money_already_taken_does_not_wait(world: World) -> None:
    world.draft(make_charge(), received_minor=100)
    assert refusal(world) == "not_waiting"


def test_only_a_waiting_draft_can_be_withdrawn_and_stripe_has_to_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.draft(make_charge(), status="succeeded")
    with pytest.raises(Refused, match="not a draft any more") as caught:
        world.drafts.withdraw(TENANT_A, PAYMENT_ID)
    assert caught.value.code == "not_waiting" and world.payments.known[PAYMENT_ID].paid

    def away(_: str) -> None:
        raise StripeError("unreachable", "Stripe could not be read: timed out")

    world.draft(make_charge())
    monkeypatch.setattr(world.payments, "cancel", away)
    with pytest.raises(Refused) as caught:
        world.drafts.withdraw(TENANT_A, PAYMENT_ID)
    assert caught.value.code == "stripe_unreachable"


@pytest.mark.parametrize(
    "changes",
    [
        {"amount_minor": 99_900},  # the lines no longer add up
        {"payment_method": CARD_B.payment_method},
        {"currency": "eur"},
        {"metadata": {}},
        {"description": ""},
    ],
)
def test_a_draft_that_cannot_be_shown_truthfully_is_refused(world: World, changes: dict[str, object]) -> None:
    world.draft(make_charge(), **changes)
    assert refusal(world) == "bad_charge"


def test_a_customer_without_a_card_on_file_is_refused(world: World) -> None:
    world.draft(make_charge())
    (world.state / "cards.json").unlink()
    assert refusal(world) == "no_card"
