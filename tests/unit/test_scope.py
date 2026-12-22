"""Resolving a sandbox to its customer through attached credentials."""

from __future__ import annotations

import pytest

from countersign.gateway import GatewayError, ProviderRef
from countersign.scope import GatewayScope, ScopeError

from .factories import TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

PROVIDER_A = ProviderRef(TENANT_A.provider, TENANT_A.profile)
PROVIDER_B = ProviderRef(TENANT_B.provider, TENANT_B.profile)
GITHUB = ProviderRef("github", "github")


class FakeGateway:
    def __init__(self) -> None:
        self.attached = {
            "home-a": (PROVIDER_A, GITHUB),
            "oc-18fuzgm65eke4gml": (PROVIDER_A,),
            "home-b": (PROVIDER_B,),
            "scratch": (GITHUB,),
            "mixed": (PROVIDER_A, PROVIDER_B),
        }
        self.providers = {ref.name: ref for ref in (PROVIDER_A, PROVIDER_B, GITHUB)}
        self.down = False

    def providers_of(self, sandbox: str) -> tuple[ProviderRef, ...]:
        if self.down:
            raise GatewayError("UNAVAILABLE", "gateway down")
        if sandbox not in self.attached:
            raise GatewayError("NOT_FOUND", "no such sandbox")
        return self.attached[sandbox]

    def provider(self, name: str) -> ProviderRef | None:
        if self.down:
            raise GatewayError("UNAVAILABLE", "gateway down")
        return self.providers.get(name)

    def sandboxes(self) -> dict[str, str]:
        if self.down:
            raise GatewayError("UNAVAILABLE", "gateway down")
        return {f"id-of-{name}": name for name in self.attached}


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def scope(gateway: FakeGateway) -> GatewayScope:
    return GatewayScope(make_settings(), gateway)  # type: ignore[arg-type]


def test_sandbox_belongs_to_the_customer_whose_credential_it_holds(scope: GatewayScope) -> None:
    assert scope.customers_of_sandbox("home-a") == (TENANT_A,)
    assert scope.customers_of_sandbox("oc-18fuzgm65eke4gml") == (TENANT_A,)
    assert scope.customers_of_sandbox("home-b") == (TENANT_B,)
    assert scope.customers_of_sandbox("scratch") == ()
    assert scope.customers_of_sandbox("mixed") == (TENANT_A, TENANT_B)


def test_provider_names_resolve_to_customers(scope: GatewayScope) -> None:
    assert scope.customers_of_providers([TENANT_A.provider, "github"]) == (TENANT_A,)
    assert scope.customers_of_providers(["github", "does-not-exist"]) == ()
    assert scope.customers_of_providers([TENANT_B.provider, TENANT_A.provider]) == (TENANT_B, TENANT_A)


def test_a_provider_with_another_name_but_a_customer_profile_still_counts(
    scope: GatewayScope, gateway: FakeGateway
) -> None:
    gateway.providers["alias"] = ProviderRef("alias", TENANT_B.profile)
    assert scope.customers_of_providers(["alias"]) == (TENANT_B,)


def test_all_sandboxes_of_a_customer_are_found(scope: GatewayScope) -> None:
    assert scope.sandboxes_of(TENANT_A) == ("home-a", "oc-18fuzgm65eke4gml", "mixed")
    assert scope.sandboxes_of(TENANT_B) == ("home-b", "mixed")


def test_a_sandbox_removed_since_the_list_was_made_does_not_hide_the_others(
    scope: GatewayScope, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = {"id-of-gone": "gone", **gateway.sandboxes()}
    monkeypatch.setattr(gateway, "sandboxes", lambda: listed)
    assert scope.sandboxes_of(TENANT_A) == ("home-a", "oc-18fuzgm65eke4gml", "mixed")
    with pytest.raises(ScopeError):
        scope.customers_of_sandbox("gone")  # a decision depends on this answer, so no guessing
    gateway.down = True
    with pytest.raises(ScopeError):
        scope.sandboxes_of(TENANT_A)


def test_a_sandbox_id_leads_to_its_name_and_customer(scope: GatewayScope) -> None:
    seat = scope.seat("id-of-home-b")
    assert (seat.name, seat.customers) == ("home-b", (TENANT_B,))
    with pytest.raises(ScopeError, match="no sandbox with id"):
        scope.seat("home-b")  # a name is not an id


def test_gateway_failures_are_reported_not_guessed(scope: GatewayScope, gateway: FakeGateway) -> None:
    with pytest.raises(ScopeError):
        scope.customers_of_sandbox("unknown-sandbox")
    gateway.down = True
    with pytest.raises(ScopeError):
        scope.customers_of_providers([TENANT_A.provider])
    with pytest.raises(ScopeError):
        scope.sandboxes_of(TENANT_A)
    with pytest.raises(ScopeError):
        scope.seat("id-of-home-a")
