"""The guard as OpenShell's supervisor calls it (gRPC over TLS).

Implements ``openshell.middleware.v1``: the gateway asks what this service is
and checks each policy with it; the supervisor of a sandbox sends every request
to Stripe here after the policy allowed it and before it adds the key. There is
no answer that means "skip the check": without a clear yes the request stops.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import grpc
from google.protobuf import json_format

from countersign import protos
from countersign.attachment import PAYER_KEY
from countersign.config import Settings, Tenant
from countersign.grpc_server import new_server
from countersign.guard.auth import GATEWAY, SUPERVISOR, Caller, NotTrusted, TokenCheck
from countersign.guard.certs import Certificates
from countersign.guard.requests import Asked, Forward
from countersign.ledger import Ledger
from countersign.scope import ScopeError, Seat
from countersign.verdicts import Refused

pb = protos.middleware
IMPLEMENTATION_NAME = "countersign/charge-guard"
CONTRACT = "openshell.supervisor-middleware.contract"
HTTP_HOOKS = "openshell.supervisor-middleware.http-hooks"
MAX_BODY_BYTES = 65536
WORKER_THREADS = 16
LEDGER_NAME = "ledger-guard.jsonl"
WHOLE_BODY = pb.HTTP_BODY_MODE_WHOLE_BODY


class Roster(Protocol):
    """The gateway's record of its sandboxes."""

    def seat(self, sandbox_id: str) -> Seat: ...


class Judge(Protocol):
    """Says what goes out instead of a request, or raises ``Refused``: for charges, or for another service."""

    def judge(self, tenant: Tenant, sandbox: str, asked: Asked) -> Forward: ...


@dataclass(frozen=True)
class Turn:
    """One request, with what is known about it so far."""

    tenant: str = ""
    sandbox: str = ""
    method: str = ""
    path: str = ""


def _manifest(version: str, audience: str) -> Any:
    return pb.MiddlewareManifest(
        name="charge-guard",
        expected_audience=audience,
        bindings=[
            pb.MiddlewareBinding(
                operation=pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_REQUEST,
                phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS,
                max_payload_bytes=MAX_BODY_BYTES,
            )
        ],
        extension=protos.extension.PeerMetadata(
            protocol_version=protos.extension.ProtocolVersion(major=1, minor=0),
            implementation_name=IMPLEMENTATION_NAME,
            implementation_version=version,
            supported_capabilities=[CONTRACT, HTTP_HOOKS],
            required_capabilities=[HTTP_HOOKS],
        ),
    )


def _deny(refused: Refused) -> Any:
    diagnostics = pb.MiddlewareDiagnostics(reason_code=refused.code, reason=refused.reason[:4000])
    return pb.HttpRequestHookResult(deny=pb.HttpDenial(diagnostics=diagnostics))


def _read_the_body() -> Any:
    inspect = pb.HttpInspect(whole_body=pb.HttpWholeBodyMode(max_body_bytes=MAX_BODY_BYTES))
    return pb.HttpRequestHookResult(preflight_result=pb.HttpPreflightResult(inspect=inspect))


def _send(forward: Forward) -> Any:
    headers = [
        pb.HeaderMutation(
            write=pb.WriteHeader(name=name, value=value, on_existing=pb.EXISTING_HEADER_ACTION_OVERWRITE)
        )
        for name, value in forward.headers.items()
    ]
    result = pb.HttpWholeBodyResult(header_mutations=headers)
    if forward.body is None:
        result.unchanged.SetInParent()
    else:
        result.replacement = forward.body
    return pb.HttpRequestHookResult(whole_body_result=result)


def _next(events: Iterator[Any], wanted: str) -> Any:
    for event in events:
        kind = event.WhichOneof("event")
        if kind == wanted:
            return getattr(event, wanted)
        if kind != "begin":
            break
    raise Refused("unexpected_event", f"OpenShell did not send {wanted}")


