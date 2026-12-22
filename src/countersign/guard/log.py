"""Reading the guard's log from another process, to know when a charge went out.

The guard writes down every request before it lets it go. Whoever waits for a
charge can look there as often as it likes, and ask Stripe only when there is
something to ask.
"""

from __future__ import annotations

from pathlib import Path

from countersign.guard.requests import CHARGE
from countersign.ledger import LedgerError, recent_entries


def let_through(path: Path, payment_id: str) -> str:
    """When the guard last let this payment's charge out, or "" when the end of its log does not say."""
    try:
        entries = recent_entries(path)
    except LedgerError:
        return ""  # no news; whoever waits also asks Stripe itself now and then
    for entry in reversed(entries):
        record = entry["record"]
        if (record.get("kind"), record.get("payment_id"), record.get("allowed")) == (CHARGE, payment_id, True):
            return str(entry.get("ts", ""))
    return ""
