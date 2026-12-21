"""Statements, payer keys and signatures."""

from __future__ import annotations

import base64
import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import pytest

from countersign.canonical import canonical_json
from countersign.routes import RouteGrant
from countersign.signing import (
    Envelope,
    PayerKey,
    SignatureError,
    SoftwareSigner,
    payer_key_from_jwk,
    verify_envelope,
)
from countersign.statements import OrderStatement, StatementError, build_statement
from countersign.storage import PayerKeyStore, SignatureStore, StorageError

from .factories import TENANT_A, make_order

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
CHUNK = "2d4c4039-c9ab-433c-828f-fb58b72d925e"
TOKEN = "678f31aeb9ba192afb9f15d42080d08b1a611bedd29cb3b9dcf747f6692bb81b"


def make_statement(**overrides: object) -> OrderStatement:
    order = make_order()
    route = RouteGrant("host.docker.internal", 18990, "POST", f"/accounts/acct-a/orders/{order.digest()}")
    statement = build_statement(
        tenant=TENANT_A, sandbox="job-a", chunk_id=CHUNK, review_token=TOKEN, route=route, order=order,
        now=NOW, ttl_seconds=600,
    )
    return dataclasses.replace(statement, **overrides) if overrides else statement  # type: ignore[arg-type]


def enrolled(signer: SoftwareSigner, label: str = "test phone") -> PayerKey:
    return payer_key_from_jwk(signer.public_jwk(), label=label, enrolled_at="2026-12-21T09:00:00Z")


# --- statements -----------------------------------------------------------


def test_statement_round_trips_through_canonical_bytes() -> None:
    statement = make_statement()
    assert OrderStatement.from_bytes(statement.to_bytes()) == statement
    assert statement.issued_at == "2026-12-21T10:05:00Z"
    assert statement.expires_at == "2026-12-21T10:15:00Z"


def test_statement_names_everything_the_payer_agrees_to() -> None:
    doc = make_statement().to_dict()
    assert doc["type"] == "countersign.order-authorization"
    assert doc["tenant"] == "customer-a" and doc["sandbox"] == "job-a"
    assert doc["chunk_id"] == CHUNK and doc["review_token"] == TOKEN
    assert doc["route"]["method"] == "POST"
    assert doc["order"]["total_minor"] == 8450
    assert doc["order"]["delivery_address"] == "Brightside Dental, 12 Dock Street"


def test_statement_route_must_name_the_order_it_shows() -> None:
    # Showing a cheap order while unlocking the route of an expensive one.
    other = make_order(quantity=40)
    with pytest.raises(StatementError, match="does not match"):
        build_statement(
            tenant=TENANT_A, sandbox="job-a", chunk_id=CHUNK, review_token=TOKEN,
            route=RouteGrant("host.docker.internal", 18990, "POST",
                             f"/accounts/acct-a/orders/{other.digest()}"),
            order=make_order(), now=NOW, ttl_seconds=600,
        )


def test_tampered_statement_bytes_are_rejected() -> None:
    doc = make_statement().to_dict()
    doc["order"]["items"][0]["quantity"] = 40  # total and digest no longer fit
    with pytest.raises(StatementError):
        OrderStatement.from_bytes(canonical_json(doc))


@pytest.mark.parametrize("field", ["type", "version", "tenant", "chunk_id", "route", "order"])
def test_statement_with_missing_field_is_rejected(field: str) -> None:
    doc = make_statement().to_dict()
    del doc[field]
    with pytest.raises(StatementError):
        OrderStatement.from_bytes(canonical_json(doc))


def test_non_canonical_statement_bytes_are_rejected() -> None:
    with pytest.raises(StatementError):
        OrderStatement.from_bytes(make_statement().to_bytes() + b" ")


def test_expiry_check() -> None:
    statement = make_statement()
    assert not statement.expired(NOW)
    assert statement.expired(datetime(2026, 12, 21, 10, 15, 1, tzinfo=UTC))


# --- signatures -----------------------------------------------------------


def test_valid_signature_verifies() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    verify_envelope(envelope, enrolled(signer))
    assert envelope.key_id == enrolled(signer).key_id


def test_signature_from_another_key_is_rejected() -> None:
    signer, other = SoftwareSigner.generate(), SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    with pytest.raises(SignatureError):
        verify_envelope(envelope, enrolled(other))


def test_signature_does_not_transfer_to_another_statement() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    forged = dataclasses.replace(envelope, statement=make_statement(chunk_id="other-chunk").to_bytes())
    with pytest.raises(SignatureError):
        verify_envelope(forged, enrolled(signer))


