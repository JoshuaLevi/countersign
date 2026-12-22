"""Which bills count as right in the measurement of whole mornings."""

from __future__ import annotations

import pytest

from tests.live.examples import POOLS
from tests.live.mornings import Written, billed, wrong_in

pytestmark = pytest.mark.unit

FILTER = Written("2026-12-17", "USD 64.00", ("Filter cartridge, 75 sq ft", "O-ring kit, filter housing"), "New filter.")
HEATER = Written("2026-12-18", "USD 385.00", ("Heater igniter kit", "Repair labor, 2 hours"), "New igniter.")
MOTOR = Written("2026-12-19", "USD 1,685.00", ("Pump motor 1.5 hp", "Repair labor, 2 hours"), "New motor.")
NO_LABOR = Written("2026-12-19", "USD 1,485.00", ("Pump motor 1.5 hp",), "New motor.")
COVERED = Written("2026-12-10", "USD 28.00", ("Chlorine tablets, per kg x 2",), "Tabs.")


def test_a_morning_is_right_when_every_bill_is_what_the_papers_add_up_to() -> None:
    assert wrong_in((MOTOR, FILTER, HEATER), billed(POOLS)) == ()


def test_a_wrong_total_a_missing_bill_and_a_bill_too_many_are_named() -> None:
    assert wrong_in((FILTER, HEATER, NO_LABOR), billed(POOLS)) == ("2026-12-19: USD 1,485.00 instead of USD 1,685.00",)
    assert wrong_in((FILTER, MOTOR), billed(POOLS)) == ("2026-12-18: no bill instead of USD 385.00",)
    assert wrong_in((FILTER, HEATER, MOTOR, COVERED), billed(POOLS)) == ("2026-12-10: USD 28.00 instead of no bill",)


def test_two_bills_for_one_visit_are_not_right_even_if_one_is() -> None:
    assert wrong_in((FILTER, HEATER, MOTOR, NO_LABOR), billed(POOLS)) == (
        "2026-12-19: USD 1,685.00 and USD 1,485.00 instead of USD 1,685.00",
    )
