"""The gateway TOML block that registers this interceptor.

Generated from the same binding table the interceptor announces, so the
gateway's allowlist and the interceptor's manifest cannot drift apart.
"""

from __future__ import annotations

from pathlib import Path

from countersign.interceptor.dispatch import BINDINGS
from countersign.interceptor.service import INTERCEPTOR_NAME

BEGIN_MARK = "# >>> countersign payer-signature interceptor (managed by scripts/gateway-ctl.sh)"
END_MARK = "# <<< countersign payer-signature interceptor"
ORDER = 10
# Longer than the interceptor's own gateway lookup timeout, so a slow lookup
# ends as a clear refusal from the interceptor rather than a gateway timeout.
EVALUATION_TIMEOUT = "5s"
MAX_RESPONSE_BYTES = 1_048_576


class RegistrationError(Exception):
    """The registration block cannot be rendered."""


def _phases(phases: tuple[str, ...]) -> str:
    return "[" + ", ".join(f'"{phase}"' for phase in phases) + "]"


def render_block(socket_path: Path) -> str:
    """TOML for ``[[openshell.gateway.interceptors]]`` with every binding."""
    if not socket_path.is_absolute() or '"' in str(socket_path):
        raise RegistrationError("the interceptor socket path must be absolute and unquoted")
    lines = [
        BEGIN_MARK,
        "[[openshell.gateway.interceptors]]",
        f'name               = "{INTERCEPTOR_NAME}"',
        f'grpc_endpoint      = "unix://{socket_path}"',
        f"order              = {ORDER}",
        'failure_policy     = "fail_closed"',
        'binding_policy     = "allowlist"',
        f'timeout            = "{EVALUATION_TIMEOUT}"',
        f"max_response_bytes = {MAX_RESPONSE_BYTES}",
    ]
    for binding in BINDINGS:
        lines += [
            "",
            "[[openshell.gateway.interceptors.bindings]]",
            f'rpc            = "{binding.rpc}"',
            f"phases         = {_phases(binding.phases)}",
            f'failure_policy = "{binding.failure_policy}"',
        ]
    return "\n".join([*lines, END_MARK]) + "\n"


def strip_block(toml_text: str) -> str:
    """Remove a previously added block; text without one is returned unchanged."""
    kept: list[str] = []
    skipping = False
    for line in toml_text.splitlines(keepends=True):
        if line.rstrip("\n") == BEGIN_MARK:
            skipping = True
        if not skipping:
            kept.append(line)
        if line.rstrip("\n") == END_MARK:
            skipping = False
    return "".join(kept)


def is_registered(toml_text: str) -> bool:
    return BEGIN_MARK in toml_text
