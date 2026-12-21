"""The OpenShell gateway interceptor service (gRPC).

Implements ``openshell.gateway_interceptor.v1.GatewayInterceptor``. The gateway
calls ``Describe`` once at startup and ``Evaluate`` before it commits any of
the bound operations. A denial here is returned to whoever issued the gateway
call, with the reason, as PERMISSION_DENIED.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from concurrent import futures
from pathlib import Path
from typing import Any

import grpc
from google.protobuf import json_format

from countersign import protos
from countersign.decisions import Authority
from countersign.interceptor.dispatch import BINDINGS, evaluate
from countersign.ledger import Ledger
from countersign.verdicts import Decision, deny

INTERCEPTOR_NAME = "payer-signature"
LEDGER_NAME = "ledger-gateway.jsonl"
IMPLEMENTATION_NAME = "countersign/payer-signature"
CONTRACT_CAPABILITY = "openshell.gateway-interceptor.contract"
SUPPORTED_PROTOCOL_MAJOR = 1
DENIED_STATUS = "PERMISSION_DENIED"
WORKER_THREADS = 8
SHUTDOWN_GRACE_SECONDS = 2
_PHASES = {
    "validate": protos.interceptor.GATEWAY_INTERCEPTOR_PHASE_VALIDATE,
    "post_commit": protos.interceptor.GATEWAY_INTERCEPTOR_PHASE_POST_COMMIT,
}
# Names only. A payload can hold a whole policy, and nothing in it is needed as evidence.
_LEDGER_PAYLOAD_KEYS = (
    "sandbox", "name", "provider", "id", "chunkId", "settingKey", "acceptedChunkIds", "global",
)  # fmt: skip


def _manifest(version: str) -> Any:
    manifest = protos.interceptor.InterceptorManifest(
        name=INTERCEPTOR_NAME,
        failure_policy="fail_closed",
        provider_profiles=False,
        extension=protos.extension.PeerMetadata(
            protocol_version=protos.extension.ProtocolVersion(major=SUPPORTED_PROTOCOL_MAJOR),
            implementation_name=IMPLEMENTATION_NAME,
            implementation_version=version,
            supported_capabilities=[CONTRACT_CAPABILITY],
        ),
    )
    for binding in BINDINGS:
        manifest.bindings.append(
            protos.interceptor.InterceptorBinding(
                id=binding.binding_id,
                selector=protos.interceptor.InterceptorSelector(rpc=binding.rpc),
                phases=[_PHASES[phase] for phase in binding.phases],
                failure_policy=binding.failure_policy,
            )
        )
    return manifest


def _name_of(value: Any) -> Any:
    """A provider record is logged by its name; it can carry settings nobody asked to log."""
    if not isinstance(value, Mapping):
        return value
    metadata = value.get("metadata")
    return metadata.get("name") if isinstance(metadata, Mapping) else None


def _payload(request: Any, phase: str | None) -> dict[str, Any]:
    if phase == "validate":
        return json_format.MessageToDict(request.validate.proposed_operation)
    if phase == "post_commit":
        return json_format.MessageToDict(request.post_commit.committed_response)
    if phase == "modify_operation":
        return json_format.MessageToDict(request.modify_operation.proposed_operation)
    return {}


class PayerSignatureInterceptor(protos.interceptor_grpc.GatewayInterceptorServicer):
    def __init__(
        self,
        authority: Authority,
        ledger: Ledger,
        version: str,
        trace: Callable[[str, str, Mapping[str, Any]], None] | None = None,
    ) -> None:
        self._authority = authority
        self._ledger = ledger
        self._version = version
        self._trace = trace

    def Describe(self, request: Any, context: grpc.ServicerContext) -> Any:
        gateway = request.gateway
        if gateway.protocol_version.major != SUPPORTED_PROTOCOL_MAJOR:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, "unsupported gateway protocol")
        unsupported = [c for c in gateway.required_capabilities if c != CONTRACT_CAPABILITY]
        if unsupported:
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, f"unsupported capabilities: {unsupported}"
            )
        self._ledger.append(
            "describe",
            {"gateway": gateway.implementation_name, "version": gateway.implementation_version},
        )
        return _manifest(self._version)

    def SnapshotProviderProfiles(self, request: Any, context: grpc.ServicerContext) -> Any:
        context.abort(grpc.StatusCode.UNIMPLEMENTED, "this interceptor vends no provider profiles")

    def Evaluate(self, request: Any, context: grpc.ServicerContext) -> Any:
        phase = request.WhichOneof("phase")
        payload = _payload(request, phase)
        principal = dict(request.principal)
        if self._trace is not None:
            self._trace(request.method, phase or "", payload)
        decision = self._decide(request.method, phase or "", payload)
        self._record(request.method, phase or "", payload, principal, decision)
        result = protos.interceptor.InterceptorResult(
            allowed=decision.allowed, reason=f"{INTERCEPTOR_NAME}: {decision.reason}"
        )
        if not decision.allowed:
            result.status_code = DENIED_STATUS
        result.log_annotations["countersign_code"] = decision.code
        return result

    def _decide(self, method: str, phase: str, payload: Mapping[str, Any]) -> Decision:
        try:
            return evaluate(self._authority, method, phase, payload)
        except Exception as exc:  # noqa: BLE001 - a bug here must refuse, not allow
            print(f"decision error for {method}: {exc!r}", file=sys.stderr, flush=True)
            return deny("internal_error", "internal error while deciding; refusing")

    def _record(
        self,
        method: str,
        phase: str,
        payload: Mapping[str, Any],
        principal: Mapping[str, Any],
        decision: Decision,
    ) -> None:
        summary = {key: _name_of(payload[key]) for key in _LEDGER_PAYLOAD_KEYS if key in payload}
        self._ledger.append(
            "decision",
            {
                "method": method,
                "phase": phase,
                "principal": {k: principal[k] for k in ("kind", "subject", "source") if k in principal},
                "operation": summary,
                "allowed": decision.allowed,
                "code": decision.code,
                "reason": decision.reason,
            },
        )
        verdict = "ALLOW" if decision.allowed else "DENY "
        print(f"{verdict} {method}/{phase} [{decision.code}] {decision.reason}", flush=True)


def serve(
    listen: str,
    authority: Authority,
    ledger: Ledger,
    version: str,
    trace: Callable[[str, str, Mapping[str, Any]], None] | None = None,
) -> grpc.Server:
    """Start the service on ``unix:///abs/path.sock`` or ``host:port``."""
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=WORKER_THREADS))
    protos.interceptor_grpc.add_GatewayInterceptorServicer_to_server(
        PayerSignatureInterceptor(authority, ledger, version, trace), server
    )
    if listen.startswith("unix://"):
        socket_path = Path(listen[len("unix://") :])
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        socket_path.unlink(missing_ok=True)
        bound = server.add_insecure_port(f"unix:{socket_path}")
    else:
        bound = server.add_insecure_port(listen)
    if not bound:
        raise OSError(f"cannot listen on {listen}")
    server.start()
    return server
