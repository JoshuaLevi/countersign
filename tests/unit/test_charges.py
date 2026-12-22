"""The bill a customer signs has to add up and has to look like its bytes."""

import json

import pytest

from countersign.charges import (
    MAX_AMOUNT_MINOR,
    Charge,
    ChargeError,
    ChargeItem,
    format_money,
    items_from_text,
    items_to_text,
)

pytestmark = pytest.mark.unit

ITEMS = (ChargeItem("Heater igniter kit", 18500), ChargeItem("Labor, 2 hours", 20000))


def make(**changes) -> dict:
    charge = Charge(
        payment_id="pi_3UpE56KC9wXdyd0W0wf8hxJH", amount_minor=38500, currency="usd",
        customer="cus_VqvwSEzFAY8la8", payment_method="pm_1UpE56KC9wXdyd0W", card="Visa ending 4242",
        visit="2026-12-18", description="The heater no longer lit. Igniter replaced and tested.",
        items=ITEMS, created_at="2026-12-18T16:04:00Z",
    )  # fmt: skip
    return {**charge.to_dict(), **changes}


def test_round_trip():
    doc = make()
    assert Charge.from_dict(doc).to_dict() == doc


def test_lines_must_add_up_to_the_amount():
    with pytest.raises(ChargeError, match="add up"):
        Charge.from_dict(make(amount_minor=38501))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount_minor", 0), ("amount_minor", True), ("amount_minor", "38500"), ("currency", "USD"),
        ("currency", "jpy"), ("payment_id", "pi_*"), ("payment_id", "pi_3Up/confirm"),
        ("customer", "someone"), ("payment_method", ""), ("card", " "), ("visit", "../2026"),
        ("description", ""), ("description", "x" * 301), ("description", "total \u202e00.21"),
        ("description", "two\nlines"), ("items", []), ("created_at", "yesterday"),
    ],
)  # fmt: skip
def test_refuses_a_malformed_charge(field, value):
    with pytest.raises(ChargeError):
        Charge.from_dict(make(**{field: value}))


def test_refuses_missing_and_extra_fields():
    doc = make()
    with pytest.raises(ChargeError, match="exactly"):
        Charge.from_dict({k: v for k, v in doc.items() if k != "card"})
    with pytest.raises(ChargeError, match="exactly"):
        Charge.from_dict({**doc, "tip_minor": 100})


def test_items_survive_the_trip_through_stripe_metadata():
    text = items_to_text(ITEMS)
    assert items_from_text(text) == ITEMS
    assert len(text) <= 500


@pytest.mark.parametrize(
    "text",
    [
        "", "[]", "{}", "nope", '["a"]', '[{"text":"a"}]', '[{"text":"a","amount_minor":-1}]',
        '[{"text":"a","amount_minor":1.5}]', '[{"text":"a","amount_minor":100,"free":true}]',
        '[{"text":"a","amount_minor":1},{"text":"a","amount_minor":1,"amount_minor":2}]',
        json.dumps([{"text": "a", "amount_minor": 1}] * 13),
    ],
)  # fmt: skip
def test_refuses_items_it_does_not_fully_understand(text):
    with pytest.raises(ChargeError):
        items_from_text(text)


@pytest.mark.parametrize("amount", [0, -100, True, "100", 1.5, None, MAX_AMOUNT_MINOR + 1])
def test_every_line_has_a_real_amount(amount):
    with pytest.raises(ChargeError, match="whole number of cents"):
        ChargeItem.from_dict({"text": "Filter", "amount_minor": amount})
    with pytest.raises(ChargeError):
        Charge.from_dict(make(amount_minor=amount))


def test_the_limits_themselves_still_fit():
    assert ChargeItem.from_dict({"text": "Filter", "amount_minor": MAX_AMOUNT_MINOR}).amount_minor == MAX_AMOUNT_MINOR
    assert len(Charge.from_dict(make(description="x" * 300)).description) == 300
    one = ChargeItem("", 100)
    room = 500 - len(items_to_text((one,) * 7))
    texts = ["x" * (room // 7)] * 6 + ["x" * (room - 6 * (room // 7))]
    full = tuple(ChargeItem(text, 100) for text in texts)
    assert len(items_to_text(full)) == 500 and items_from_text(items_to_text(full)) == full


def test_lines_that_are_not_text_or_too_long_are_refused():
    for wrong in (None, ["a"], "[" + " " * 500 + "]"):
        with pytest.raises(ChargeError, match="missing or too long"):
            items_from_text(wrong)


def test_refuses_items_too_long_for_stripe():
    with pytest.raises(ChargeError, match="500"):
        items_to_text(tuple(ChargeItem("x" * 79, 100) for _ in range(8)))


def test_money_is_readable():
    assert format_money(148500, "usd") == "USD 1,485.00"
    assert format_money(5, "eur") == "EUR 0.05"
