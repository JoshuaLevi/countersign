"""The record of what passed under a standing permission."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from countersign.cards import CardOnFile
from countersign.mandates import Mandate, new_mandate
from countersign.spend import SpendBook, SpendError, Ticket

from .factories import (
    CARD_A,
    CARD_B,
    FILTER,
    IGNITER,
    OTHER_PAYMENT_ID,
    PAYMENT_ID,
    TENANT_A,
    make_charge,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)


def permission(card: CardOnFile = CARD_A, mandate_id: str = "m-1") -> Mandate:
    return new_mandate(
        card=card, mandate_id=mandate_id, boundary_sha256="0" * 64, daily_minor=10_000, monthly_minor=25_000,
        now=NOW, days=30,
    )  # fmt: skip


HOME = permission()


def ticket(charge: object = None, mandate_id: str = "m-1", tenant: str = TENANT_A.name, chunk_id: str = "chunk-1") -> Ticket:
    return Ticket(mandate_id, tenant, "home-a", chunk_id, charge or make_charge(FILTER))  # type: ignore[arg-type]


@pytest.fixture
def book(tmp_path: Path) -> SpendBook:
    return SpendBook(tmp_path / "ledger-mandate.jsonl", clock=lambda: NOW)


def test_an_empty_book_has_nothing(book: SpendBook) -> None:
    assert book.passed(HOME) == () and book.ticket(PAYMENT_ID) is None


def test_a_charge_is_kept_with_everything_the_customer_would_see(book: SpendBook) -> None:
    book.record(ticket())
    found = book.ticket(PAYMENT_ID)
    assert found is not None and found.charge == make_charge(FILTER) and found.sandbox == "home-a"
    (item,) = book.passed(HOME)
    assert item.at.startswith("2026-12-21T10:05:00") and item.charge == make_charge(FILTER)


def test_judging_the_same_charge_again_counts_it_once(book: SpendBook) -> None:
    book.record(ticket())
    book.record(ticket())
    book.record(ticket(chunk_id="chunk-2"))  # asked for again after the route had closed
    assert len(book.passed(HOME)) == 1


def test_a_charge_that_passes_again_on_another_day_counts_on_that_day(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 31, 23, 50, tzinfo=UTC)]
    book = SpendBook(tmp_path / "ledger-mandate.jsonl", clock=lambda: now[0])
    book.record(ticket())
    now[0] += timedelta(minutes=15)
    book.record(ticket())
    (item,) = book.passed(HOME)
    latest = book.ticket(PAYMENT_ID)
    assert item.at.startswith("2027-01-01") and latest is not None and latest.at == item.at


def test_the_same_payment_cannot_pass_again_as_something_else(book: SpendBook) -> None:
    book.record(ticket())
    with pytest.raises(SpendError, match="different charge"):
        book.record(ticket(make_charge(IGNITER)))


def test_customers_are_counted_apart_and_a_new_permission_does_not_start_at_zero(book: SpendBook) -> None:
    book.record(ticket())
    book.record(ticket(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID), "m-2"))
    assert [item.charge.payment_id for item in book.passed(HOME)] == [PAYMENT_ID, OTHER_PAYMENT_ID]
    assert [item.charge.payment_id for item in book.passed(HOME, excluding=PAYMENT_ID)] == [OTHER_PAYMENT_ID]
    assert book.passed(permission(mandate_id="m-3")) == book.passed(HOME)
    assert book.passed(permission(CARD_B)) == ()


def test_the_limits_belong_to_one_card(book: SpendBook) -> None:
    """Another card on file needs a new permission, and nothing was charged to it yet."""
    book.record(ticket())
    replaced = replace(CARD_A, payment_method="pm_1NewVisa000000000000")
    moved = replace(CARD_A, customer="cus_NewAtStripe00")
    assert len(book.passed(HOME)) == 1
    assert book.passed(permission(replaced)) == () and book.passed(permission(moved)) == ()


def test_an_edited_or_removed_line_stops_everything(book: SpendBook, tmp_path: Path) -> None:
    book.record(ticket())
    book.record(ticket(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID)))
    ledger = tmp_path / "ledger-mandate.jsonl"
    whole = ledger.read_text()
    for damaged in (whole.replace("6400", "1", 1), whole.split("\n", 1)[1]):
        ledger.write_text(damaged)
        with pytest.raises(SpendError, match="damaged"):
            book.passed(HOME)
        with pytest.raises(SpendError, match="damaged"):
            book.record(ticket(make_charge(IGNITER)))
