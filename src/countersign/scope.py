"""Which customer a sandbox belongs to.

A sandbox belongs to the customer whose supplier credential it holds: OpenShell
attaches credential providers to sandboxes, and each customer has exactly one
provider profile. Following the credential rather than a configured sandbox
name means a new or renamed sandbox cannot step outside the rules.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from countersign.config import Settings, Tenant
from countersign.gateway import GatewayClient, GatewayError


class ScopeError(Exception):
    """The gateway could not say which credentials are involved."""


class CustomerScope(Protocol):
    def customers_of_sandbox(self, sandbox: str) -> tuple[Tenant, ...]:
        """Customers whose supplier credential is attached to this sandbox."""
        ...

    def customers_of_providers(self, providers: Sequence[str]) -> tuple[Tenant, ...]:
        """Customers whose supplier credential is among these provider names."""
        ...


def _distinct(tenants: Sequence[Tenant | None]) -> tuple[Tenant, ...]:
    found: list[Tenant] = []
    for tenant in tenants:
        if tenant is not None and tenant not in found:
            found.append(tenant)
    return tuple(found)


class GatewayScope:
    """Answers from the gateway's own records of providers and attachments."""

    def __init__(self, settings: Settings, gateway: GatewayClient) -> None:
        self._settings = settings
        self._gateway = gateway

    def customers_of_sandbox(self, sandbox: str) -> tuple[Tenant, ...]:
        try:
            attached = self._gateway.providers_of(sandbox)
        except GatewayError as exc:
            raise ScopeError(f"cannot list the providers of {sandbox}: {exc.message}") from exc
        return _distinct([self._settings.tenant_for_profile(ref.profile) for ref in attached])

    def customers_of_providers(self, providers: Sequence[str]) -> tuple[Tenant, ...]:
        try:
            refs = [self._gateway.provider(name) for name in providers]
        except GatewayError as exc:
            raise ScopeError(f"cannot look up providers: {exc.message}") from exc
        return _distinct(
            [self._settings.tenant_for_profile(ref.profile) for ref in refs if ref is not None]
        )

    def sandboxes_of(self, tenant: Tenant) -> tuple[str, ...]:
        """Names of the sandboxes that hold this customer's credential."""
        try:
            names = self._gateway.sandbox_names()
        except GatewayError as exc:
            raise ScopeError(f"cannot list sandboxes: {exc.message}") from exc
        return tuple(name for name in names if tenant in self.customers_of_sandbox(name))
