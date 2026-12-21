"""Resolving a sandbox to its customer through attached credentials."""

from __future__ import annotations

import pytest

from countersign.gateway import GatewayError, ProviderRef
from countersign.scope import GatewayScope, ScopeError

from .factories import TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

PROVIDER_A = ProviderRef("supplier-acct-a", "parts-supplier-acct-a")
PROVIDER_B = ProviderRef("supplier-acct-b", "parts-supplier-acct-b")
GITHUB = ProviderRef("github", "github")


class FakeGateway:
    def __init__(self) -> None:
        self.attached = {
            "job-a": (PROVIDER_A, GITHUB),
            "oc-18fuzgm65eke4gml": (PROVIDER_A,),
            "job-b": (PROVIDER_B,),
            "scratch": (GITHUB,),
            "mixed": (PROVIDER_A, PROVIDER_B),
        }
        self.providers = {ref.name: ref for ref in (PROVIDER_A, PROVIDER_B, GITHUB)}
        self.down = False

    def providers_of(self, sandbox: str) -> tuple[ProviderRef, ...]:
        if self.down or sandbox not in self.attached:
            raise GatewayError("NOT_FOUND", "no such sandbox")
        return self.attached[sandbox]

    def provider(self, name: str) -> ProviderRef | None:
        if self.down:
            raise GatewayError("UNAVAILABLE", "gateway down")
        return self.providers.get(name)

    def sandbox_names(self) -> tuple[str, ...]:
        if self.down:
            raise GatewayError("UNAVAILABLE", "gateway down")
        return tuple(self.attached)


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def scope(gateway: FakeGateway) -> GatewayScope:
    return GatewayScope(make_settings(), gateway)  # type: ignore[arg-type]


def test_sandbox_belongs_to_the_customer_whose_credential_it_holds(scope: GatewayScope) -> None:
    assert scope.customers_of_sandbox("job-a") == (TENANT_A,)
    assert scope.customers_of_sandbox("oc-18fuzgm65eke4gml") == (TENANT_A,)
    assert scope.customers_of_sandbox("job-b") == (TENANT_B,)
    assert scope.customers_of_sandbox("scratch") == ()
    assert scope.customers_of_sandbox("mixed") == (TENANT_A, TENANT_B)


def test_provider_names_resolve_to_customers(scope: GatewayScope) -> None:
    assert scope.customers_of_providers(["supplier-acct-a", "github"]) == (TENANT_A,)
    assert scope.customers_of_providers(["github", "does-not-exist"]) == ()
    assert scope.customers_of_providers(["supplier-acct-b", "supplier-acct-a"]) == (TENANT_B, TENANT_A)


def test_a_provider_with_another_name_but_a_customer_profile_still_counts(
    scope: GatewayScope, gateway: FakeGateway
) -> None:
    gateway.providers["alias"] = ProviderRef("alias", "parts-supplier-acct-b")
    assert scope.customers_of_providers(["alias"]) == (TENANT_B,)


def test_all_sandboxes_of_a_customer_are_found(scope: GatewayScope) -> None:
    assert scope.sandboxes_of(TENANT_A) == ("job-a", "oc-18fuzgm65eke4gml", "mixed")
    assert scope.sandboxes_of(TENANT_B) == ("job-b", "mixed")


def test_gateway_failures_are_reported_not_guessed(scope: GatewayScope, gateway: FakeGateway) -> None:
    with pytest.raises(ScopeError):
        scope.customers_of_sandbox("unknown-sandbox")
    gateway.down = True
    with pytest.raises(ScopeError):
        scope.customers_of_providers(["supplier-acct-a"])
    with pytest.raises(ScopeError):
        scope.sandboxes_of(TENANT_A)
