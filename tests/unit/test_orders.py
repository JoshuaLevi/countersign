"""An order document is what the payer signs; its digest is the route the agent asks for."""

import dataclasses

import pytest

from countersign.orders import LineItem, Order, OrderError, format_money, order_total

pytestmark = pytest.mark.unit


def make_order(**overrides: object) -> Order:
    items = (
        LineItem(sku="SD-1042", name="Laptop SSD 1 TB", quantity=1, unit_price_minor=6450),
        LineItem(sku="TP-0500", name="Laptop thermal paste, 4 g", quantity=2, unit_price_minor=1000),
    )
    base = {
        "quote_id": "q_000001",
        "account": "acct-a",
        "supplier": "Northside Parts",
        "currency": "EUR",
        "items": items,
        "delivery_address": "Brightside Dental, 12 Dock Street",
        "reference": "ticket-1001",
        "total_minor": 8450,
        "created_at": "2026-12-21T10:00:00Z",
        "expires_at": "2026-12-21T10:30:00Z",
    }
    return Order(**{**base, **overrides})  # type: ignore[arg-type]


def test_total_is_sum_of_lines() -> None:
    assert order_total(make_order().items) == 8450


def test_digest_is_64_hex_and_stable() -> None:
    digest = make_order().digest()
    assert len(digest) == 64 and int(digest, 16) >= 0
    assert digest == make_order().digest()


@pytest.mark.parametrize(
    "change",
    [
        {"delivery_address": "Somewhere else"},
        {"quote_id": "q_000002"},
        {"account": "acct-b"},
        {"currency": "USD"},
        {"reference": "ticket-1002"},
    ],
)
def test_any_changed_field_changes_the_digest(change: dict[str, object]) -> None:
    assert make_order(**change).digest() != make_order().digest()


def test_changed_quantity_changes_the_digest() -> None:
    original = make_order()
    more = dataclasses.replace(original.items[0], quantity=40)
    changed = dataclasses.replace(
        original, items=(more, original.items[1]), total_minor=40 * 6450 + 2000
    )
    assert changed.digest() != original.digest()


def test_round_trip_through_dict() -> None:
    order = make_order()
    assert Order.from_dict(order.to_dict()) == order


def test_from_dict_rejects_wrong_total() -> None:
    doc = {**make_order().to_dict(), "total_minor": 1}
    with pytest.raises(OrderError, match="total"):
        Order.from_dict(doc)


def test_from_dict_rejects_unknown_fields() -> None:
    doc = {**make_order().to_dict(), "note": "customer agreed by phone"}
    with pytest.raises(OrderError, match="unexpected"):
        Order.from_dict(doc)


def test_from_dict_rejects_missing_fields() -> None:
    doc = make_order().to_dict()
    del doc["delivery_address"]
    with pytest.raises(OrderError, match="missing"):
        Order.from_dict(doc)


@pytest.mark.parametrize("quantity", [0, -1, True, "2", 1.0])
def test_quantity_must_be_a_positive_integer(quantity: object) -> None:
    doc = make_order().to_dict()
    doc["items"][0]["quantity"] = quantity
    with pytest.raises(OrderError):
        Order.from_dict(doc)


def test_an_order_needs_at_least_one_line() -> None:
    doc = {**make_order().to_dict(), "items": [], "total_minor": 0}
    with pytest.raises(OrderError, match="at least one"):
        Order.from_dict(doc)


def test_format_money() -> None:
    assert format_money(8450, "EUR") == "EUR 84.50"
    assert format_money(5, "USD") == "USD 0.05"
    assert format_money(123456, "USD") == "USD 1,234.56"
