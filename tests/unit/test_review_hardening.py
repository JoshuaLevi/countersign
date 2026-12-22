"""Regressions for what a security review of the signing path found."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from countersign import links as links_module
from countersign import storage as storage_module
from countersign.charges import Charge, ChargeError
from countersign.links import InviteRefused, LinkStore
from countersign.passkeys import (
    FLAG_USER_PRESENT,
    FLAG_USER_VERIFIED,
    Assertion,
    SoftwarePasskey,
    binding_for_origin,
)
from countersign.signing import (
    Envelope,
    SignatureError,
    SoftwareSigner,
    payer_key_from_jwk,
    verify_envelope,
)
from countersign.signing_base import b64url_decode, b64url_encode
from countersign.storage import PayerKeyStore
from countersign.stripe.payments import charge_of

from .factories import CARD_A, make_charge, make_payment

pytestmark = pytest.mark.unit

ORIGIN = "https://pay.blue-heron.example"
STATEMENT = b'{"type":"countersign.charge-authorization"}'
P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
RIGHT_TO_LEFT_OVERRIDE, POP_DIRECTION, ZERO_WIDTH_SPACE = "\u202e", "\u202c", "\u200b"


# --- what the customer reads is what the customer signs ---------------------


@pytest.mark.parametrize(
    "description",
    [
        f"Filter for USD {RIGHT_TO_LEFT_OVERRIDE}46{POP_DIRECTION}",  # is drawn as "USD 64"
        f"New{ZERO_WIDTH_SPACE} filter",
        "New filter\nApproved by the owner",
        "New filter\x00",
    ],
)
def test_a_charge_with_characters_the_screen_would_not_show_as_written_is_refused(description: str) -> None:
    doc, line = make_charge().to_dict(), {"text": description, "amount_minor": 38500}
    for hidden in ({**doc, "description": description}, {**doc, "items": [line]}):
        with pytest.raises(ChargeError, match="hidden or control characters"):
            Charge.from_dict(hidden)
    # The same when it comes from Stripe, where the agent wrote it.
    with pytest.raises(ChargeError, match="hidden or control characters"):
        charge_of(make_payment(make_charge(), description=description), CARD_A)


def test_ordinary_text_in_other_alphabets_is_still_a_charge() -> None:
    charge = make_charge(description="Zünder für den Heizkessel, 30 °C")
    assert charge_of(make_payment(charge), CARD_A) == charge == Charge.from_dict(charge.to_dict())


# --- one key, one id ----------------------------------------------------------


def test_a_key_spelled_in_a_second_way_is_refused() -> None:
    jwk = SoftwareSigner.generate().public_jwk()
    padded = {**jwk, "x": jwk["x"] + "="}
    with pytest.raises(SignatureError, match="canonical"):
        payer_key_from_jwk(padded, label="phone", enrolled_at="")
    other_alphabet = {**jwk, "x": "+" + "A" * 42, "y": jwk["y"]}
    with pytest.raises(SignatureError):
        payer_key_from_jwk(other_alphabet, label="phone", enrolled_at="")


def small_point() -> tuple[int, int]:
    """A point on P-256 with a small x, so that x + p still fits in 32 bytes."""
    for x in range(1, 200):
        rhs = (pow(x, 3, P256_P) - 3 * x + P256_B) % P256_P
        y = pow(rhs, (P256_P + 1) // 4, P256_P)
        if y * y % P256_P == rhs:
            return x, y
    raise AssertionError("no small point found")


def coordinate(value: int) -> str:
    return b64url_encode(value.to_bytes(32, "big"))


def test_a_coordinate_beyond_the_field_does_not_give_the_same_key_a_second_id() -> None:
    x, y = small_point()
    honest = payer_key_from_jwk({"kty": "EC", "crv": "P-256", "x": coordinate(x), "y": coordinate(y)},
                                label="phone", enrolled_at="")  # fmt: skip
    assert honest.public_key().public_numbers().x == x
    with pytest.raises(SignatureError):
        payer_key_from_jwk({"kty": "EC", "crv": "P-256", "x": coordinate(x + P256_P), "y": coordinate(y)},
                           label="phone", enrolled_at="")  # fmt: skip


# --- two processes changing the same file -----------------------------------------


def key(label: str) -> Any:
    return payer_key_from_jwk(SoftwareSigner.generate().public_jwk(), label=label, enrolled_at="")


def test_removing_a_device_while_another_is_set_up_loses_neither_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The office removes a lost phone in one process while the page enrols a new one in another."""
    lost, new = key("lost iPhone"), key("new phone")
    office, page = PayerKeyStore(tmp_path / "payers"), PayerKeyStore(tmp_path / "payers")
    office.enroll("dock-street-14", lost)
    real_write = storage_module.write_json
    other: list[threading.Thread] = []

    def write_while_the_page_enrols(path: Path, doc: Any) -> None:
        if not other:  # the office has read the file and is about to write it back
            other.append(threading.Thread(target=page.enroll, args=("dock-street-14", new)))
            other[0].start()
            other[0].join(timeout=0.3)  # unlocked, the page finishes here and is then overwritten
        real_write(path, doc)

    monkeypatch.setattr(storage_module, "write_json", write_while_the_page_enrols)
    office.remove("dock-street-14", lost.key_id)
    other[0].join(timeout=5)
    assert not other[0].is_alive()
    assert [item.label for item in office.keys("dock-street-14")] == ["new phone"]


