"""Is everything that the promise rests on in place?

"A card is only charged after its owner said yes" holds while the gateway asks
the interceptor, every sandbox has the guard attached, the key can only go to
Stripe and nobody can read it, and nobody switched on a gateway option that goes
around them. Each of those is a line here that can fail.
"""

from __future__ import annotations

import json
import socket
import ssl
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from countersign.attachment import attachment_problem
from countersign.boundary import BoundaryError
from countersign.cards import CardOnFile
from countersign.config import Settings, Tenant
from countersign.gateway import GatewayError
from countersign.profiles import credential_env, profile_problem
from countersign.provision import PROPOSALS_SETTING, OpenShell, ProvisionError
from countersign.registration import GuardEndpoint, render_block
from countersign.scope import ScopeError

# Gateway options that are off by default and must stay off: each one opens a way to a
# customer's key, or into a sandbox, that no interceptor sees.
MUST_STAY_OFF = frozenset(
    {
        "operator_enabled", "enable_secret_reveal", "enable_secret_endpoint_updates",
        "enable_sandbox_updates", "allow_driver_config", "enable_bind_mounts",
    }
)  # fmt: skip
BOOKKEEPING = frozenset({"source", "scope", "resource_version"})
CONNECT_SECONDS = 3.0


@dataclass(frozen=True)
class Check:
    name: str
    problem: str = ""

    @property
    def ok(self) -> bool:
        return not self.problem


class Policies(Protocol):
    def effective_policy(self, sandbox: str) -> dict[str, Any]: ...


class Roster(Protocol):
    def sandboxes_of(self, tenant: Tenant) -> tuple[str, ...]: ...


class Vault(Protocol):
    def hands_out(self, provider: str, credential: str) -> bool: ...


def _switched_on(doc: Any, where: str = "") -> list[str]:
    if isinstance(doc, list):
        return [found for item in doc for found in _switched_on(item, where)]
    if not isinstance(doc, Mapping):
        return []
    here = [f"{where}{key}" for key, value in doc.items() if key in MUST_STAY_OFF and value is not False]
    return here + [found for key, value in doc.items() for found in _switched_on(value, f"{where}{key}.")]


def gateway_file_checks(text: str, interceptor_socket: Path, guard: GuardEndpoint) -> tuple[Check, ...]:
    try:
        switched_on = _switched_on(tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        return (Check("gateway configuration", f"unreadable: {exc}"),)
    registered = render_block(interceptor_socket, guard) in text
    return (
        Check("no gateway option that goes around the checks", ", ".join(switched_on)),
        Check(
            "interceptor and guard registered, both fail closed",
            "" if registered else "our block is missing or was changed; run 'gateway-ctl.sh register'",
        ),
    )


def reachable(name: str, connect: Callable[[], None]) -> Check:
    try:
        connect()
    except (OSError, ssl.SSLError) as exc:
        return Check(f"{name} running", f"no answer: {exc}")
    return Check(f"{name} running")


def call_interceptor(path: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller:
        caller.settimeout(CONNECT_SECONDS)
        caller.connect(str(path))


def call_guard(guard: GuardEndpoint) -> None:
    """A TLS handshake with the certificate the gateway was given."""
    context = ssl.create_default_context(cafile=str(guard.ca_cert))
    context.set_alpn_protocols(["h2"])
    with (
        socket.create_connection((guard.address, guard.port), timeout=CONNECT_SECONDS) as caller,
        context.wrap_socket(caller, server_hostname=guard.address),
    ):
        return


def _plain(value: Any) -> Any:
    """What a profile says, without the empty fields and records the command line adds."""
    if isinstance(value, Mapping):
        kept = {k: _plain(v) for k, v in value.items() if k not in BOOKKEEPING}
        return {k: v for k, v in kept.items() if v not in ("", None, False, [], {})}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def profile_check(cli: OpenShell, settings: Settings, tenant: Tenant) -> Check:
    name = f"{tenant.title}: the key goes to {settings.place} only"
    try:
        profile = json.loads(cli.run("profile", "export", tenant.profile, "-o", "json"))
    except (ProvisionError, ValueError) as exc:
        return Check(name, f"profile {tenant.profile} could not be read: {exc}")
    return Check(name, profile_problem(_plain(profile), settings))


def key_check(vault: Vault, settings: Settings, tenant: Tenant) -> Check:
    """OpenShell can export a stored key, to a gateway administrator only. The office's login must not be one."""
    name = f"{tenant.title}: OpenShell keeps the key to itself"
    try:
        given = vault.hands_out(tenant.provider, credential_env(settings))
    except GatewayError as exc:
        return Check(name, f"it could not be asked: {exc}")
    return Check(name, f"this login can read the customer's {settings.place} key" if given else "")


def sandbox_checks(
    settings: Settings, tenant: Tenant, roster: Roster, policies: Policies, shell: OpenShell
) -> tuple[Check, ...]:
    try:
        names = roster.sandboxes_of(tenant)
    except ScopeError as exc:
        return (Check(f"{tenant.title}: sandboxes", str(exc)),)
    if not names:
        return (Check(f"{tenant.title}: no sandbox yet"),)
    return tuple(
        check
        for name in names
        for check in (_guarded(settings, tenant, name, policies), _may_ask(shell, tenant, name))
    )


def _guarded(settings: Settings, tenant: Tenant, sandbox: str, policies: Policies) -> Check:
    name = f"{tenant.title}: guard attached to sandbox {sandbox}"
    try:
        return Check(name, attachment_problem(policies.effective_policy(sandbox), settings, tenant))
    except BoundaryError as exc:
        return Check(name, str(exc))


def _may_ask(shell: OpenShell, tenant: Tenant, sandbox: str) -> Check:
    """Not a danger, but a new gateway has this off, and then no owner is ever asked anything."""
    name = f"{tenant.title}: the agent in sandbox {sandbox} may ask"
    try:
        value = json.loads(shell.run("settings", "get", sandbox, "--json"))["settings"][PROPOSALS_SETTING]["value"]
    except (ProvisionError, ValueError, KeyError, TypeError) as exc:
        return Check(name, f"its settings could not be read: {exc!r}")
    return Check(name, "" if value == "true" else f"it may not; run 'countersign let-ask {tenant.name}'")


def card_check(tenant: Tenant, card: Callable[[Tenant], CardOnFile], ask: Callable[[CardOnFile], object]) -> Check:
    """Stripe knows this customer, with the key on file."""
    try:
        found = card(tenant)
        ask(found)
    except Exception as exc:  # noqa: BLE001 - every failure is a line in the report
        return Check(f"{tenant.title}: card on file", str(exc))
    return Check(f"{tenant.title}: {found.label} on file")


def report(checks: Iterable[Check]) -> tuple[str, bool]:
    lines, fine = [], True
    for check in checks:
        fine = fine and check.ok
        lines.append(f"  {'ok  ' if check.ok else 'FAIL'}  {check.name}" + (f": {check.problem}" if check.problem else ""))
    return "\n".join(lines), fine
