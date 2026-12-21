"""What a customer signs: one charge, one route, one proposal."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from countersign.canonical import canonical_json
from countersign.routes import RouteGrant, confirm_path
from countersign.statements import ChargeStatement, StatementError, build_statement

from .factories import OTHER_PAYMENT_ID, PAYMENT_ID, STRIPE, TENANT_A, make_charge
from .worlds import CHUNK, NOW, TOKEN, World

pytestmark = pytest.mark.unit


@pytest.fixture
def signed_bytes(tmp_path: Path) -> bytes:
    return World(tmp_path).statement(make_charge())


def test_a_statement_reads_back_from_the_signed_bytes(signed_bytes: bytes) -> None:
    statement = ChargeStatement.from_bytes(signed_bytes)
    assert statement.to_bytes() == signed_bytes
    assert (statement.issued_at, statement.expires_at) == ("2026-12-21T10:05:00Z", "2026-12-21T10:15:00Z")


def test_a_statement_names_everything_the_customer_agrees_to(signed_bytes: bytes) -> None:
    doc = ChargeStatement.from_bytes(signed_bytes).to_dict()
    assert doc["type"] == "countersign.charge-authorization"
    assert (doc["tenant"], doc["sandbox"]) == (TENANT_A.name, TENANT_A.sandbox)
    assert (doc["chunk_id"], doc["review_token"]) == (CHUNK, TOKEN)
    assert doc["route"] == {
        "host": STRIPE.host, "port": STRIPE.port, "method": "POST", "path": confirm_path(PAYMENT_ID),
    }  # fmt: skip
    assert doc["charge"] == make_charge().to_dict()


def test_a_statement_cannot_show_one_charge_and_open_another() -> None:
    with pytest.raises(StatementError, match="does not match"):
        build_statement(
            tenant=TENANT_A, sandbox=TENANT_A.sandbox, chunk_id=CHUNK, review_token=TOKEN,
            route=RouteGrant(STRIPE.host, STRIPE.port, "POST", confirm_path(OTHER_PAYMENT_ID)),
            charge=make_charge(), now=NOW, ttl_seconds=600,
        )  # fmt: skip


def changed(signed: bytes, change: object) -> bytes:
    doc = ChargeStatement.from_bytes(signed).to_dict()
    change(doc)  # type: ignore[operator]
    return canonical_json(doc)


@pytest.mark.parametrize(
    "change",
    [
        lambda doc: doc["charge"]["items"][0].update(amount_minor=1),  # the lines no longer add up
        lambda doc: doc["charge"].update(payment_id=OTHER_PAYMENT_ID),
        lambda doc: doc.update(type="something.else"),
        lambda doc: doc.update(version=2),
        lambda doc: doc.update(expires_at="tomorrow"),
        lambda doc: doc.update(tenant=""),
        lambda doc: doc.update(route="/v1/payment_intents"),
        lambda doc: doc["route"].update(port="443"),
        lambda doc: doc["route"].update(host=7),
        lambda doc: doc["route"].update(extra="x"),
        lambda doc: doc.update(extra="x"),
    ],
)
def test_changed_statements_are_refused(signed_bytes: bytes, change: object) -> None:
    with pytest.raises(StatementError):
        ChargeStatement.from_bytes(changed(signed_bytes, change))


@pytest.mark.parametrize("field", ["type", "version", "tenant", "chunk_id", "route", "charge"])
def test_a_statement_with_a_missing_field_is_refused(signed_bytes: bytes, field: str) -> None:
    with pytest.raises(StatementError):
        ChargeStatement.from_bytes(changed(signed_bytes, lambda doc: doc.pop(field)))


def test_a_second_spelling_of_the_same_statement_is_refused(signed_bytes: bytes) -> None:
    with pytest.raises(StatementError):
        ChargeStatement.from_bytes(signed_bytes + b" ")


def test_a_statement_ends(signed_bytes: bytes) -> None:
    statement = ChargeStatement.from_bytes(signed_bytes)
    assert not statement.expired(datetime(2026, 12, 21, 10, 15, 0, tzinfo=UTC))
    assert statement.expired(datetime(2026, 12, 21, 10, 15, 1, tzinfo=UTC))
