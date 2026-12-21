"""The standing permission a customer signs once, and what falls outside it."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest

from countersign.mandates import Mandate, MandateError, breaches, new_mandate

from .factories import TENANT_A, make_order

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
BOUNDARY = "ab" * 32


def mandate(**overrides: Any) -> Mandate:
    base = new_mandate(
        tenant=TENANT_A, mandate_id="m-1", boundary_sha256=BOUNDARY, currency="USD",
        budget_minor=20000, max_line_quantity=2, delivery_address="Brightside Dental, 12 Dock Street",
        now=NOW, days=7,
    )  # fmt: skip
    return dataclasses.replace(base, **overrides)


def test_an_order_inside_the_permission_has_no_breaches() -> None:
    assert breaches(mandate(), make_order(), spent_minor=0, now=NOW) == ()


def test_round_trip_through_the_signed_bytes() -> None:
    original = mandate()
    assert Mandate.from_bytes(original.to_bytes()) == original
    assert original.expires_at == "2026-12-28T10:05:00Z" and original.account == "acct-a"


def test_too_many_of_one_part_is_outside() -> None:
    found = breaches(mandate(), make_order(quantity=40), spent_minor=0, now=NOW)
    assert any("40 x Laptop SSD 1 TB, performance" in reason and "2 per part" in reason for reason in found)


def test_another_address_is_outside() -> None:
    order = make_order(delivery_address="Unit 7, 44 Canal Road (customer agreed by phone)")
    found = breaches(mandate(), order, spent_minor=0, now=NOW)
    assert found == ("delivery to 'Unit 7, 44 Canal Road (customer agreed by phone)' is not the agreed address",)


def test_the_budget_counts_what_was_already_spent() -> None:
    order = make_order()  # USD 84.50
    assert breaches(mandate(), order, spent_minor=11550, now=NOW) == ()
    found = breaches(mandate(), order, spent_minor=11551, now=NOW)
    assert found == ("USD 84.50 is more than what is left of the budget (USD 84.49 of USD 200.00)",)


def test_expiry_other_account_and_other_currency_are_outside() -> None:
    late = datetime(2026, 12, 28, 10, 5, 1, tzinfo=UTC)
    assert breaches(mandate(), make_order(), spent_minor=0, now=late) == (
        "the standing permission expired at 2026-12-28T10:05:00Z",
    )
    assert "the order is on another account" in breaches(mandate(), make_order(account="acct-b"), 0, NOW)
    assert "the order is in EUR, the permission in USD" in breaches(mandate(), make_order(currency="EUR"), 0, NOW)


def test_every_breach_is_listed_not_just_the_first() -> None:
    order = make_order(quantity=40, delivery_address="Elsewhere")
    assert len(breaches(mandate(), order, spent_minor=0, now=NOW)) == 3


def test_whitespace_in_the_address_does_not_matter_but_wording_does() -> None:
    assert breaches(mandate(), make_order(delivery_address=" Brightside Dental,  12 Dock Street "), 0, NOW) == ()
    assert breaches(mandate(), make_order(delivery_address="Brightside Dental, 12 Dock Street, rear door"), 0, NOW)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("budget_minor", 0), ("budget_minor", -5), ("budget_minor", True), ("budget_minor", "200"),
        ("max_line_quantity", 0), ("max_line_quantity", 1.5),
        ("delivery_address", ""), ("boundary_sha256", "xyz"), ("mandate_id", "../x"),
        ("expires_at", "next week"), ("currency", "usd"), ("tenant", ""),
    ],
)  # fmt: skip
def test_malformed_permissions_are_refused(field: str, value: Any) -> None:
    doc = {**mandate().to_dict(), field: value}
    with pytest.raises(MandateError):
        Mandate.from_dict(doc)


def test_unknown_or_missing_fields_are_refused() -> None:
    doc = mandate().to_dict()
    with pytest.raises(MandateError):
        Mandate.from_dict({**doc, "extra": 1})
    with pytest.raises(MandateError):
        Mandate.from_dict({k: v for k, v in doc.items() if k != "budget_minor"})
    with pytest.raises(MandateError):
        Mandate.from_dict({**doc, "type": "countersign.order-authorization"})
    with pytest.raises(MandateError):
        Mandate.from_bytes(b'{"not": "canonical" }')


def test_a_permission_cannot_be_drafted_with_silly_terms() -> None:
    with pytest.raises(MandateError):
        mandate_with_days(0)
    with pytest.raises(MandateError):
        mandate_with_days(400)


def mandate_with_days(days: int) -> Mandate:
    return new_mandate(
        tenant=TENANT_A, mandate_id="m-1", boundary_sha256=BOUNDARY, currency="USD",
        budget_minor=20000, max_line_quantity=2, delivery_address="Brightside Dental", now=NOW, days=days,
    )  # fmt: skip
