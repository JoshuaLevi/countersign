"""The record of what passed under a standing permission."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from countersign.spend import SpendBook, SpendError, Ticket

from .factories import FILTER, IGNITER, OTHER_PAYMENT_ID, PAYMENT_ID, TENANT_A, make_charge

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)


def ticket(charge: object = None, mandate_id: str = "m-1") -> Ticket:
    return Ticket(mandate_id, TENANT_A.name, "home-a", "chunk-1", charge or make_charge(FILTER))  # type: ignore[arg-type]


@pytest.fixture
def book(tmp_path: Path) -> SpendBook:
    return SpendBook(tmp_path / "ledger-mandate.jsonl", clock=lambda: NOW)


def test_an_empty_book_has_nothing(book: SpendBook) -> None:
    assert book.passed("m-1") == () and book.ticket(PAYMENT_ID) is None


def test_a_charge_is_kept_with_everything_the_customer_would_see(book: SpendBook) -> None:
    book.record(ticket())
    found = book.ticket(PAYMENT_ID)
    assert found is not None and found.charge == make_charge(FILTER) and found.sandbox == "home-a"
    (item,) = book.passed("m-1")
    assert item.at.startswith("2026-12-21T10:05:00") and item.charge == make_charge(FILTER)


def test_judging_the_same_charge_again_counts_it_once(book: SpendBook) -> None:
    book.record(ticket())
    book.record(ticket())
    assert len(book.passed("m-1")) == 1


def test_the_same_payment_cannot_pass_again_as_something_else(book: SpendBook) -> None:
    book.record(ticket())
    with pytest.raises(SpendError, match="different charge"):
        book.record(ticket(make_charge(IGNITER)))


def test_permissions_are_counted_apart_and_one_charge_can_be_left_out(book: SpendBook) -> None:
    book.record(ticket())
    book.record(ticket(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID), "m-2"))
    assert [item.charge.payment_id for item in book.passed("m-2")] == [OTHER_PAYMENT_ID]
    assert book.passed("m-1", excluding=PAYMENT_ID) == ()


def test_an_edited_or_removed_line_stops_everything(book: SpendBook, tmp_path: Path) -> None:
    book.record(ticket())
    book.record(ticket(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID)))
    ledger = tmp_path / "ledger-mandate.jsonl"
    whole = ledger.read_text()
    for damaged in (whole.replace("6400", "1", 1), whole.split("\n", 1)[1]):
        ledger.write_text(damaged)
        with pytest.raises(SpendError, match="damaged"):
            book.passed("m-1")
        with pytest.raises(SpendError, match="damaged"):
            book.record(ticket(make_charge(IGNITER)))
