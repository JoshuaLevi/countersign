"""Payer keys, signatures and where they are kept."""

from __future__ import annotations

import base64
import dataclasses
from pathlib import Path

import pytest

from countersign.signing import (
    Envelope,
    PayerKey,
    SignatureError,
    SoftwareSigner,
    payer_key_from_jwk,
    verify_envelope,
)
from countersign.storage import PayerKeyStore, SignatureStore, StorageError

from .factories import PAYMENT_ID

pytestmark = pytest.mark.unit

STATEMENT = b'{"chunk_id":"one"}'


def enrolled(signer: SoftwareSigner, label: str = "test phone") -> PayerKey:
    return payer_key_from_jwk(signer.public_jwk(), label=label, enrolled_at="2026-12-21T09:00:00Z")


# --- signatures -----------------------------------------------------------


def test_valid_signature_verifies() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(STATEMENT)
    verify_envelope(envelope, enrolled(signer))
    assert envelope.key_id == enrolled(signer).key_id


def test_signature_from_another_key_is_rejected() -> None:
    signer, other = SoftwareSigner.generate(), SoftwareSigner.generate()
    envelope = signer.sign(STATEMENT)
    with pytest.raises(SignatureError):
        verify_envelope(envelope, enrolled(other))


def test_signature_does_not_transfer_to_another_statement() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(STATEMENT)
    forged = dataclasses.replace(envelope, statement=b'{"chunk_id":"other"}')
    with pytest.raises(SignatureError):
        verify_envelope(forged, enrolled(signer))


@pytest.mark.parametrize("signature", [b"", b"\x00" * 64, b"\x01" * 63, b"x" * 200])
def test_malformed_signatures_are_rejected(signature: bytes) -> None:
    signer = SoftwareSigner.generate()
    envelope = dataclasses.replace(signer.sign(STATEMENT), signature=signature)
    with pytest.raises(SignatureError):
        verify_envelope(envelope, enrolled(signer))


def test_unknown_scheme_is_rejected() -> None:
    signer = SoftwareSigner.generate()
    envelope = dataclasses.replace(signer.sign(b"x"), scheme="rot13")
    with pytest.raises(SignatureError, match="scheme"):
        verify_envelope(envelope, enrolled(signer))


def test_envelope_round_trips_through_json_dict() -> None:
    envelope = SoftwareSigner.generate().sign(STATEMENT)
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


def test_a_stored_key_has_to_be_the_key_it_says_it_is() -> None:
    good = payer_key_from_jwk(SoftwareSigner.generate().public_jwk(), label="x", enrolled_at="t").to_dict()
    other = payer_key_from_jwk(SoftwareSigner.generate().public_jwk(), label="x", enrolled_at="t").to_dict()
    with pytest.raises(SignatureError, match="does not match"):
        PayerKey.from_dict({**good, "key_id": other["key_id"]})
    with pytest.raises(SignatureError, match="not a point"):
        PayerKey.from_dict({**good, "y": other["y"]})
    with pytest.raises(SignatureError, match="must be an object"):
        PayerKey.from_dict([good])
    for name in ("x", "y"):
        with pytest.raises(SignatureError, match="string coordinates"):
            PayerKey.from_dict({**good, name: 7})
    with pytest.raises(SignatureError, match="32 bytes"):
        PayerKey.from_dict({**good, "x": "AAAA"})
    for wrong in ({"kty": "OKP"}, {"crv": "secp256k1"}):
        with pytest.raises(SignatureError, match="EC P-256"):
            PayerKey.from_dict({**good, **wrong})


def test_a_signature_has_one_size_and_comes_as_an_object() -> None:
    signer = SoftwareSigner.generate()
    key = payer_key_from_jwk(signer.public_jwk(), label="x", enrolled_at="t")
    signed = signer.sign(b"statement")
    for cut in (signed.signature[:-1], signed.signature + b"\x00", b""):
        with pytest.raises(SignatureError, match="64 bytes"):
            verify_envelope(dataclasses.replace(signed, signature=cut), key)
    with pytest.raises(SignatureError, match="must be an object"):
        Envelope.from_dict([signed.to_dict()])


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
    assert store.keys("dock-street-14") == ()
    store.enroll("dock-street-14", key_a)
    store.enroll("ferry-lane-3", key_b)
    assert store.keys("dock-street-14") == (key_a,)
    assert store.find("dock-street-14", key_a.key_id) == key_a
    assert store.find("dock-street-14", key_b.key_id) is None
    with pytest.raises(StorageError, match="already enrolled"):
        store.enroll("dock-street-14", key_a)


def test_signature_store_round_trip(tmp_path: Path) -> None:
    store = SignatureStore(tmp_path / "signatures")
    envelope = SoftwareSigner.generate().sign(STATEMENT)
    assert store.get(PAYMENT_ID) is None
    store.put(PAYMENT_ID, envelope)
    assert store.get(PAYMENT_ID) == envelope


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
    (directory / f"{PAYMENT_ID}.json").write_text("{not json")
    with pytest.raises(StorageError):
        SignatureStore(directory).get(PAYMENT_ID)