def test_an_invite_used_while_the_office_makes_another_stays_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    office, page = LinkStore(tmp_path / "links.json"), LinkStore(tmp_path / "links.json")
    first = office.new_invite("dock-street-14")
    real_write = links_module.LinkStore._write
    other: list[threading.Thread] = []
    used: list[str] = []

    def use_the_first() -> None:
        page.consume_invite("dock-street-14", first.code, first.digits)
        used.append(first.code)

    def write_while_the_page_uses_the_first(self: LinkStore, doc: dict[str, Any]) -> None:
        if self is office and not other:  # the office has read the file and is about to add an invite
            other.append(threading.Thread(target=use_the_first))
            other[0].start()
            other[0].join(timeout=0.3)
        real_write(self, doc)

    monkeypatch.setattr(links_module.LinkStore, "_write", write_while_the_page_uses_the_first)
    second = office.new_invite("dock-street-14")
    other[0].join(timeout=5)
    assert used == [first.code]
    with pytest.raises(InviteRefused):  # it does not come back
        page.consume_invite("dock-street-14", first.code, first.digits)
    page.consume_invite("dock-street-14", second.code, second.digits)


# --- a passkey's two documents are read strictly ------------------------------


def passkey() -> tuple[SoftwarePasskey, Any]:
    device = SoftwarePasskey.generate(binding_for_origin(ORIGIN, credential_id="Y3JlZA"))
    enrolled = payer_key_from_jwk(device.public_jwk(), label="iPhone", enrolled_at="", passkey=device.binding)
    return device, enrolled


def resigned(device: SoftwarePasskey, client_data: bytes, authenticator_data: bytes) -> Assertion:
    """An assertion over documents the test wrote itself, signed by the real key."""
    signed = authenticator_data + hashlib.sha256(client_data).digest()
    signature = device._private_key.sign(signed, ec.ECDSA(hashes.SHA256()))
    return Assertion(authenticator_data, client_data, signature)


def test_client_data_that_says_something_twice_is_refused() -> None:
    device, enrolled = passkey()
    good = device.assert_statement(STATEMENT)
    doubled = good.client_data[:-1] + b',"origin":"https://pay.evil.example","origin":"' + ORIGIN.encode() + b'"}'
    assert json.loads(doubled)["origin"] == ORIGIN  # a lenient reader takes the last one
    forged = resigned(device, doubled, good.authenticator_data)
    with pytest.raises(SignatureError, match="says something twice"):
        verify_envelope(Envelope.from_assertion(enrolled.key_id, STATEMENT, forged), enrolled)


@pytest.mark.parametrize("claim", ["true", 1, "false"])
def test_cross_origin_must_be_a_plain_no(claim: Any) -> None:
    device, enrolled = passkey()
    good = device.assert_statement(STATEMENT)
    doc = {**json.loads(good.client_data), "crossOrigin": claim}
    forged = resigned(device, json.dumps(doc, separators=(",", ":")).encode(), good.authenticator_data)
    with pytest.raises(SignatureError, match="embedded in another site"):
        verify_envelope(Envelope.from_assertion(enrolled.key_id, STATEMENT, forged), enrolled)


def test_a_browser_that_does_not_mention_embedding_is_fine() -> None:
    device, enrolled = passkey()
    good = device.assert_statement(STATEMENT)
    doc = {key: value for key, value in json.loads(good.client_data).items() if key != "crossOrigin"}
    silent = resigned(device, json.dumps(doc, separators=(",", ":")).encode(), good.authenticator_data)
    verify_envelope(Envelope.from_assertion(enrolled.key_id, STATEMENT, silent), enrolled)


def test_bytes_after_the_device_statement_are_refused_unless_it_announces_them() -> None:
    device, enrolled = passkey()
    good = device.assert_statement(STATEMENT)
    padded = resigned(device, good.client_data, good.authenticator_data + b"\x00\x01")
    with pytest.raises(SignatureError, match="more than it announces"):
        verify_envelope(Envelope.from_assertion(enrolled.key_id, STATEMENT, padded), enrolled)
    extension_flag = 0x80
    flags = FLAG_USER_PRESENT | FLAG_USER_VERIFIED | extension_flag
    announced = good.authenticator_data[:32] + bytes([flags]) + good.authenticator_data[33:] + b"\xa0"
    verify_envelope(Envelope.from_assertion(enrolled.key_id, STATEMENT, resigned(device, good.client_data, announced)), enrolled)


def test_the_software_passkey_still_signs_what_a_browser_would() -> None:
    device, enrolled = passkey()
    envelope = Envelope.from_assertion(enrolled.key_id, STATEMENT, device.assert_statement(STATEMENT))
    verify_envelope(envelope, enrolled)
    assert len(envelope.authenticator_data) == 37
    assert dataclasses.replace(envelope, statement=b"other") != envelope
    assert b64url_decode(json.loads(envelope.client_data)["challenge"]) == hashlib.sha256(STATEMENT).digest()
