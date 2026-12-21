"""The part of the gateway's TOML that puts this project in front of Stripe.

Two services are registered: the interceptor (judges every operator action
that could reach a customer's card) and the guard (judges every request to
Stripe). The interceptor's bindings come from the same table it announces, so
the gateway's allowlist and the interceptor's manifest cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from countersign.guard.service import MAX_BODY_BYTES
from countersign.interceptor.dispatch import BINDINGS
from countersign.interceptor.service import INTERCEPTOR_NAME

BEGIN_MARK = "# >>> countersign (managed by scripts/gateway-ctl.sh)"
END_MARK = "# <<< countersign"
ORDER = 10
# Longer than the services' own lookups may take, so that a slow lookup ends as
# a clear refusal from the service rather than as a timeout in the gateway.
TIMEOUT = "5s"
MAX_RESPONSE_BYTES = 1_048_576


class RegistrationError(Exception):
    """The registration block cannot be rendered."""


@dataclass(frozen=True)
class GuardEndpoint:
    """Where the gateway and its sandboxes find the guard, and how they know it is the guard."""

    name: str
    address: str  # reachable from this host and from containers
    port: int
    ca_cert: Path


def _absolute(path: Path, what: str) -> str:
    if not path.is_absolute() or '"' in str(path) or "\\" in str(path):
        raise RegistrationError(f"{what} must be an absolute path without quotes")
    return str(path)


def _interceptor_lines(socket_path: Path) -> list[str]:
    lines = [
        "[[openshell.gateway.interceptors]]",
        f'name               = "{INTERCEPTOR_NAME}"',
        f'grpc_endpoint      = "unix://{_absolute(socket_path, "the interceptor socket")}"',
        f"order              = {ORDER}",
        'failure_policy     = "fail_closed"',
        'binding_policy     = "allowlist"',
        f'timeout            = "{TIMEOUT}"',
        f"max_response_bytes = {MAX_RESPONSE_BYTES}",
    ]
    for binding in BINDINGS:
        phases = ", ".join(f'"{phase}"' for phase in binding.phases)
        lines += [
            "",
            "[[openshell.gateway.interceptors.bindings]]",
            f'rpc            = "{binding.rpc}"',
            f"phases         = [{phases}]",
            f'failure_policy = "{binding.failure_policy}"',
        ]
    return lines


def _guard_lines(guard: GuardEndpoint) -> list[str]:
    host = f"[{guard.address}]" if ":" in guard.address else guard.address
    if '"' in host or "/" in host:
        raise RegistrationError("the guard's address must be an IP address or a host name")
    return [
        "",
        "[[openshell.supervisor.middleware]]",
        f'name              = "{guard.name}"',
        f'grpc_endpoint     = "https://{host}:{guard.port}"',
        f'tls_ca_cert_path  = "{_absolute(guard.ca_cert, "the guard certificate")}"',
        'binding_policy    = "exact"',
        'bindings          = ["http_request_pre_credentials"]',
        f"max_payload_bytes = {MAX_BODY_BYTES}",
        f'timeout           = "{TIMEOUT}"',
    ]


def render_block(socket_path: Path, guard: GuardEndpoint) -> str:
    return "\n".join([BEGIN_MARK, *_interceptor_lines(socket_path), *_guard_lines(guard), END_MARK]) + "\n"


def strip_block(toml_text: str) -> str:
    """Remove a previously added block; text without one is returned unchanged."""
    kept: list[str] = []
    skipping = False
    for line in toml_text.splitlines(keepends=True):
        if _is_begin(line):
            skipping = True
        if not skipping:
            kept.append(line)
        if line.startswith(END_MARK):
            skipping = False
    return "".join(kept)


def _is_begin(line: str) -> bool:
    # Also the wording an earlier version of this project used.
    return line.startswith("# >>> countersign")


def is_registered(toml_text: str) -> bool:
    return any(_is_begin(line) for line in toml_text.splitlines())
