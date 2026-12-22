"""Client for the OpenShell gateway API (gRPC over mutual TLS).

Uses the same client certificate as the ``openshell`` CLI, so every call made
here is subject to the same gateway interceptors as a command typed by the
operator.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import grpc
from google.protobuf import json_format

from countersign import protos

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_WORKSPACE = "default"


class GatewayError(Exception):
    """The gateway refused or failed a call."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def cli_config_dir() -> Path:
    """Where the ``openshell`` command line keeps its gateway registrations."""
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "openshell"


@dataclass(frozen=True)
class GatewayAddress:
    target: str
    ca_cert: Path
    client_cert: Path
    client_key: Path
    workspace: str = DEFAULT_WORKSPACE

    @staticmethod
    def from_openshell_cli(config_dir: Path | None = None) -> GatewayAddress:
        """Read the active gateway registration the ``openshell`` CLI uses."""
        config_dir = config_dir or cli_config_dir()
        try:
            name = (config_dir / "active_gateway").read_text(encoding="utf-8").strip()
            gateway_dir = config_dir / "gateways" / name
            metadata = json.loads((gateway_dir / "metadata.json").read_text(encoding="utf-8"))
            endpoint = urlsplit(metadata["gateway_endpoint"])
        except (OSError, ValueError, KeyError) as exc:
            raise GatewayError("NOT_CONFIGURED", f"no usable gateway registration: {exc}") from exc
        if metadata.get("auth_mode") != "mtls" or not endpoint.hostname or not endpoint.port:
            raise GatewayError("NOT_CONFIGURED", "only local mTLS gateways are supported")
        mtls = gateway_dir / "mtls"
        return GatewayAddress(
            target=f"{endpoint.hostname}:{endpoint.port}",
            ca_cert=mtls / "ca.crt",
            client_cert=mtls / "tls.crt",
            client_key=mtls / "tls.key",
        )


@dataclass(frozen=True)
class Proposal:
    """One Policy Advisor draft chunk."""

    chunk_id: str
    sandbox: str
    status: str
    rule_name: str
    rule: Mapping[str, Any]
    rationale: str
    review_token: str
    validation_result: str
    security_notes: str


@dataclass(frozen=True)
class ProviderRef:
    """A credential provider and the profile it was created from."""

    name: str
    profile: str


NOT_FOUND = "NOT_FOUND"
REFUSALS = frozenset({"PERMISSION_DENIED", "UNAUTHENTICATED"})
PAGE_SIZE = 1000


def _proposal(sandbox: str, chunk: Any) -> Proposal:
    rule = json_format.MessageToDict(chunk.proposed_rule, preserving_proto_field_name=True)
    return Proposal(
        chunk_id=chunk.id,
        sandbox=sandbox,
        status=chunk.status,
        rule_name=chunk.rule_name,
        rule=rule,
        rationale=chunk.rationale,
        review_token=chunk.review_token,
        validation_result=chunk.validation_result,
        security_notes=chunk.security_notes,
    )


