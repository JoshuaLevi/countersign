"""The guard's own log says when a charge went out, without asking Stripe."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from countersign.guard.log import let_through
from countersign.ledger import Ledger, recent_entries

from .factories import OTHER_PAYMENT_ID, PAYMENT_ID

pytestmark = pytest.mark.unit

FIRST, LATER = datetime(2026, 12, 21, 10, 5, tzinfo=UTC), datetime(2026, 12, 21, 10, 6, tzinfo=UTC)


def note(path: Path, moment: datetime = FIRST, **record: Any) -> None:
    base = {"kind": "charge", "payment_id": PAYMENT_ID, "allowed": True}
    Ledger(path, clock=lambda: moment).append("request", {**base, **record})


def test_the_latest_time_a_charge_was_let_out(tmp_path: Path) -> None:
    path = tmp_path / "ledger-guard.jsonl"
    note(path)
    note(path, LATER)
    note(path, LATER, payment_id=OTHER_PAYMENT_ID)
    assert let_through(path, PAYMENT_ID) == "2026-12-21T10:06:00.000+00:00"


def test_refused_charges_and_other_requests_do_not_count(tmp_path: Path) -> None:
    path = tmp_path / "ledger-guard.jsonl"
    note(path, allowed=False)
    note(path, kind="read")
    assert let_through(path, PAYMENT_ID) == ""


def test_without_a_readable_log_there_is_no_news(tmp_path: Path) -> None:
    path = tmp_path / "ledger-guard.jsonl"
    assert let_through(path, PAYMENT_ID) == ""
    path.mkdir()
    assert let_through(path, PAYMENT_ID) == ""


def test_only_the_end_of_a_long_log_is_read_and_half_a_line_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "ledger-guard.jsonl"
    for number in range(40):
        note(path, payment_id=f"pi_{number}")
    with path.open("ab") as handle:
        handle.write(b'{"kind": "request", "rec')  # the guard is writing this very moment
    seen = [entry["record"]["payment_id"] for entry in recent_entries(path, most_bytes=2_000)]
    assert seen[-1] == "pi_39" and 3 <= len(seen) < 10
    assert len(recent_entries(path)) == 40
