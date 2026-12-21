"""Only this gateway and its own sandboxes may ask the guard anything."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from countersign.guard.auth import Caller, NotTrusted, TokenCheck
from countersign.guard.trust import GatewayTrust, TrustError, load_trust, save_trust, trust_from
from countersign.signing_base import b64url_encode

pytestmark = pytest.mark.unit

GATEWAY = Ed25519PrivateKey.generate()
ISSUER = "openshell-gateway:openshell"
AUDIENCE = "urn:openshell:extension:middleware:charge-guard"
KID = "8b6b5142699a69f207889c4e72211624"
SANDBOX_ID = "8ceabaff-f93b-457e-abf3-de80ce7c7cd7"


def public_x(key: Ed25519PrivateKey) -> str:
    return b64url_encode(key.public_key().public_bytes_raw())


TRUST = GatewayTrust(issuer=ISSUER, kid=KID, x=public_x(GATEWAY))


def token(key: Any = GATEWAY, headers: dict[str, Any] | None = None, algorithm: str = "EdDSA", **claims: Any) -> str:
    now = int(time.time())
    body = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": "s", "iat": now, "exp": now + 900, "jti": "one",
        "caller_kind": "supervisor", "sandbox_id": SANDBOX_ID, **claims,
    }  # fmt: skip
    body = {name: value for name, value in body.items() if value is not None}
    return jwt.encode(body, key, algorithm=algorithm, headers={"typ": "openshell-ext+jwt", "kid": KID, **(headers or {})})


def check(raw: str) -> Caller:
    return TokenCheck(TRUST, "charge-guard").caller((("authorization", f"Bearer {raw}"), ("user-agent", "x")))


def test_a_supervisor_is_known_by_its_sandbox() -> None:
    assert check(token()) == Caller("supervisor", SANDBOX_ID)
    assert check(token(caller_kind="gateway", sandbox_id=None)) == Caller("gateway", "")


def test_the_same_token_may_be_used_again() -> None:
    raw = token()  # OpenShell keeps one until it rotates it
    assert check(raw) == check(raw)


@pytest.mark.parametrize(
    "raw",
    [
        token(key=Ed25519PrivateKey.generate()),
        token(iss="openshell-gateway:lab"),
        token(aud="urn:openshell:extension:middleware:other"),
        token(exp=int(time.time()) - 60),
        token(exp=None),
        token(iat=int(time.time()) + 600),
        token(headers={"typ": "JWT"}),
        token(headers={"kid": "other"}),
        token(caller_kind="user"),
        token(caller_kind=None),
        token(sandbox_id=None),
        token(sandbox_id=""),
        token(sandbox_id=7),
        token(key="x" * 32, algorithm="HS256"),
        token(key=None, algorithm="none"),
        "not-a-token",
        "",
    ],
)
def test_any_other_token_is_refused(raw: str) -> None:
    with pytest.raises(NotTrusted):
        check(raw)


@pytest.mark.parametrize(
    "metadata",
    [
        (), (("authorization", token()),), (("authorization", f"Basic {token()}"),),
        (("authorization", f"Bearer {token()}"), ("authorization", f"Bearer {token()}")),
        (("authorization", b"Bearer x"),),
    ],
)  # fmt: skip
def test_a_call_needs_exactly_one_bearer_token(metadata: Any) -> None:
    with pytest.raises(NotTrusted):
        TokenCheck(TRUST, "charge-guard").caller(metadata)


def published(**overrides: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    key = {"kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig", "kid": KID, "x": public_x(GATEWAY)}
    return {"issuer": ISSUER, "jwks_uri": "https://127.0.0.1:17670/.well-known/jwks.json"}, {
        "keys": [{**key, **overrides}]
    }


def test_the_gateways_published_key_is_kept_on_file(tmp_path: Path) -> None:
    trust = trust_from(*published())
    assert trust == TRUST
    save_trust(tmp_path, trust)
    assert load_trust(tmp_path) == TRUST


@pytest.mark.parametrize("overrides", [{"kty": "RSA"}, {"crv": "Ed448"}, {"x": "AAAA"}, {"x": 5}, {"kid": ""}])
def test_only_one_clear_ed25519_key_is_accepted(overrides: dict[str, Any]) -> None:
    with pytest.raises(TrustError):
        trust_from(*published(**overrides))


def test_no_key_two_keys_or_no_issuer_is_refused(tmp_path: Path) -> None:
    about, keys = published()
    for wrong in ({"keys": []}, {"keys": keys["keys"] * 2}, {}, []):
        with pytest.raises(TrustError):
            trust_from(about, wrong)
    with pytest.raises(TrustError):
        trust_from({"issuer": "https://elsewhere"}, keys)
    with pytest.raises(TrustError, match="guard-setup"):
        load_trust(tmp_path)
