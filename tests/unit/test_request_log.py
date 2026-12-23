"""Whoever closes a route sees in the guard's log that the signed request went out."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from countersign.config import Processor
from countersign.guard.log import let_through, request_let_through
from countersign.ledger import Ledger
from countersign.request_statements import RequestStatement
from countersign.routes import RouteGrant

from .service_world import HOST, LOGIN, OLD

pytestmark = pytest.mark.unit

GITHUB = Processor(HOST, 443)
REQUEST = RequestStatement.name_of("me", RouteGrant(HOST, 443, "DELETE", LOGIN))
SENT: dict[str, Any] = {
    "tenant": "me", "kind": "signed", "allowed": True, "method": "DELETE", "path": LOGIN, "payment_id": "",
}  # fmt: skip


def test_only_the_same_request_that_really_went_out_counts(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger-guard.jsonl")
    for other in ({"allowed": False}, {"kind": "open"}, {"path": OLD}, {"method": "GET"}, {"tenant": "ada"}):
        ledger.append("request", {**SENT, **other})
    assert request_let_through(tmp_path / "ledger-guard.jsonl", GITHUB, REQUEST) == ""
    ledger.append("request", SENT)
    assert request_let_through(tmp_path / "ledger-guard.jsonl", GITHUB, REQUEST).startswith("20")
    assert let_through(tmp_path / "ledger-guard.jsonl", "") == ""


def test_a_log_that_is_not_there_says_nothing(tmp_path: Path) -> None:
    assert request_let_through(tmp_path / "ledger-guard.jsonl", GITHUB, REQUEST) == ""
