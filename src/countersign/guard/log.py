"""Reading the guard's log from another process, to know when a charge or a signed request went out.

The guard writes down every request before it lets it go. Whoever waits for a
charge can look there as often as it likes, and ask Stripe only when there is
something to ask.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from countersign.config import Processor
from countersign.guard.request_judge import SIGNED
from countersign.guard.requests import CHARGE
from countersign.ledger import LedgerError, recent_entries
from countersign.request_statements import RequestStatement
from countersign.routes import RouteGrant


def _last(log: Path, kind: str, is_it: Callable[[Mapping[str, Any]], bool]) -> str:
    """When the guard last let such a request out, or "" when the end of its log does not say."""
    try:
        entries = recent_entries(log)
    except LedgerError:
        return ""  # no news; whoever waits doesn't depend on this log alone
    for entry in reversed(entries):
        record = entry["record"]
        if record.get("allowed") is True and record.get("kind") == kind and is_it(record):
            return str(entry.get("ts", ""))
    return ""


def let_through(path: Path, payment_id: str) -> str:
    """When the guard last let this payment's charge out."""
    return _last(path, CHARGE, lambda record: record.get("payment_id") == payment_id)


def request_let_through(path: Path, service: Processor, request_id: str) -> str:
    """When the guard last let this signed request out to the service."""

    def is_it(record: Mapping[str, Any]) -> bool:
        route = RouteGrant(service.host, service.port, str(record.get("method")), str(record.get("path")))
        return RequestStatement.name_of(str(record.get("tenant")), route) == request_id

    return _last(path, SIGNED, is_it)
