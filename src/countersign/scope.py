"""Which customer a sandbox belongs to.

A sandbox belongs to the customer whose Stripe provider it holds: OpenShell
attaches credential providers to sandboxes, and each customer has exactly one
provider profile. Following the credential rather than a configured sandbox
name means a new or renamed sandbox cannot step outside the rules.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from countersign.config import Settings, Tenant
from countersign.gateway import NOT_FOUND, GatewayClient, GatewayError


class ScopeError(Exception):
    """The gateway could not say which credentials are involved."""


@dataclass(frozen=True)
class Seat:
    """One running sandbox: its name, and the customers whose key it can use."""

    name: str
    customers: tuple[Tenant, ...]


class CustomerScope(Protocol):
    def customers_of_sandbox(self, sandbox: str) -> tuple[Tenant, ...]:
        """Customers whose Stripe provider is attached to this sandbox."""
        ...

    def customers_of_providers(self, providers: Sequence[str]) -> tuple[Tenant, ...]:
        """Customers whose Stripe provider is among these provider names."""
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

    def _holders(self, sandbox: str, *, may_be_gone: bool) -> tuple[Tenant, ...]:
        try:
            attached = self._gateway.providers_of(sandbox)
        except GatewayError as exc:
            if may_be_gone and exc.code == NOT_FOUND:
                return ()
            raise ScopeError(f"cannot list the providers of {sandbox}: {exc.message}") from exc
        return _distinct([self._settings.tenant_for_profile(ref.profile) for ref in attached])

    def customers_of_sandbox(self, sandbox: str) -> tuple[Tenant, ...]:
        return self._holders(sandbox, may_be_gone=False)

    def customers_of_providers(self, providers: Sequence[str]) -> tuple[Tenant, ...]:
        try:
            refs = [self._gateway.provider(name) for name in providers]
        except GatewayError as exc:
            raise ScopeError(f"cannot look up providers: {exc.message}") from exc
        return _distinct(
            [self._settings.tenant_for_profile(ref.profile) for ref in refs if ref is not None]
        )

    def _names_by_id(self) -> dict[str, str]:
        try:
            return self._gateway.sandboxes()
        except GatewayError as exc:
            raise ScopeError(f"cannot list sandboxes: {exc.message}") from exc

    def seat(self, sandbox_id: str) -> Seat:
        """The sandbox behind an id. Names can be used again later, ids never are."""
        name = self._names_by_id().get(sandbox_id)
        if name is None:
            raise ScopeError(f"the gateway has no sandbox with id {sandbox_id}")
        return Seat(name, self.customers_of_sandbox(name))

    def sandboxes_of(self, tenant: Tenant) -> tuple[str, ...]:
        """Names of the sandboxes that hold this customer's key. One removed meanwhile holds none."""
        names = self._names_by_id().values()
        return tuple(name for name in names if tenant in self._holders(name, may_be_gone=True))
