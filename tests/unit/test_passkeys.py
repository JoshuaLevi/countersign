"""Passkeys: what a fingerprint, face or PIN check on the customer's own device proves."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from countersign.passkeys import (
    FLAG_USER_PRESENT,
    FLAG_USER_VERIFIED,
    SCHEME_PASSKEY,
    PasskeyBinding,
    SoftwarePasskey,
    binding_for_origin,
)
from countersign.signing import (
    SCHEME_P256,
    Envelope,
    PayerKey,
    SignatureError,
    SoftwareSigner,
    b64url_encode,
    payer_key_from_jwk,
    verify_envelope,
)
from countersign.storage import PayerKeyStore, SignatureStore

pytestmark = pytest.mark.unit

ORIGIN = "https://pay.harbor-it.example"
STATEMENT = b'{"order":"2 x laptop SSDs","total_minor":14240}'
OTHER_STATEMENT = b'{"order":"40 x laptop SSDs","total_minor":284800}'
ENROLLED_AT = "2026-12-21T09:00:00Z"


def make_passkey(origin: str = ORIGIN) -> SoftwarePasskey:
    return SoftwarePasskey.generate(binding_for_origin(origin, credential_id="Y3JlZGVudGlhbC0x"))


def enrolled(passkey: SoftwarePasskey, label: str = "customer's phone") -> PayerKey:
    return payer_key_from_jwk(
        passkey.public_jwk(), label=label, enrolled_at=ENROLLED_AT, passkey=passkey.binding
    )


def signed(passkey: SoftwarePasskey, statement: bytes = STATEMENT, **overrides: object) -> Envelope:
    key = enrolled(passkey)
    return Envelope.from_assertion(
        key.key_id, statement, passkey.assert_statement(statement, **overrides)  # type: ignore[arg-type]
    )


def refused(envelope: Envelope, key: PayerKey, words: str) -> None:
    with pytest.raises(SignatureError, match=words):
        verify_envelope(envelope, key)


# --- the happy path -----------------------------------------------------------


def test_a_passkey_signature_over_the_shown_statement_is_accepted() -> None:
    passkey = make_passkey()
    envelope = signed(passkey)
    assert envelope.scheme == SCHEME_PASSKEY
    verify_envelope(envelope, enrolled(passkey))


def test_the_challenge_is_the_hash_of_the_statement() -> None:
    passkey = make_passkey()
    client = json.loads(signed(passkey).client_data)
    assert client["type"] == "webauthn.get"
    assert client["origin"] == ORIGIN
    assert client["challenge"] == b64url_encode(hashlib.sha256(STATEMENT).digest())


def test_a_passkey_on_localhost_works_for_a_local_demo() -> None:
    passkey = make_passkey("http://localhost:18991")
    assert passkey.binding.rp_id == "localhost"
    verify_envelope(signed(passkey), enrolled(passkey))


# --- one assertion, one statement ----------------------------------------------


def test_an_assertion_cannot_be_moved_to_another_statement() -> None:
    passkey = make_passkey()
    envelope = dataclasses.replace(signed(passkey), statement=OTHER_STATEMENT)
    refused(envelope, enrolled(passkey), "different statement")


def test_a_challenge_that_is_not_this_statement_is_refused() -> None:
    passkey = make_passkey()
    envelope = signed(passkey, challenge=hashlib.sha256(OTHER_STATEMENT).digest())
    refused(envelope, enrolled(passkey), "different statement")


# --- where and how it was signed ------------------------------------------------


def test_signed_on_another_site_is_refused() -> None:
    passkey = make_passkey()
    envelope = signed(passkey, origin="https://pay.harbor-it.example.evil.test")
    refused(envelope, enrolled(passkey), "another site")


def test_an_assertion_for_another_site_id_is_refused() -> None:
    passkey = make_passkey()
    envelope = signed(passkey, rp_id="evil.test")
    refused(envelope, enrolled(passkey), "another site")


def test_a_page_embedded_in_another_site_is_refused() -> None:
    passkey = make_passkey()
    refused(signed(passkey, cross_origin=True), enrolled(passkey), "embedded")


def test_without_a_fingerprint_face_or_pin_check_it_is_refused() -> None:
    passkey = make_passkey()
    envelope = signed(passkey, flags=FLAG_USER_PRESENT)
    refused(envelope, enrolled(passkey), "fingerprint, face or PIN")


def test_without_anyone_present_it_is_refused() -> None:
    passkey = make_passkey()
    envelope = signed(passkey, flags=FLAG_USER_VERIFIED)
    refused(envelope, enrolled(passkey), "nobody was present")


def test_setting_up_a_passkey_is_not_a_signature() -> None:
    passkey = make_passkey()
    refused(signed(passkey, ceremony="webauthn.create"), enrolled(passkey), "not a signature")


# --- tampering --------------------------------------------------------------------


def test_changed_authenticator_data_does_not_verify() -> None:
    passkey = make_passkey()
    envelope = signed(passkey)
    counter_bumped = envelope.authenticator_data[:-1] + b"\x09"
    refused(
        dataclasses.replace(envelope, authenticator_data=counter_bumped),
        enrolled(passkey),
        "does not verify",
    )


def test_changed_client_data_does_not_verify() -> None:
    passkey = make_passkey()
    envelope = signed(passkey)
    padded = envelope.client_data.replace(b"{", b'{"extra":1,', 1)
    refused(dataclasses.replace(envelope, client_data=padded), enrolled(passkey), "does not verify")


def test_another_devices_passkey_does_not_verify() -> None:
    passkey, other = make_passkey(), make_passkey()
    key = enrolled(passkey)
    forged = Envelope.from_assertion(key.key_id, STATEMENT, other.assert_statement(STATEMENT))
    refused(forged, key, "does not verify")


@pytest.mark.parametrize(
    ("field", "value", "words"),
    [
        ("client_data", b"not json", "client data"),
        ("client_data", b"[1, 2]", "client data"),
        ("client_data", b"\xff\xfe", "client data"),
        ("authenticator_data", b"\x00" * 36, "authenticator data"),
        ("signature", b"", "does not verify"),
        ("signature", b"\x00" * 64, "does not verify"),
    ],
)
def test_malformed_parts_are_refused(field: str, value: bytes, words: str) -> None:
    passkey = make_passkey()
    envelope = dataclasses.replace(signed(passkey), **{field: value})
    refused(envelope, enrolled(passkey), words)


# --- a key signs in one way only ----------------------------------------------------


def test_a_passkey_does_not_accept_a_plain_signature() -> None:
    # Even the right private key is refused when the device prompt was skipped.
    signer = SoftwareSigner.generate()
    binding = binding_for_origin(ORIGIN, credential_id="Y3JlZGVudGlhbC0x")
    key = payer_key_from_jwk(
        signer.public_jwk(), label="phone", enrolled_at=ENROLLED_AT, passkey=binding
    )
    plain = signer.sign(STATEMENT)
    assert plain.scheme == SCHEME_P256
    refused(plain, key, "passkey")


def test_a_browser_key_does_not_accept_a_passkey_envelope() -> None:
    passkey = make_passkey()
    plain_key = payer_key_from_jwk(passkey.public_jwk(), label="browser", enrolled_at=ENROLLED_AT)
    assert plain_key.passkey is None
    refused(signed(passkey), plain_key, "unsupported signature scheme")


def test_a_signature_names_the_key_it_was_made_with() -> None:
    passkey = make_passkey()
    envelope = dataclasses.replace(signed(passkey), key_id="someone-else")
    refused(envelope, enrolled(passkey), "different key")


# --- where a passkey may live ---------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "rp_id"),
    [
        ("https://pay.harbor-it.example", "pay.harbor-it.example"),
        ("https://quiet-river-1234.trycloudflare.com", "quiet-river-1234.trycloudflare.com"),
        ("http://localhost:18991", "localhost"),
        ("https://localhost", "localhost"),
    ],
)
def test_a_binding_takes_its_site_id_from_the_origin(origin: str, rp_id: str) -> None:
    binding = binding_for_origin(origin, credential_id="abc")
    assert (binding.origin, binding.rp_id, binding.credential_id) == (origin, rp_id, "abc")


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:18991",  # passkeys need a name, not an address
        "https://192.168.1.20",
        "https://[::1]:8443",
        "http://pay.harbor-it.example",  # plain http is only allowed on localhost
        "https://pay.harbor-it.example/",  # an origin has no path
        "https://pay.harbor-it.example/c/token",
        "https://user@pay.harbor-it.example",
        "ftp://pay.harbor-it.example",
        "ftp://localhost:18991",
        "https://pay.harbor-it.example:443",  # a browser leaves the usual port out
        "http://localhost:80",
        "https://pay.harbor-it.example:port",
        "pay.harbor-it.example",
        "",
    ],
)
def test_addresses_that_cannot_hold_a_passkey_are_refused(origin: str) -> None:
    with pytest.raises(SignatureError):
        binding_for_origin(origin, credential_id="abc")


@pytest.mark.parametrize("credential_id", ["", "not base64url!", "a" * 2000, 7])
def test_a_binding_needs_a_credential_id(credential_id: object) -> None:
    with pytest.raises(SignatureError):
        binding_for_origin(ORIGIN, credential_id=credential_id)  # type: ignore[arg-type]


# --- on disk --------------------------------------------------------------------------


def test_a_passkey_key_round_trips_through_the_key_file(tmp_path: Path) -> None:
    passkey = make_passkey()
    store = PayerKeyStore(tmp_path)
    store.enroll("customer-a", enrolled(passkey))
    stored = store.find("customer-a", enrolled(passkey).key_id)
    assert stored is not None
    assert stored.passkey == PasskeyBinding("pay.harbor-it.example", ORIGIN, "Y3JlZGVudGlhbC0x")
    verify_envelope(signed(passkey), stored)


def test_a_browser_key_file_has_no_passkey_part(tmp_path: Path) -> None:
    signer = SoftwareSigner.generate()
    key = payer_key_from_jwk(signer.public_jwk(), label="browser", enrolled_at=ENROLLED_AT)
    assert "passkey" not in key.to_dict()
    assert PayerKey.from_dict(key.to_dict()).passkey is None


def test_a_passkey_on_file_belongs_to_the_site_it_names() -> None:
    doc = enrolled(make_passkey()).to_dict()
    with pytest.raises(SignatureError, match="site id does not match"):
        PayerKey.from_dict({**doc, "passkey": {**doc["passkey"], "rp_id": "elsewhere.example"}})
    with pytest.raises(SignatureError, match="must be an object"):
        PayerKey.from_dict({**doc, "passkey": "yes"})


def test_a_broken_passkey_part_makes_the_key_unreadable() -> None:
    doc = {**enrolled(make_passkey()).to_dict(), "passkey": {"origin": "http://127.0.0.1"}}
    with pytest.raises(SignatureError):
        PayerKey.from_dict(doc)


def test_a_passkey_envelope_round_trips_through_the_signature_file(tmp_path: Path) -> None:
    passkey = make_passkey()
    envelope = signed(passkey)
    store = SignatureStore(tmp_path)
    store.put("chunk-1", envelope)
    assert store.get("chunk-1") == envelope
    verify_envelope(store.get("chunk-1"), enrolled(passkey))  # type: ignore[arg-type]


def test_a_plain_envelope_keeps_its_four_fields() -> None:
    plain = SoftwareSigner.generate().sign(STATEMENT)
    assert sorted(plain.to_dict()) == ["key_id", "scheme", "signature", "statement"]
    assert Envelope.from_dict(plain.to_dict()) == plain


def test_a_passkey_envelope_without_its_parts_is_not_an_envelope() -> None:
    doc = signed(make_passkey()).to_dict()
    del doc["client_data"]
    with pytest.raises(SignatureError):
        Envelope.from_dict(doc)