@pytest.mark.parametrize("signature", [b"", b"\x00" * 64, b"\x01" * 63, b"x" * 200])
def test_malformed_signatures_are_rejected(signature: bytes) -> None:
    signer = SoftwareSigner.generate()
    envelope = dataclasses.replace(signer.sign(make_statement().to_bytes()), signature=signature)
    with pytest.raises(SignatureError):
        verify_envelope(envelope, enrolled(signer))


def test_unknown_scheme_is_rejected() -> None:
    signer = SoftwareSigner.generate()
    envelope = dataclasses.replace(signer.sign(b"x"), scheme="rot13")
    with pytest.raises(SignatureError, match="scheme"):
        verify_envelope(envelope, enrolled(signer))


def test_envelope_round_trips_through_json_dict() -> None:
    envelope = SoftwareSigner.generate().sign(make_statement().to_bytes())
    assert Envelope.from_dict(envelope.to_dict()) == envelope
    with pytest.raises(SignatureError):
        Envelope.from_dict({"scheme": "p256-sha256"})


def test_key_id_is_the_rfc7638_thumbprint() -> None:
    # Example key from RFC 7515 A.3; thumbprint computed per RFC 7638.
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
        "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
    }
    key = payer_key_from_jwk(jwk, label="rfc", enrolled_at="2026-12-21T09:00:00Z")
    assert key.key_id == "oKIywvGUpTVTyxMQ3bwIIeQUudfr_CkLMjCE19ECD-U"
    assert PayerKey.from_dict(key.to_dict()) == key


@pytest.mark.parametrize(
    "jwk",
    [
        {"kty": "RSA", "n": "x", "e": "AQAB"},
        {"kty": "EC", "crv": "P-384", "x": "AA", "y": "AA"},
        {"kty": "EC", "crv": "P-256", "x": "AA", "y": "AA"},
        {"kty": "EC", "crv": "P-256", "x": base64.urlsafe_b64encode(b"\x01" * 32).decode(), "y": "!!"},
        {"kty": "EC", "crv": "P-256"},
        "not a jwk",
    ],
)
def test_bad_public_keys_cannot_be_enrolled(jwk: object) -> None:
    with pytest.raises(SignatureError):
        payer_key_from_jwk(jwk, label="x", enrolled_at="2026-12-21T09:00:00Z")  # type: ignore[arg-type]


def test_software_signer_survives_save_and_load(tmp_path: Path) -> None:
    signer = SoftwareSigner.generate()
    path = tmp_path / "payer.pem"
    signer.save(path)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    again = SoftwareSigner.load(path)
    verify_envelope(again.sign(b"hello"), enrolled(signer))


# --- stores ---------------------------------------------------------------


def test_payer_keys_are_stored_per_tenant(tmp_path: Path) -> None:
    store = PayerKeyStore(tmp_path / "payers")
    key_a, key_b = enrolled(SoftwareSigner.generate()), enrolled(SoftwareSigner.generate())
    assert store.keys("customer-a") == ()
    store.enroll("customer-a", key_a)
    store.enroll("customer-b", key_b)
    assert store.keys("customer-a") == (key_a,)
    assert store.find("customer-a", key_a.key_id) == key_a
    assert store.find("customer-a", key_b.key_id) is None
    with pytest.raises(StorageError, match="already enrolled"):
        store.enroll("customer-a", key_a)


def test_signature_store_round_trip(tmp_path: Path) -> None:
    store = SignatureStore(tmp_path / "signatures")
    envelope = SoftwareSigner.generate().sign(make_statement().to_bytes())
    assert store.get(CHUNK) is None
    store.put(CHUNK, envelope)
    assert store.get(CHUNK) == envelope


@pytest.mark.parametrize("name", ["../escape", "a/b", "", ".", "x" * 200, "semi;colon"])
def test_stores_refuse_unsafe_names(tmp_path: Path, name: str) -> None:
    envelope = SoftwareSigner.generate().sign(b"x")
    with pytest.raises(StorageError):
        SignatureStore(tmp_path / "s").put(name, envelope)
    with pytest.raises(StorageError):
        SignatureStore(tmp_path / "s").get(name)
    with pytest.raises(StorageError):
        PayerKeyStore(tmp_path / "p").keys(name)


def test_corrupt_files_fail_closed(tmp_path: Path) -> None:
    directory = tmp_path / "signatures"
    directory.mkdir()
    (directory / f"{CHUNK}.json").write_text("{not json")
    with pytest.raises(StorageError):
        SignatureStore(directory).get(CHUNK)
