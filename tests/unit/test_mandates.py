"""The standing permission a customer signs once, and what falls outside it."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest

from countersign.charges import ChargeItem
from countersign.mandates import Mandate, MandateError, Passed, breaches, new_mandate

from .factories import CARD_A, CARD_B, FILTER, IGNITER, OTHER_PAYMENT_ID, TENANT_A, make_charge

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
BOUNDARY = "ab" * 32


def mandate(**overrides: Any) -> Mandate:
    base = new_mandate(
        card=CARD_A, mandate_id="m-1", boundary_sha256=BOUNDARY, daily_minor=10_000,
        monthly_minor=25_000, now=NOW, days=365,
    )  # fmt: skip
    return dataclasses.replace(base, **overrides)


def passed(minor: int, at: str = "2026-12-03T09:00:00.000+00:00", visit: str = "2026-12-03") -> Passed:
    charge = make_charge(FILTER, payment_id=OTHER_PAYMENT_ID, visit=visit)
    return Passed(at, dataclasses.replace(charge, amount_minor=minor))


def test_a_small_charge_has_no_breaches() -> None:
    assert breaches(mandate(), make_charge(FILTER), (), NOW) == ()


def test_round_trip_through_the_signed_bytes() -> None:
    original = mandate()
    assert Mandate.from_bytes(original.to_bytes()) == original
    assert original.expires_at == "2027-12-21T10:05:00Z" and original.card == "Visa ending 4242"
    assert original.tenant == TENANT_A.name


def test_a_large_repair_is_more_than_a_day_or_a_month_may_cost() -> None:
    assert breaches(mandate(), make_charge(IGNITER), (), NOW) == (
        "USD 385.00 is more than the USD 100.00 allowed in one day",
        "USD 385.00 is more than the USD 250.00 allowed in one month",
    )


def test_exactly_the_limit_still_fits() -> None:
    hundred = (ChargeItem("Filter cartridge", 10_000),)
    assert breaches(mandate(), make_charge(hundred), (), NOW) == ()
    assert breaches(mandate(monthly_minor=10_000), make_charge(hundred), (), NOW) == ()


def test_a_bill_cut_in_pieces_is_still_one_day() -> None:
    """The agent names the visits, so a limit per visit would hold only as long as the agent is honest."""
    today = passed(3_601, at="2026-12-21T00:00:00.000+00:00", visit="another name for the same visit")
    found = breaches(mandate(), make_charge(FILTER), (today,), NOW)
    assert found == ("USD 64.00 is more than what is left today (USD 63.99 of USD 100.00)",)
    yesterday = passed(10_000, at="2026-12-20T23:59:59.999+00:00", visit="2026-12-19")
    assert breaches(mandate(), make_charge(FILTER), (yesterday,), NOW) == ()


def test_the_month_adds_up() -> None:
    small = make_charge(FILTER)  # USD 64.00
    assert breaches(mandate(), small, (passed(18_600),), NOW) == ()
    found = breaches(mandate(), small, (passed(18_601),), NOW)
    assert found == ("USD 64.00 is more than what is left this month (USD 63.99 of USD 250.00)",)


def test_last_month_does_not_count() -> None:
    november = passed(25_000, at="2026-11-30T23:59:59.000+00:00", visit="2026-11-30")
    assert breaches(mandate(), make_charge(FILTER), (november,), NOW) == ()


def test_the_same_visit_is_not_charged_twice() -> None:
    found = breaches(mandate(), make_charge(FILTER), (passed(100, visit="2026-12-18"),), NOW)
    assert found == ("visit 2026-12-18 was already charged without a question",)


def test_expiry_another_card_and_another_currency_are_outside() -> None:
    late = datetime(2027, 12, 21, 10, 5, 1, tzinfo=UTC)
    assert "the standing permission expired at 2027-12-21T10:05:00Z" in breaches(mandate(), make_charge(FILTER), (), late)
    assert breaches(mandate(), make_charge(FILTER, card=CARD_B), (), NOW) == ("the charge is on another card",)
    euros = make_charge(FILTER, currency="eur")
    assert breaches(mandate(), euros, (), NOW) == ("the charge is in eur, the permission in usd",)


def test_every_breach_is_listed_not_just_the_first() -> None:
    late = datetime(2028, 1, 1, tzinfo=UTC)
    found = breaches(mandate(), make_charge(IGNITER, card=CARD_B), (), late)
    assert len(found) == 4 and "expired" in found[0] and "another card" in found[1]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("daily_minor", 0), ("daily_minor", True), ("daily_minor", "100"), ("daily_minor", 1.5),
        ("monthly_minor", -5), ("monthly_minor", 9_999),  # less than one day may cost
        ("boundary_sha256", "xyz"), ("mandate_id", "../x"), ("tenant", ""), ("expires_at", "next week"),
        ("currency", "USD"), ("currency", "jpy"), ("customer", "someone"), ("payment_method", "4242424242424242"),
        ("card", "Visa \u202e4242"), ("card", "x" * 200),
    ],
)  # fmt: skip
def test_malformed_permissions_are_refused(field: str, value: Any) -> None:
    with pytest.raises(MandateError):
        Mandate.from_dict({**mandate().to_dict(), field: value})


def test_unknown_missing_or_foreign_fields_are_refused() -> None:
    doc = mandate().to_dict()
    for wrong in (
        {**doc, "extra": 1},
        {key: value for key, value in doc.items() if key != "monthly_minor"},
        {**doc, "type": "countersign.charge-authorization"},
        {**doc, "version": 2},
        [],
    ):
        with pytest.raises(MandateError):
            Mandate.from_dict(wrong)
    with pytest.raises(MandateError):
        Mandate.from_bytes(b'{"not": "canonical" }')


@pytest.mark.parametrize("days", [0, -1, 367, True, 1.5])
def test_a_permission_runs_for_a_day_up_to_a_year(days: Any) -> None:
    with pytest.raises(MandateError):
        new_mandate(card=CARD_A, mandate_id="m-1", boundary_sha256=BOUNDARY, daily_minor=1,
                    monthly_minor=1, now=NOW, days=days)  # fmt: skip
