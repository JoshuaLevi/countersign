"""Who is calling the guard: checked on every call, from the gateway's signed token."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from countersign.guard.trust import GatewayTrust

AUDIENCE_PREFIX = "urn:openshell:extension:middleware:"
TOKEN_TYPE = "openshell-ext+jwt"
ALGORITHM = "EdDSA"
GATEWAY, SUPERVISOR = "gateway", "supervisor"
REQUIRED = ["iss", "aud", "iat", "exp", "jti", "caller_kind"]
CLOCK_DRIFT_SECONDS = 5
BEARER = "Bearer "


class NotTrusted(Exception):
    """The call does not come from this gateway or one of its sandboxes."""


@dataclass(frozen=True)
class Caller:
    kind: str
    sandbox_id: str = ""


def _bearer(metadata: Sequence[tuple[str, Any]]) -> str:
    values = [value for name, value in metadata if name == "authorization"]
    if len(values) != 1 or not isinstance(values[0], str) or not values[0].startswith(BEARER):
        raise NotTrusted("expected exactly one bearer token")
    return values[0].removeprefix(BEARER)


class TokenCheck:
    def __init__(self, trust: GatewayTrust, guard_name: str) -> None:
        self._trust = trust
        self._key = Ed25519PublicKey.from_public_bytes(trust.public_key())
        self.audience = f"{AUDIENCE_PREFIX}{guard_name}"

    def caller(self, metadata: Sequence[tuple[str, Any]]) -> Caller:
        token = _bearer(metadata)
        try:
            head = jwt.get_unverified_header(token)
            # The algorithm is fixed here; what the token says about it does not count.
            claims = jwt.decode(
                token, self._key, algorithms=[ALGORITHM], audience=self.audience,
                issuer=self._trust.issuer, leeway=CLOCK_DRIFT_SECONDS, options={"require": REQUIRED},
            )  # fmt: skip
        except jwt.InvalidTokenError as exc:
            raise NotTrusted(f"token refused: {exc}") from exc
        if (head.get("typ"), head.get("kid")) != (TOKEN_TYPE, self._trust.kid):
            raise NotTrusted("token of another type or signed with another key")
        return _caller(claims.get("caller_kind"), claims.get("sandbox_id"))


def _caller(kind: Any, sandbox_id: Any) -> Caller:
    if kind == GATEWAY:
        return Caller(GATEWAY)
    if kind != SUPERVISOR or not isinstance(sandbox_id, str) or not sandbox_id:
        raise NotTrusted("the token names neither the gateway nor a sandbox")
    return Caller(SUPERVISOR, sandbox_id)
