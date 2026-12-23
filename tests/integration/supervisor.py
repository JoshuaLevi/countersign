"""Plays OpenShell's supervisor: asks the guard about each request, then adds the key and sends it on.

It follows the published contract (proto/supervisor_middleware.proto) step by
step, over TLS and with a token signed by the "gateway", so the guard under test
is the same process code that runs behind a real sandbox.
"""

from __future__ import annotations

import json
import queue
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import grpc
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from google.protobuf import json_format

from countersign import protos
from countersign.guard.trust import GatewayTrust
from countersign.signing_base import b64url_encode
from countersign.stripe.forms import FORM_TYPE

pb = protos.middleware
ISSUER, KID = "openshell-gateway:test", "key-1"
WHOLE = pb.HTTP_BODY_MODE_WHOLE_BODY
MAX_BODY = 65536


@dataclass(frozen=True)
class Gateway:
    """The signing side of the gateway: it vouches for its sandboxes."""

    key: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate)

    def trust(self) -> GatewayTrust:
        return GatewayTrust(ISSUER, KID, b64url_encode(self.key.public_key().public_bytes_raw()))

    def token(self, sandbox_id: str = "", guard: str = "charge-guard") -> str:
        now = int(time.time())
        who = {"caller_kind": "supervisor", "sandbox_id": sandbox_id} if sandbox_id else {"caller_kind": "gateway"}
        claims = {"iss": ISSUER, "aud": f"urn:openshell:extension:middleware:{guard}", "iat": now, "exp": now + 900,
                  "sub": "test", "jti": f"{now}", **who}  # fmt: skip
        return jwt.encode(claims, self.key, algorithm="EdDSA", headers={"typ": "openshell-ext+jwt", "kid": KID})


@dataclass(frozen=True)
class Answer:
    status: int
    doc: dict[str, Any]

    @property
    def code(self) -> str:
        """The reason a sandbox sees, or the status of a payment."""
        error = self.doc.get("error")
        if isinstance(error, Mapping):
            return str(error.get("code"))
        return str(self.doc.get("reason_code") or self.doc.get("status") or self.doc.get("object"))


@dataclass
class Supervisor:
    """One sandbox's way out to Stripe."""

    guard_address: str
    guard_ca: Path
    stripe_url: str
    stripe_key: str
    gateway: Gateway
    sandbox_id: str
    payer: str
    host: str = "api.stripe.com"
    port: int = 443
    whole: Any = None
    sent: list[tuple[str, str, dict[str, str], bytes]] = field(default_factory=list)

    def channel(self) -> grpc.Channel:
        return grpc.secure_channel(
            self.guard_address, grpc.ssl_channel_credentials(self.guard_ca.read_bytes())
        )

    def preflight(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> Any:
        where, _, query = path.partition("?")
        encoded = "content-encoding" in headers
        event = pb.HttpRequestHookPreflight(
            request=pb.HttpRequestPreflightHead(
                target=pb.HttpRequestTarget(
                    scheme="https", host=self.host, port=self.port, method=method, path=where, query=query
                ),
                headers=[pb.HttpHeader(name=name, value=value) for name, value in headers.items()],
            ),
            phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS,
            context=pb.RequestContext(request_id="r-1", sandbox_id=self.sandbox_id, sandbox="display-name"),
            middleware_name="charge-guard",
            permitted_body_modes=[] if encoded else [WHOLE],
            limits=pb.HttpBodyLimits(max_whole_body_bytes=MAX_BODY),
            declared_body_bytes=len(body),
        )
        json_format.ParseDict({"payer": self.payer}, event.config)
        return pb.HttpRequestHookEvent(preflight=event)

    def go(
        self, method: str, path: str, body: bytes = b"", headers: Mapping[str, str] | None = None, whole: Any = None
    ) -> Answer:  # fmt: skip
        """One request from inside the sandbox. ``whole`` replaces the event that carries the body."""
        self.whole = whole or pb.HttpRequestHookEvent(whole_body=pb.HttpWholeBody(data=body))
        seen = {"content-type": FORM_TYPE, **(headers or {})} if method == "POST" else dict(headers or {})
        events: queue.Queue[Any] = queue.Queue()
        events.put(self.preflight(method, path, seen, body))
        with self.channel() as channel:
            answers = protos.middleware_grpc.HttpHooksStub(channel).EvaluateHttpRequestHook(
                iter(events.get, None), timeout=5,
                metadata=(("authorization", f"Bearer {self.gateway.token(self.sandbox_id)}"),),
            )  # fmt: skip
            try:
                return self._follow(answers, events, method, path, seen, body)
            except grpc.RpcError as exc:
                return Answer(403, {"error": "middleware_failed", "detail": exc.code().name})
            finally:
                events.put(None)

    def _follow(
        self, answers: Iterator[Any], events: queue.Queue[Any], method: str, path: str,
        headers: dict[str, str], body: bytes,
    ) -> Answer:  # fmt: skip
        first = next(answers)
        if first.WhichOneof("result") == "deny":
            return _denied(first)
        assert first.preflight_result.inspect.whole_body.max_body_bytes > 0, "the guard must read every body"
        headers = _mutated(headers, first.preflight_result.header_mutations)
        begin = pb.HttpBegin(headers=[pb.HttpHeader(name=n, value=v) for n, v in headers.items()])
        events.put(pb.HttpRequestHookEvent(begin=begin))
        events.put(self.whole)
        last = next(answers)
        if last.WhichOneof("result") == "deny":
            return _denied(last)
        result = last.whole_body_result
        headers = _mutated(headers, result.header_mutations)
        final = result.replacement if result.WhichOneof("body") == "replacement" else body
        self.sent.append((method, path, headers, final))
        return self._to_stripe(method, path, headers, final)

    def _to_stripe(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> Answer:
        request = urllib.request.Request(self.stripe_url + path, data=body or None, method=method)
        for name, value in headers.items():
            request.add_header(name, value)
        request.add_header("Authorization", f"Bearer {self.stripe_key}")  # only now, outside the sandbox
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return Answer(response.status, json.loads(response.read() or b"{}"))
        except urllib.error.HTTPError as exc:
            return Answer(exc.code, json.loads(exc.read()))


def _denied(result: Any) -> Answer:
    return Answer(403, {"error": "middleware_denied", "reason_code": result.deny.diagnostics.reason_code})


def _mutated(headers: Mapping[str, str], mutations: Any) -> dict[str, str]:
    changed = dict(headers)
    for mutation in mutations:
        if mutation.WhichOneof("operation") == "write":
            assert mutation.write.on_existing == pb.EXISTING_HEADER_ACTION_OVERWRITE
            changed[mutation.write.name] = mutation.write.value
        else:
            changed.pop(mutation.remove.name, None)
    return changed
