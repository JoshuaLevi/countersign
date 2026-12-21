"""The mock supplier: quoting is free, ordering consumes exactly one quote."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from countersign.supplier.catalogue import Catalogue, CatalogueError, Part
from countersign.supplier.store import (
    QuoteAlreadyOrdered,
    QuoteExpired,
    QuoteStore,
    SupplierError,
    UnknownPart,
    UnknownQuote,
)

pytestmark = pytest.mark.unit

ADDRESS = "Brightside Dental, 12 Dock Street"


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def make_catalogue() -> Catalogue:
    return Catalogue(
        supplier="Northside Parts",
        currency="USD",
        parts=(
            Part("SD-1042", "Laptop SSD 1 TB", ("norvik-n14-2023",), 6450, ""),
            Part("TP-0500", "Laptop thermal paste", ("universal",), 1000, ""),
        ),
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> QuoteStore:
    counter = iter(range(1, 10_000))
    return QuoteStore(
        make_catalogue(),
        ttl_seconds=1800,
        clock=clock,
        new_id=lambda prefix: f"{prefix}_{next(counter):06d}",
    )


def quote(store: QuoteStore, account: str = "acct-a", quantity: int = 1):
    return store.create_quote(
        account, [("SD-1042", quantity), ("TP-0500", 2)], ADDRESS, "ticket-1001"
    )


def test_quote_uses_catalogue_prices_not_the_callers(store: QuoteStore) -> None:
    record = quote(store)
    assert record.order.total_minor == 6450 + 2 * 1000
    assert record.order.currency == "USD"
    assert record.order.supplier == "Northside Parts"
    assert record.status == "open"
    assert record.digest == record.order.digest()


def test_quote_records_validity_window(store: QuoteStore) -> None:
    record = quote(store)
    assert record.order.created_at == "2026-12-21T10:00:00Z"
    assert record.order.expires_at == "2026-12-21T10:30:00Z"


def test_two_identical_requests_give_two_different_quotes(store: QuoteStore) -> None:
    # Each quote is single-use, so the same shopping list twice must not
    # collapse into one digest.
    assert quote(store).digest != quote(store).digest


def test_unknown_part_is_rejected(store: QuoteStore) -> None:
    with pytest.raises(UnknownPart):
        store.create_quote("acct-a", [("NOPE-1", 1)], ADDRESS, "ticket-1001")


@pytest.mark.parametrize(
    ("lines", "address", "reference"),
    [
        ([], ADDRESS, "ticket-1"),
        ([("SD-1042", 0)], ADDRESS, "ticket-1"),
        ([("SD-1042", 100_000)], ADDRESS, "ticket-1"),
        ([("SD-1042", 1)], "", "ticket-1"),
        ([("SD-1042", 1)], "x" * 500, "ticket-1"),
        ([("SD-1042", 1)], ADDRESS, "bad reference with spaces"),
        ([("SD-1042", 1)] * 60, ADDRESS, "ticket-1"),
    ],
)
def test_invalid_quote_requests_are_rejected(
    store: QuoteStore, lines: list[tuple[str, int]], address: str, reference: str
) -> None:
    with pytest.raises(SupplierError) as info:
        store.create_quote("acct-a", lines, address, reference)
    assert info.value.status == 422


def test_get_quote_is_scoped_to_the_account(store: QuoteStore) -> None:
    record = quote(store, account="acct-a")
    assert store.get_quote("acct-a", record.digest) == record
    with pytest.raises(UnknownQuote):
        store.get_quote("acct-b", record.digest)


def test_order_consumes_the_quote(store: QuoteStore) -> None:
    record = quote(store)
    placed = store.place_order("acct-a", record.digest)
    assert placed.status == "ordered"
    assert placed.order_id == "ord_000002"
    assert placed.order == record.order
    assert store.get_quote("acct-a", record.digest).status == "ordered"
    assert [r.digest for r in store.list_orders("acct-a")] == [record.digest]


def test_second_order_for_the_same_quote_is_refused(store: QuoteStore) -> None:
    record = quote(store)
    store.place_order("acct-a", record.digest)
    with pytest.raises(QuoteAlreadyOrdered) as info:
        store.place_order("acct-a", record.digest)
    assert info.value.status == 409
    assert len(store.list_orders("acct-a")) == 1


def test_another_account_cannot_order_the_quote(store: QuoteStore) -> None:
    record = quote(store, account="acct-a")
    with pytest.raises(UnknownQuote):
        store.place_order("acct-b", record.digest)
    assert store.list_orders("acct-a") == ()


def test_unknown_digest_is_refused(store: QuoteStore) -> None:
    with pytest.raises(UnknownQuote):
        store.place_order("acct-a", "0" * 64)


def test_expired_quote_cannot_be_ordered(store: QuoteStore, clock: FakeClock) -> None:
    record = quote(store)
    clock.advance(1801)
    with pytest.raises(QuoteExpired) as info:
        store.place_order("acct-a", record.digest)
    assert info.value.status == 410


def test_simultaneous_orders_place_exactly_one(store: QuoteStore) -> None:
    record = quote(store)
    start = threading.Barrier(24)
    outcomes: list[str] = []
    lock = threading.Lock()

    def attempt() -> None:
        start.wait()
        try:
            store.place_order("acct-a", record.digest)
            outcome = "placed"
        except QuoteAlreadyOrdered:
            outcome = "refused"
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=attempt) for _ in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("placed") == 1
    assert outcomes.count("refused") == 23
    assert len(store.list_orders("acct-a")) == 1


def test_catalogue_search_by_device_includes_universal_parts() -> None:
    skus = {part.sku for part in make_catalogue().search(fits="norvik-n14-2023")}
    assert skus == {"SD-1042", "TP-0500"}


def test_catalogue_search_by_text_is_case_insensitive() -> None:
    assert [p.sku for p in make_catalogue().search(query="LAPTOP SSD")] == ["SD-1042"]


def test_catalogue_from_dict_validates() -> None:
    doc = {
        "supplier": "S",
        "currency": "USD",
        "parts": [{"sku": "A", "name": "a", "fits": ["x"], "unit_price_minor": 1, "notes": ""}],
    }
    assert Catalogue.from_dict(doc).find("A") is not None
    with pytest.raises(CatalogueError):
        Catalogue.from_dict({**doc, "parts": [{"sku": "A"}]})
    with pytest.raises(CatalogueError):
        Catalogue.from_dict({**doc, "parts": doc["parts"] * 2})