class GatewayClient:
    """Thin, typed wrapper over the calls this project needs."""

    def __init__(
        self, address: GatewayAddress, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ) -> None:
        try:
            credentials = grpc.ssl_channel_credentials(
                root_certificates=address.ca_cert.read_bytes(),
                private_key=address.client_key.read_bytes(),
                certificate_chain=address.client_cert.read_bytes(),
            )
        except OSError as exc:
            raise GatewayError("NOT_CONFIGURED", f"cannot read client certificate: {exc}") from exc
        self._channel = grpc.secure_channel(address.target, credentials)
        self._stub = protos.openshell_grpc.OpenShellStub(self._channel)
        self._timeout = timeout_seconds
        self._scope = protos.datamodel.WorkspaceSelector(workspace=address.workspace)

    def close(self) -> None:
        self._channel.close()

    def _call(self, method: str, request: Any, timeout: float | None = None) -> Any:
        try:
            return getattr(self._stub, method)(request, timeout=timeout or self._timeout)
        except grpc.RpcError as exc:
            raise GatewayError(exc.code().name, exc.details() or "") from exc

    def proposals(self, sandbox: str, status: str = "pending") -> tuple[Proposal, ...]:
        request = protos.openshell.GetDraftPolicyRequest(
            sandbox=sandbox, status_filter=status, workspace_scope=self._scope
        )
        response = self._call("GetDraftPolicy", request)
        return tuple(_proposal(sandbox, chunk) for chunk in response.chunks)

    def proposal(self, sandbox: str, chunk_id: str) -> Proposal | None:
        return next((p for p in self.proposals(sandbox, "") if p.chunk_id == chunk_id), None)

    def rule_for(self, sandbox: str, chunk_id: str) -> Mapping[str, Any] | None:
        """``ChunkSource`` for the interceptor: the gateway's own record of a proposal."""
        found = self.proposal(sandbox, chunk_id)
        return found.rule if found is not None else None

    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]:
        request = protos.openshell.ApproveDraftChunkRequest(
            sandbox=sandbox,
            chunk_id=chunk_id,
            review_token=review_token,
            workspace_scope=self._scope,
        )
        response = self._call("ApproveDraftChunk", request)
        return response.policy_version, response.policy_hash

    def providers_of(self, sandbox: str) -> tuple[ProviderRef, ...]:
        """Credential providers attached to a sandbox."""
        request = protos.openshell.ListSandboxProvidersRequest(
            sandbox=sandbox, page_size=PAGE_SIZE, workspace_scope=self._scope
        )
        response = self._call("ListSandboxProviders", request)
        return tuple(ProviderRef(p.metadata.name, p.type) for p in response.providers)

    def provider(self, name: str) -> ProviderRef | None:
        request = protos.openshell.GetProviderRequest(name=name, workspace_scope=self._scope)
        try:
            found = self._call("GetProvider", request).provider
        except GatewayError as exc:
            if exc.code == NOT_FOUND:
                return None
            raise
        return ProviderRef(found.metadata.name, found.type)

    def hands_out(self, provider: str, credential: str) -> bool:
        """Does OpenShell give this certificate a stored key? An answer is thrown away unread."""
        request = protos.openshell.GetProviderCredentialsRequest(
            name=provider, credential_keys=[credential], workspace_scope=self._scope
        )
        try:
            self._call("GetProviderCredentials", request)
        except GatewayError as exc:
            if exc.code in REFUSALS:
                return False
            raise
        return True

    def sandboxes(self) -> dict[str, str]:
        """Every sandbox in this workspace: id and name."""
        request = protos.openshell.ListSandboxesRequest(
            page_size=PAGE_SIZE, workspace_scope=self._scope
        )
        response = self._call("ListSandboxes", request)
        return {sandbox.metadata.id: sandbox.metadata.name for sandbox in response.sandboxes}

    def edit_rule(self, sandbox: str, chunk_id: str, rule: Mapping[str, Any]) -> None:
        """Replace a pending proposal's rule (an operator action the gateway offers)."""
        proposed = protos.sandbox.NetworkPolicyRule()
        try:
            json_format.ParseDict(dict(rule), proposed)
        except json_format.ParseError as exc:
            raise GatewayError("INVALID_ARGUMENT", f"not a network rule: {exc}") from exc
        request = protos.openshell.EditDraftChunkRequest(
            sandbox=sandbox, chunk_id=chunk_id, proposed_rule=proposed, workspace_scope=self._scope
        )
        self._call("EditDraftChunk", request)

    def reject(self, sandbox: str, chunk_id: str, reason: str) -> None:
        request = protos.openshell.RejectDraftChunkRequest(
            sandbox=sandbox, chunk_id=chunk_id, reason=reason, workspace_scope=self._scope
        )
        self._call("RejectDraftChunk", request)

    def remove_rule(self, sandbox: str, rule_name: str) -> None:
        """Close a route again; removals are never gated on a signature."""
        operation = protos.openshell.PolicyMergeOperation(
            remove_rule=protos.openshell.RemoveNetworkRule(rule_name=rule_name)
        )
        request = protos.openshell.UpdateConfigRequest(
            sandbox=sandbox, merge_operations=[operation], workspace_scope=self._scope
        )
        self._call("UpdateConfig", request)
