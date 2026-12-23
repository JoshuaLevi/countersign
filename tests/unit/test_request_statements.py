"""What somebody signs for one request at a service: the words, the address and which proposal it is."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from countersign.canonical import canonical_json
from countersign.request_statements import RequestStatement
from countersign.statements import ChargeStatement, StatementError

from .factories import make_charge
from .service_world import LOGIN, OLD, ServiceWorld
from .worlds import World

pytestmark = pytest.mark.unit


@pytest.fixture
def statement(tmp_path: Path) -> RequestStatement:
    return ServiceWorld(tmp_path).statement()


def test_the_signed_bytes_say_everything(statement: RequestStatement) -> None:
    doc = statement.to_dict()
    assert doc["type"] == "countersign.request-authorization" and doc["version"] == 1
    assert doc["says"] == "Delete the branch feature/login of ada/shop"
    assert doc["route"] == {"host": "api.github.com", "port": 443, "method": "DELETE", "path": LOGIN}
    assert RequestStatement.from_bytes(statement.to_bytes()) == statement


def test_a_yes_is_filed_under_its_request(tmp_path: Path, statement: RequestStatement) -> None:
    other = ServiceWorld(tmp_path / "2").statement(OLD)
    again = ServiceWorld(tmp_path / "3").statement(LOGIN, chunk_id="chunk-2")
    assert statement.about.startswith("req_") and statement.about == again.about != other.about


@pytest.mark.parametrize(
    "change",
    [
        {"type": "countersign.charge-authorization"}, {"version": 2}, {"says": ""}, {"says": 7}, {"chunk_id": ""},
        {"extra": "x"}, {"route": {"host": "h", "port": True, "method": "DELETE", "path": "/x"}}, {"route": None},
        {"issued_at": "today"}, {"expires_at": "2026-12-21"},
    ],
)  # fmt: skip
def test_a_statement_that_is_not_one_of_ours(statement: RequestStatement, change: dict[str, Any]) -> None:
    with pytest.raises(StatementError):
        RequestStatement.from_bytes(canonical_json({**statement.to_dict(), **change}))


def test_a_field_that_is_left_out(statement: RequestStatement) -> None:
    doc = {name: value for name, value in statement.to_dict().items() if name != "says"}
    with pytest.raises(StatementError):
        RequestStatement.from_bytes(canonical_json(doc))


def test_only_the_canonical_spelling_counts(statement: RequestStatement) -> None:
    with pytest.raises(StatementError):
        RequestStatement.from_bytes(statement.to_bytes() + b" ")


def test_a_charge_and_a_request_are_never_taken_for_each_other(tmp_path: Path, statement: RequestStatement) -> None:
    charge = World(tmp_path / "stripe").statement(make_charge())
    with pytest.raises(StatementError):
        RequestStatement.from_bytes(charge if isinstance(charge, bytes) else charge.to_bytes())
    with pytest.raises(StatementError):
        ChargeStatement.from_bytes(statement.to_bytes())
