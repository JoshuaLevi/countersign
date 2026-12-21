"""What the command-line modules share."""

from __future__ import annotations

from pathlib import Path

from countersign.config import Settings, Tenant
from countersign.gateway import GatewayAddress, GatewayClient
from countersign.signing import SoftwareSigner


class CliError(Exception):
    """A problem to report to the person at the terminal."""


def gateway_client() -> GatewayClient:
    """The gateway that the ``openshell`` command line is registered with."""
    return GatewayClient(GatewayAddress.from_openshell_cli())


def tenant_named(settings: Settings, name: str) -> Tenant:
    tenant = settings.tenant(name)
    if tenant is None:
        known = ", ".join(t.name for t in settings.tenants)
        raise CliError(f"unknown customer {name!r}; known: {known}")
    return tenant


def device_path(settings: Settings, tenant: Tenant) -> Path:
    return settings.state_dir / "devices" / f"{tenant.name}.pem"


def software_device(settings: Settings, name: str) -> SoftwareSigner:
    """A customer's software test device, for runs without a phone."""
    path = device_path(settings, tenant_named(settings, name))
    if not path.exists():
        raise CliError(f"no test device at {path}; run 'countersign enroll-test-device'")
    return SoftwareSigner.load(path)
