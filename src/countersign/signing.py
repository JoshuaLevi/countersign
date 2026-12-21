"""Payer keys and signature envelopes.

A payer key is a P-256 public key. The private half never leaves the payer's
device; this side only ever verifies. A key is one of two kinds, fixed when it
is enrolled:

* a browser key (non-extractable WebCrypto key) signs the statement bytes;
* a passkey signs through the device's own fingerprint, face or PIN prompt
  (see ``passkeys``), and is tied to the site it was created on.

A key never accepts the other kind of signature. ``SoftwareSigner`` is a
stand-in device for tests and for the scripted demo.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)

from countersign.passkeys import SCHEME_PASSKEY, Assertion, PasskeyBinding, verify_assertion
from countersign.signing_base import SignatureError, b64url_decode, b64url_encode

__all__ = [
    "SCHEME_P256",
    "SCHEME_PASSKEY",
    "Envelope",
    "PayerKey",
    "SignatureError",
    "SoftwareSigner",
    "b64url_decode",
    "b64url_encode",
    "jwk_thumbprint",
    "payer_key_from_jwk",
    "verify_envelope",
]

SCHEME_P256 = "p256-sha256"
COORDINATE_BYTES = 32
# The prime of the P-256 field. A coordinate at or above it names the same point as a smaller one.
P256_FIELD_PRIME = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
RAW_SIGNATURE_BYTES = 2 * COORDINATE_BYTES
PRIVATE_KEY_MODE = 0o600
_ENVELOPE_FIELDS = ("scheme", "key_id", "statement", "signature")
_PASSKEY_FIELDS = ("authenticator_data", "client_data")


def jwk_thumbprint(x: str, y: str) -> str:
    """RFC 7638 thumbprint of a P-256 public JWK; used as the key id."""
    members = {"crv": "P-256", "kty": "EC", "x": x, "y": y}
    encoded = json.dumps(members, sort_keys=True, separators=(",", ":")).encode("ascii")
    return b64url_encode(hashlib.sha256(encoded).digest())


@dataclass(frozen=True)
class PayerKey:
    key_id: str
    x: str
    y: str
    label: str
    enrolled_at: str
    passkey: PasskeyBinding | None = None  # set when the key is a passkey

    def public_key(self) -> ec.EllipticCurvePublicKey:
        numbers = ec.EllipticCurvePublicNumbers(
            int.from_bytes(b64url_decode(self.x), "big"),
            int.from_bytes(b64url_decode(self.y), "big"),
            ec.SECP256R1(),
        )
        try:
            return numbers.public_key()
        except ValueError as exc:
            raise SignatureError("public key is not a point on P-256") from exc

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "key_id": self.key_id,
            "kty": "EC",
            "crv": "P-256",
            "x": self.x,
            "y": self.y,
            "label": self.label,
            "enrolled_at": self.enrolled_at,
        }
        return {**doc, "passkey": self.passkey.to_dict()} if self.passkey else doc

    @staticmethod
    def from_dict(doc: Any) -> PayerKey:
        if not isinstance(doc, Mapping):
            raise SignatureError("payer key must be an object")
        binding = PasskeyBinding.from_dict(doc["passkey"]) if "passkey" in doc else None
        key = payer_key_from_jwk(
            doc,
            label=str(doc.get("label", "")),
            enrolled_at=str(doc.get("enrolled_at", "")),
            passkey=binding,
        )
        if doc.get("key_id") != key.key_id:
            raise SignatureError("stored key id does not match the key")
        return key


def payer_key_from_jwk(
    jwk: Mapping[str, Any],
    *,
    label: str,
    enrolled_at: str,
    passkey: PasskeyBinding | None = None,
) -> PayerKey:
    """Validate a public JWK from a payer device and wrap it."""
    if not isinstance(jwk, Mapping) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise SignatureError("payer keys must be EC P-256 public keys")
    x, y = jwk.get("x"), jwk.get("y")
    if not isinstance(x, str) or not isinstance(y, str):
        raise SignatureError("payer key needs string coordinates x and y")
    for coordinate in (x, y):
        # One key must have one spelling, or it could be enrolled twice under two ids.
        raw = b64url_decode(coordinate)
        if len(raw) != COORDINATE_BYTES:
            raise SignatureError("P-256 coordinates must be 32 bytes")
        if b64url_encode(raw) != coordinate:
            raise SignatureError("payer key coordinates must be canonical base64url")
        if int.from_bytes(raw, "big") >= P256_FIELD_PRIME:
            raise SignatureError("payer key coordinate is outside the P-256 field")
    key = PayerKey(jwk_thumbprint(x, y), x, y, label, enrolled_at, passkey)
    key.public_key()  # raises if the point is not on the curve
    return key


@dataclass(frozen=True)
class Envelope:
    """A statement plus the signature a payer device produced over its bytes."""

    scheme: str
    key_id: str
    statement: bytes
    signature: bytes
    # Only a passkey signature carries these two (see ``passkeys``).
    authenticator_data: bytes = b""
    client_data: bytes = b""

    def to_dict(self) -> dict[str, str]:
        doc = {
            "scheme": self.scheme,
            "key_id": self.key_id,
            "statement": b64url_encode(self.statement),
            "signature": b64url_encode(self.signature),
        }
        if self.scheme != SCHEME_PASSKEY:
            return doc
        return {
            **doc,
            "authenticator_data": b64url_encode(self.authenticator_data),
            "client_data": b64url_encode(self.client_data),
        }

    @staticmethod
    def from_dict(doc: Any) -> Envelope:
        if not isinstance(doc, Mapping):
            raise SignatureError("envelope must be an object")
        fields = _ENVELOPE_FIELDS
        if doc.get("scheme") == SCHEME_PASSKEY:
            fields = _ENVELOPE_FIELDS + _PASSKEY_FIELDS
        if not all(isinstance(doc.get(f), str) for f in fields):
            raise SignatureError(f"envelope needs string fields {fields}")
        return Envelope(
            scheme=doc["scheme"],
            key_id=doc["key_id"],
            statement=b64url_decode(doc["statement"]),
            signature=b64url_decode(doc["signature"]),
            **{f: b64url_decode(doc[f]) for f in fields[len(_ENVELOPE_FIELDS) :]},
        )

    @staticmethod
    def from_assertion(key_id: str, statement: bytes, assertion: Assertion) -> Envelope:
        return Envelope(
            SCHEME_PASSKEY,
            key_id,
            statement,
            assertion.signature,
            assertion.authenticator_data,
            assertion.client_data,
        )


def _verify_passkey(envelope: Envelope, key: PayerKey, binding: PasskeyBinding) -> None:
    if envelope.scheme != SCHEME_PASSKEY:
        raise SignatureError("this key is a passkey; it only signs through the device's prompt")
    assertion = Assertion(envelope.authenticator_data, envelope.client_data, envelope.signature)
    verify_assertion(
        binding=binding,
        public_key=key.public_key(),
        statement=envelope.statement,
        assertion=assertion,
    )


def verify_envelope(envelope: Envelope, key: PayerKey) -> None:
    """Raise ``SignatureError`` unless ``key`` signed exactly these statement bytes."""
    if envelope.key_id != key.key_id:
        raise SignatureError("signature was made with a different key")
    if key.passkey is not None:
        _verify_passkey(envelope, key, key.passkey)
        return
    if envelope.scheme != SCHEME_P256:
        raise SignatureError(f"unsupported signature scheme {envelope.scheme!r}")
    if len(envelope.signature) != RAW_SIGNATURE_BYTES:
        raise SignatureError("signature must be 64 bytes (r || s)")
    # WebCrypto emits r || s; the verifier wants DER.
    r = int.from_bytes(envelope.signature[:COORDINATE_BYTES], "big")
    s = int.from_bytes(envelope.signature[COORDINATE_BYTES:], "big")
    try:
        key.public_key().verify(
            encode_dss_signature(r, s), envelope.statement, ec.ECDSA(hashes.SHA256())
        )
    except (InvalidSignature, ValueError) as exc:
        raise SignatureError("signature does not verify") from exc


class SoftwareSigner:
    """A P-256 private key held in software, standing in for a payer device."""

    def __init__(self, private_key: ec.EllipticCurvePrivateKey) -> None:
        self._private_key = private_key

    @staticmethod
    def generate() -> SoftwareSigner:
        return SoftwareSigner(ec.generate_private_key(ec.SECP256R1()))

    def public_jwk(self) -> dict[str, str]:
        numbers = self._private_key.public_key().public_numbers()
        return {
            "kty": "EC",
            "crv": "P-256",
            "x": b64url_encode(numbers.x.to_bytes(COORDINATE_BYTES, "big")),
            "y": b64url_encode(numbers.y.to_bytes(COORDINATE_BYTES, "big")),
        }

    def key_id(self) -> str:
        jwk = self.public_jwk()
        return jwk_thumbprint(jwk["x"], jwk["y"])

    def sign(self, statement: bytes) -> Envelope:
        der = self._private_key.sign(statement, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        raw = r.to_bytes(COORDINATE_BYTES, "big") + s.to_bytes(COORDINATE_BYTES, "big")
        return Envelope(SCHEME_P256, self.key_id(), statement, raw)

    def save(self, path: Path) -> None:
        pem = self._private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_KEY_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(pem)
        os.chmod(path, PRIVATE_KEY_MODE)

    @staticmethod
    def load(path: Path) -> SoftwareSigner:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise SignatureError("not an EC private key")
        return SoftwareSigner(key)