class GuardService(protos.middleware_grpc.SupervisorMiddlewareServicer, protos.middleware_grpc.HttpHooksServicer):
    def __init__(
        self, settings: Settings, guard: Judge, roster: Roster, tokens: TokenCheck,
        ledger: Ledger, version: str,
    ) -> None:  # fmt: skip
        self._settings = settings
        self._guard = guard
        self._roster = roster
        self._tokens = tokens
        self._ledger = ledger
        self._version = version

    def _caller(self, context: grpc.ServicerContext, *kinds: str) -> Caller:
        try:
            caller = self._tokens.caller(tuple(context.invocation_metadata()))
            if caller.kind in kinds:
                return caller
            reason = f"a {caller.kind} does not make this call"
        except NotTrusted as exc:
            reason = str(exc)
        print(f"DENY  caller [not_trusted] {reason}", flush=True)
        context.abort(grpc.StatusCode.UNAUTHENTICATED, "a token from this guard's gateway is required")
        raise NotTrusted(reason)  # abort raises; this line is for the type checker

    def Describe(self, request: Any, context: grpc.ServicerContext) -> Any:
        self._caller(context, GATEWAY, SUPERVISOR)
        return _manifest(self._version, self._tokens.audience)

    def ValidateConfig(self, request: Any, context: grpc.ServicerContext) -> Any:
        """The gateway asks this whenever a policy that names the guard is stored."""
        self._caller(context, GATEWAY, SUPERVISOR)
        tenant = self._payer(json_format.MessageToDict(request.config))
        reason = "" if tenant else f"the guard needs exactly {{{PAYER_KEY}: <a known customer>}}"
        return pb.ValidateConfigResponse(valid=tenant is not None, reason=reason)

    def _payer(self, config: Mapping[str, Any]) -> Tenant | None:
        name = config.get(PAYER_KEY)
        return self._settings.tenant(name) if set(config) == {PAYER_KEY} and isinstance(name, str) else None

    def EvaluateHttpRequestHook(self, events: Iterator[Any], context: grpc.ServicerContext) -> Iterator[Any]:
        caller, turn = self._caller(context, SUPERVISOR), Turn()
        try:
            first = _next(events, "preflight")
            target = first.request.target
            turn = Turn(method=target.method, path=target.path)
            tenant, seat = self._whose(caller, first)
            turn = Turn(tenant.name, seat.name, target.method, target.path)
            if WHOLE_BODY not in first.permitted_body_modes:
                raise Refused("body_not_readable", "the guard cannot read this body, so nothing is sent")
            yield _read_the_body()
            whole = _next(events, "whole_body")
            if whole.trailers:
                raise Refused("trailers_not_allowed", f"a request to {self._settings.place} has no trailers")
            headers = tuple((header.name.lower(), header.value) for header in first.request.headers)
            asked = Asked(target.method, target.path, target.query, headers, whole.data)
            forward = self._guard.judge(tenant, seat.name, asked)
            self._note(turn, True, forward.kind, forward.said, forward)
            answer = _send(forward)
        except Refused as refused:
            answer = self._refuse(turn, refused)
        except Exception as exc:  # noqa: BLE001 - a bug here must refuse, not allow
            print(f"guard error for {turn.method} {turn.path}: {exc!r}", file=sys.stderr, flush=True)
            answer = self._refuse(turn, Refused("internal_error", "internal error in the guard; refusing"))
        yield answer

    def _whose(self, caller: Caller, first: Any) -> tuple[Tenant, Seat]:
        """The one customer this sandbox belongs to, by the gateway's own record."""
        if first.context.sandbox_id != caller.sandbox_id:
            raise Refused("other_sandbox", "the token is for another sandbox than the request")
        target, processor = first.request.target, self._settings.processor
        if (target.host.lower(), target.port) != (processor.host, processor.port):
            raise Refused("other_host", f"{target.host}:{target.port} is not {processor.host}")
        try:
            seat = self._roster.seat(caller.sandbox_id)
        except ScopeError as exc:
            raise Refused("lookup_failed", f"cannot tell whose sandbox this is: {exc}") from exc
        if len(seat.customers) != 1:
            code = "mixed_customers" if seat.customers else "no_customer"
            raise Refused(code, f"sandbox {seat.name} holds the keys of {len(seat.customers)} customers")
        tenant = seat.customers[0]
        if self._payer(json_format.MessageToDict(first.config)) != tenant:
            raise Refused("other_payer", f"the policy of {seat.name} does not name {tenant.title}")
        return tenant, seat

    def _refuse(self, turn: Turn, refused: Refused) -> Any:
        self._note(turn, False, refused.code, refused.reason, None)
        return _deny(refused)

    def _note(self, turn: Turn, allowed: bool, code: str, reason: str, forward: Forward | None) -> None:
        """The record comes first: what cannot be written down does not go out."""
        payment = forward.payment_id if forward else _payment_in(turn.path)
        self._ledger.append(
            "request",
            {
                "tenant": turn.tenant, "sandbox": turn.sandbox, "method": turn.method, "path": turn.path,
                "kind": forward.kind if forward else "", "payment_id": payment, "allowed": allowed,
                "code": code, "reason": reason,
            },
        )  # fmt: skip
        verdict = "ALLOW" if allowed else "DENY "
        print(f"{verdict} {turn.method} {turn.path} [{code}] {reason}", flush=True)


def _payment_in(path: str) -> str:
    return next((part for part in path.split("/") if part.startswith("pi_")), "")


def serve(listen: str, service: GuardService, tls: Certificates) -> tuple[grpc.Server, int]:
    """Start on ``address:port`` with the guard's own certificate; returns the port."""
    server = new_server(WORKER_THREADS)
    protos.middleware_grpc.add_SupervisorMiddlewareServicer_to_server(service, server)
    protos.middleware_grpc.add_HttpHooksServicer_to_server(service, server)
    credentials = grpc.ssl_server_credentials([(tls.server_key.read_bytes(), tls.server_cert.read_bytes())])
    port = server.add_secure_port(listen, credentials)
    if not port:
        raise OSError(f"cannot listen on {listen}")
    server.start()
    return server, port
