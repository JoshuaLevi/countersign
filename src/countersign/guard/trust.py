"""Which gateway the guard answers to.

Every call from OpenShell carries a short-lived token signed by the gateway.
The gateway publishes its issuer name and public key; ``countersign
guard-setup`` reads them once, over TLS with the certificate authority the
``openshell`` command line already trusts, and keeps them on file.
"""

from __future__ import annotations

import json
import ssl
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from countersign.files import FileError, read_json, write_json
from countersign.gateway import GatewayAddress
from countersign.signing_base import SignatureError, b64url_decode

TRUST_FILE = Path("guard") / "trust.json"
ISSUER_PREFIX = "openshell-gateway:"
ED25519_KEY_BYTES = 32
TIMEOUT_SECONDS = 5.0
ABOUT_PATH = "/.well-known/openid-configuration"
KEYS_PATH = "/.well-known/jwks.json"


class TrustError(Exception):
    """The gateway's key is missing or not one the guard can use."""


@dataclass(frozen=True)
class GatewayTrust:
    issuer: str
    kid: str
    x: str  # the Ed25519 public key, base64url

    def public_key(self) -> bytes:
        return b64url_decode(self.x)


def _checked(issuer: Any, kid: Any, x: Any) -> GatewayTrust:
    if not all(isinstance(value, str) and value for value in (issuer, kid, x)):
        raise TrustError("the gateway published no usable issuer or key")
    if not issuer.startswith(ISSUER_PREFIX):
        raise TrustError(f"{issuer!r} is not an OpenShell gateway")
    trust = GatewayTrust(issuer, kid, x)
    try:
        raw = trust.public_key()
    except SignatureError as exc:
        raise TrustError(f"the gateway's key is unreadable: {exc}") from exc
    if len(raw) != ED25519_KEY_BYTES:
        raise TrustError("the gateway's key is not an Ed25519 key")
    return trust


def trust_from(about: Any, keys: Any) -> GatewayTrust:
    """From the gateway's two published documents. More than one key is refused, not guessed at."""
    listed = keys.get("keys") if isinstance(keys, Mapping) else None
    if not isinstance(about, Mapping) or not isinstance(listed, list) or len(listed) != 1:
        raise TrustError("expected exactly one published key")
    key = listed[0]
    if not isinstance(key, Mapping) or (key.get("kty"), key.get("crv")) != ("OKP", "Ed25519"):
        raise TrustError("the gateway's key is not an Ed25519 key")
    return _checked(about.get("issuer"), key.get("kid"), key.get("x"))


def fetch_trust(address: GatewayAddress) -> GatewayTrust:
    context = ssl.create_default_context(cafile=str(address.ca_cert))

    def read(path: str) -> Any:
        with urllib.request.urlopen(
            f"https://{address.target}{path}", timeout=TIMEOUT_SECONDS, context=context
        ) as answer:
            return json.loads(answer.read())

    try:
        return trust_from(read(ABOUT_PATH), read(KEYS_PATH))
    except (OSError, ValueError) as exc:
        raise TrustError(f"the gateway's key could not be read: {exc}") from exc


def save_trust(state_dir: Path, trust: GatewayTrust) -> None:
    try:
        write_json(state_dir / TRUST_FILE, asdict(trust))
    except FileError as exc:
        raise TrustError(str(exc)) from exc


def load_trust(state_dir: Path) -> GatewayTrust:
    try:
        doc = read_json(state_dir / TRUST_FILE)
    except FileError as exc:
        raise TrustError(str(exc)) from exc
    if not isinstance(doc, dict):
        raise TrustError("the guard does not know its gateway yet; run 'countersign guard-setup' first")
    return _checked(doc.get("issuer"), doc.get("kid"), doc.get("x"))
