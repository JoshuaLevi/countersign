"""Passkey (WebAuthn) signatures.

A passkey lives in the secure hardware of the customer's own phone or laptop
and only signs after that device checked a fingerprint, a face or a PIN. It
never signs our statement bytes directly. It signs

    authenticator_data || SHA-256(client_data)

where the browser writes into ``client_data`` the site the page was opened on
and a challenge chosen by the page. Here the challenge is the SHA-256 of the
statement, so one assertion commits to exactly one statement, and the site and
the "a person was checked" flag are covered by the same signature.

Not checked: the attestation of the device at set-up (so this side cannot
prove the key sits in secure hardware) and the signature counter (platform
passkeys report zero). Replays are stopped by the statement itself.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from countersign.signing_base import SignatureError, b64url_decode, b64url_encode

SCHEME_PASSKEY = "webauthn-es256"
CEREMONY_SIGN = "webauthn.get"
FLAG_USER_PRESENT = 0x01
FLAG_USER_VERIFIED = 0x04
FLAGS_MORE_DATA = 0x40 | 0x80  # attested credential data or extensions follow the counter
RP_HASH_BYTES = 32
MIN_AUTHENTICATOR_DATA = RP_HASH_BYTES + 1 + 4  # site hash, flags, counter
MAX_CREDENTIAL_ID_CHARS = 1400  # WebAuthn allows credential ids up to 1023 bytes
LOCAL_HOST = "localhost"
DEFAULT_PORTS = {"https": 443, "http": 80}  # browsers leave these out of an origin
COORDINATE_BYTES = 32


@dataclass(frozen=True)
class PasskeyBinding:
    """Where a passkey lives: it only ever signs for this site."""

    rp_id: str
    origin: str
    credential_id: str

    def to_dict(self) -> dict[str, str]:
        return {"rp_id": self.rp_id, "origin": self.origin, "credential_id": self.credential_id}

    @staticmethod
    def from_dict(doc: Any) -> PasskeyBinding:
        if not isinstance(doc, Mapping):
            raise SignatureError("passkey details must be an object")
        binding = binding_for_origin(doc.get("origin"), credential_id=doc.get("credential_id"))
        if doc.get("rp_id") != binding.rp_id:
            raise SignatureError("passkey site id does not match its origin")
        return binding


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def site_of(origin: Any) -> str:
    """The site id (WebAuthn "RP ID") of a page address that can hold passkeys."""
    if not isinstance(origin, str) or not origin:
        raise SignatureError("a passkey needs the address of the page it was created on")
    parts = urlsplit(origin)
    host = parts.hostname or ""
    try:
        rebuilt = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    except ValueError as exc:
        raise SignatureError("that page address has an invalid port") from exc
    if rebuilt != origin or parts.port == DEFAULT_PORTS.get(parts.scheme):
        raise SignatureError("a passkey origin is scheme://host[:port], as the browser writes it")
    if not host or _is_address(host):
        raise SignatureError("passkeys need a site name, not a numeric address")
    if parts.scheme != "https" and not (parts.scheme == "http" and host == LOCAL_HOST):
        raise SignatureError("passkeys need https (plain http only on localhost)")
    return host


def binding_for_origin(origin: Any, *, credential_id: Any) -> PasskeyBinding:
    """Validate the site a passkey was created on and the id the device gave it."""
    host = site_of(origin)
    if not isinstance(credential_id, str) or not 0 < len(credential_id) <= MAX_CREDENTIAL_ID_CHARS:
        raise SignatureError("a passkey needs the credential id its device gave it")
    b64url_decode(credential_id)
    return PasskeyBinding(host, origin, credential_id)


@dataclass(frozen=True)
class Assertion:
    """What a device returns when it signs: two documents and a signature over both."""

    authenticator_data: bytes
    client_data: bytes
    signature: bytes  # ASN.1 DER, as WebAuthn emits it


def _said_once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # The evidence log invites others to re-check; their parser may pick another duplicate.
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise SignatureError("the passkey client data says something twice")
    return dict(pairs)


def _client_document(client_data: bytes) -> Mapping[str, Any]:
    try:
        doc = json.loads(client_data.decode("utf-8"), object_pairs_hook=_said_once)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SignatureError("the passkey client data is not readable") from exc
    if not isinstance(doc, dict):
        raise SignatureError("the passkey client data is not an object")
    return doc


def _check_client(doc: Mapping[str, Any], binding: PasskeyBinding, statement: bytes) -> None:
    if doc.get("type") != CEREMONY_SIGN:
        raise SignatureError("this is not a signature (wrong passkey ceremony)")
    try:
        challenge = b64url_decode(doc.get("challenge"))
    except SignatureError as exc:
        raise SignatureError("the passkey client data has no readable challenge") from exc
    if challenge != hashlib.sha256(statement).digest():
        raise SignatureError("the device signed a different statement")
    if doc.get("origin") != binding.origin:
        raise SignatureError("this was signed on another site")
    cross_origin = doc.get("crossOrigin")
    if cross_origin is not None and cross_origin is not False:  # absent or a plain false, nothing else
        raise SignatureError("this was signed on a page embedded in another site")


def _check_device(authenticator_data: bytes, binding: PasskeyBinding) -> None:
    if len(authenticator_data) < MIN_AUTHENTICATOR_DATA:
        raise SignatureError("the passkey authenticator data is too short")
    if authenticator_data[:RP_HASH_BYTES] != hashlib.sha256(binding.rp_id.encode()).digest():
        raise SignatureError("this passkey assertion is for another site")
    flags = authenticator_data[RP_HASH_BYTES]
    if len(authenticator_data) > MIN_AUTHENTICATOR_DATA and not flags & FLAGS_MORE_DATA:
        raise SignatureError("the passkey authenticator data holds more than it announces")
    if not flags & FLAG_USER_PRESENT:
        raise SignatureError("nobody was present at the device")
    if not flags & FLAG_USER_VERIFIED:
        raise SignatureError("the device did not check a fingerprint, face or PIN")


def verify_assertion(
    *,
    binding: PasskeyBinding,
    public_key: ec.EllipticCurvePublicKey,
    statement: bytes,
    assertion: Assertion,
) -> None:
    """Raise ``SignatureError`` unless this passkey signed exactly this statement."""
    _check_client(_client_document(assertion.client_data), binding, statement)
    _check_device(assertion.authenticator_data, binding)
    signed = assertion.authenticator_data + hashlib.sha256(assertion.client_data).digest()
    try:
        public_key.verify(assertion.signature, signed, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError) as exc:
        raise SignatureError("signature does not verify") from exc


class SoftwarePasskey:
    """A software authenticator standing in for a device's secure chip in tests."""

    def __init__(self, private_key: ec.EllipticCurvePrivateKey, binding: PasskeyBinding) -> None:
        self._private_key = private_key
        self.binding = binding

    @staticmethod
    def generate(binding: PasskeyBinding) -> SoftwarePasskey:
        return SoftwarePasskey(ec.generate_private_key(ec.SECP256R1()), binding)

    def public_jwk(self) -> dict[str, str]:
        numbers = self._private_key.public_key().public_numbers()
        return {
            "kty": "EC",
            "crv": "P-256",
            "x": b64url_encode(numbers.x.to_bytes(COORDINATE_BYTES, "big")),
            "y": b64url_encode(numbers.y.to_bytes(COORDINATE_BYTES, "big")),
        }

    def assert_statement(
        self,
        statement: bytes,
        *,
        origin: str | None = None,
        rp_id: str | None = None,
        flags: int = FLAG_USER_PRESENT | FLAG_USER_VERIFIED,
        ceremony: str = CEREMONY_SIGN,
        cross_origin: bool = False,
        challenge: bytes | None = None,
    ) -> Assertion:
        """Sign like a browser and device would; the keywords let tests misbehave."""
        client = {
            "type": ceremony,
            "challenge": b64url_encode(challenge or hashlib.sha256(statement).digest()),
            "origin": origin or self.binding.origin,
            "crossOrigin": cross_origin,
        }
        client_data = json.dumps(client, separators=(",", ":")).encode("utf-8")
        site = hashlib.sha256((rp_id or self.binding.rp_id).encode()).digest()
        authenticator_data = site + bytes([flags]) + (1).to_bytes(4, "big")
        signed = authenticator_data + hashlib.sha256(client_data).digest()
        signature = self._private_key.sign(signed, ec.ECDSA(hashes.SHA256()))
        return Assertion(authenticator_data, client_data, signature)
