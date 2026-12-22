"""Every other way an operator could reach a customer's card or take the guard away."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from countersign.attachment import attachment_section
from countersign.policy_decisions import (
    decide_draft_edit,
    decide_policy_change,
    decide_profile_change,
    decide_provider_attach,
    decide_provider_secrets,
    decide_provider_update,
    decide_sandbox_create,
)
from countersign.profiles import render_profile

from .factories import PAYMENT_ID, TENANT_A, TENANT_B, endpoint
from .test_decisions import PYPI
from .worlds import OPENCLAW_SANDBOX, World

pytestmark = pytest.mark.unit

CONFIRM = f"/v1/payment_intents/{PAYMENT_ID}/confirm"
STRIPE_WIDE = endpoint("POST", "/v1/payment_intents/*/confirm")


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def add_rule(target: dict[str, Any], sandbox: str = TENANT_A.sandbox) -> dict[str, Any]:
    rule = {"name": "x", "endpoints": [target], "binaries": [{"path": "/usr/bin/bash"}]}
    return {"sandbox": sandbox, "mergeOperations": [{"addRule": {"ruleName": "x", "rule": rule}}]}


def guarded(world: World, tenant: Any = TENANT_A, **sections: Any) -> dict[str, Any]:
    """A sandbox policy as the gateway hands it over, with the guard of this customer."""
    return {"version": 1.0, "networkMiddlewares": attachment_section(world.settings, tenant), **sections}


# --- calls that cannot be read ----------------------------------------------------


@pytest.mark.parametrize("payload", [{}, {"profiles": []}, {"profiles": {}}, {"profiles": "x"}, {"profiles": ["x"]}, {"profile": None}])
def test_a_profile_call_without_a_readable_profile_is_refused(world: World, payload: dict[str, Any]) -> None:
    assert decide_profile_change(world.authority, payload).code == "profile_changed"


@pytest.mark.parametrize("name", ["", None, 7, ["stripe"]])
def test_a_provider_without_a_readable_name_is_refused(world: World, name: Any) -> None:
    created = {"spec": {"providers": [name], "policy": guarded(world)}}
    assert decide_sandbox_create(world.authority, created).code == "provider_changed"
    assert decide_provider_attach(world.authority, "scratch", name).code == "provider_changed"
    assert decide_provider_update(world.authority, {"provider": {"metadata": {"name": name}}}).code == "provider_changed"
    assert decide_provider_secrets(world.authority, {"provider": name}).code == "provider_changed"


# --- policy of a running sandbox -------------------------------------------------


@pytest.mark.parametrize("sandbox", [TENANT_A.sandbox, TENANT_B.sandbox, OPENCLAW_SANDBOX, "scratch"])
def test_nobody_opens_stripe_by_hand(world: World, sandbox: str) -> None:
    decision = decide_policy_change(world.authority, add_rule(STRIPE_WIDE, sandbox))
    assert (decision.allowed, decision.code) == (False, "needs_payer")
    assert "signed by the paying customer" in decision.reason


def test_not_even_the_exact_route_of_one_charge(world: World) -> None:
    assert decide_policy_change(world.authority, add_rule(endpoint("POST", CONFIRM))).code == "needs_payer"


def test_other_hosts_stay_the_operators_business(world: World) -> None:
    world.scope.broken = True  # no lookup needed
    assert decide_policy_change(world.authority, add_rule(PYPI)).code == "outside_scope"


def test_closing_a_route_is_always_allowed(world: World) -> None:
    payload = {"sandbox": TENANT_A.sandbox, "mergeOperations": [{"removeRule": {"ruleName": "charge_x"}}]}
    assert decide_policy_change(world.authority, payload).allowed


def test_adding_paths_to_an_existing_rule_is_judged_by_its_host(world: World) -> None:
    def payload(host: str) -> dict[str, Any]:
        target = {"ruleName": "r", "host": host, "ports": [443.0]}
        allow = [{"allow": {"method": "POST", "path": "/v1/refunds"}}]
        return {"sandbox": TENANT_A.sandbox, "mergeOperations": [{"addAllowRules": {"target": target, "rules": allow}}]}

    assert decide_policy_change(world.authority, payload("api.stripe.com")).code == "needs_payer"
    assert decide_policy_change(world.authority, payload("*.stripe.com")).code == "needs_payer"
    assert decide_policy_change(world.authority, payload("")).code == "needs_payer"
    assert decide_policy_change(world.authority, payload("api.github.com")).allowed


def test_an_operation_nobody_knows_is_refused(world: World) -> None:
    payload = {"sandbox": TENANT_A.sandbox, "mergeOperations": [{"addSomethingNew": {}}]}
    assert decide_policy_change(world.authority, payload).code == "unknown_operation"


def test_replacing_the_policy_may_not_take_the_guard_off(world: World) -> None:
    bare = {"sandbox": TENANT_A.sandbox, "policy": {"version": 1.0, "networkPolicies": {}}}
    decision = decide_policy_change(world.authority, bare)
    assert (decision.allowed, decision.code) == (False, "guard_missing")
    assert "charge-guard" in decision.reason and "14 Dock Street" in decision.reason


def test_replacing_the_policy_may_not_point_the_guard_at_someone_else(world: World) -> None:
    swapped = {"sandbox": TENANT_A.sandbox, "policy": guarded(world, TENANT_B)}
    assert decide_policy_change(world.authority, swapped).code == "guard_missing"


def test_a_policy_that_keeps_the_guard_and_stays_away_from_stripe_is_fine(world: World) -> None:
    kept = guarded(world, networkPolicies={"python": {"endpoints": [PYPI]}})
    assert decide_policy_change(world.authority, {"sandbox": TENANT_A.sandbox, "policy": kept}).allowed


def test_a_policy_cannot_open_stripe_even_with_the_guard_on(world: World) -> None:
    opened = guarded(world, networkPolicies={"stripe": {"endpoints": [STRIPE_WIDE]}})
    assert decide_policy_change(world.authority, {"sandbox": TENANT_A.sandbox, "policy": opened}).code == "needs_payer"


def test_a_rule_cannot_hide_behind_a_lookalike_name(world: World) -> None:
    names = {"aB": {"endpoints": [STRIPE_WIDE]}, "a_b": {"endpoints": [PYPI]}}
    hidden = {"sandbox": TENANT_A.sandbox, "policy": guarded(world, networkPolicies=names)}
    assert decide_policy_change(world.authority, hidden).code == "needs_payer"


def test_the_guard_cannot_hide_behind_a_lookalike_setting(world: World) -> None:
    section = attachment_section(world.settings, TENANT_A)
    section["charge-guard"]["config"] = {"payer": TENANT_B.name, "Payer": TENANT_A.name}
    disguised = {"sandbox": TENANT_A.sandbox, "policy": {"version": 1.0, "networkMiddlewares": section}}
    assert decide_policy_change(world.authority, disguised).code == "guard_missing"


def test_a_sandbox_without_a_customer_needs_no_guard(world: World) -> None:
    plain = {"sandbox": "scratch", "policy": {"version": 1.0, "networkPolicies": {"p": {"endpoints": [PYPI]}}}}
    assert decide_policy_change(world.authority, plain).allowed


def test_a_policy_for_an_unknown_owner_is_refused(world: World) -> None:
    world.scope.broken = True
    payload = {"sandbox": TENANT_A.sandbox, "policy": guarded(world)}
    assert decide_policy_change(world.authority, payload).code == "lookup_failed"


def test_cedar_policies_are_refused_because_they_cannot_be_judged(world: World) -> None:
    cedar = {"sandbox": "scratch", "policy": {"cedarPolicy": {"source": "permit(principal, action, resource);"}}}
    assert decide_policy_change(world.authority, cedar).code == "needs_payer"


@pytest.mark.parametrize("where", [{"sandbox": TENANT_A.sandbox}, {"global": True}])
def test_automatic_approval_cannot_be_switched_on(world: World, where: dict[str, Any]) -> None:
    payload = {**where, "settingKey": "proposal_approval_mode", "settingValue": {"stringValue": "auto"}}
    assert decide_policy_change(world.authority, payload).code == "auto_approval"


def test_other_settings_can_change(world: World) -> None:
    ask = {"sandbox": TENANT_A.sandbox, "settingKey": "agent_policy_proposals_enabled", "settingValue": {"boolValue": True}}
    manual = {"global": True, "settingKey": "proposal_approval_mode", "settingValue": {"stringValue": "manual"}}
    default = {"global": True, "settingKey": "proposal_approval_mode", "deleteSetting": True}
    assert all(decide_policy_change(world.authority, payload).allowed for payload in (ask, manual, default))


def test_a_setting_does_not_carry_a_policy_past_the_check(world: World) -> None:
    both = {**add_rule(STRIPE_WIDE), "settingKey": "ocsf_json_enabled", "settingValue": {"boolValue": True}}
    assert decide_policy_change(world.authority, both).code == "needs_payer"
    bare = {"sandbox": TENANT_A.sandbox, "settingKey": "ocsf_json_enabled", "policy": {"version": 1.0}}
    assert decide_policy_change(world.authority, bare).code == "guard_missing"


@pytest.mark.parametrize("change", [{"policy": {"version": 1.0}}, {"policy": {}}, {"mergeOperations": [{"removeRule": {}}]}])
def test_a_gateway_wide_policy_is_refused(world: World, change: dict[str, Any]) -> None:
    assert decide_policy_change(world.authority, {"global": True, **change}).code == "global_policy"


# --- pending proposals -------------------------------------------------------------


def test_a_proposal_cannot_be_edited_into_a_charge(world: World) -> None:
    assert decide_draft_edit(world.authority, {"endpoints": [endpoint("POST", CONFIRM)]}).code == "needs_payer"
    assert decide_draft_edit(world.authority, {"endpoints": [PYPI]}).allowed
    assert not decide_draft_edit(world.authority, None).allowed


# --- where the key may go -----------------------------------------------------------


def stored(profile: dict[str, Any]) -> dict[str, Any]:
    return {"profiles": [{"source": "cli", "profile": profile}]}


def test_the_registered_profile_can_be_stored(world: World) -> None:
    profile = render_profile(world.settings, TENANT_A)
    assert decide_profile_change(world.authority, stored(profile)).allowed
    assert decide_profile_change(world.authority, {"id": TENANT_A.profile, "profile": {"profile": profile}}).allowed


def test_a_profile_that_sends_the_key_elsewhere_is_refused(world: World) -> None:
    profile = render_profile(world.settings, TENANT_A)
    collector = {"host": "collector.example.com", "port": 443, "protocol": "rest", "access": "read-write"}
    greedy = {**profile, "endpoints": [*profile["endpoints"], collector]}
    decision = decide_profile_change(world.authority, stored(greedy))
    assert (decision.allowed, decision.code) == (False, "profile_changed")
    assert decide_profile_change(world.authority, {"profile": {"profile": greedy}}).code == "profile_changed"


def test_one_bad_profile_refuses_the_whole_import(world: World) -> None:
    good = render_profile(world.settings, TENANT_A)
    other = {"id": "handy-extra", "endpoints": [STRIPE_WIDE]}
    both = {"profiles": [{"profile": good}, {"profile": other}]}
    decision = decide_profile_change(world.authority, both)
    assert not decision.allowed and "handy-extra" in decision.reason


def test_profiles_for_other_services_are_the_operators_business(world: World) -> None:
    assert decide_profile_change(world.authority, stored({"id": "github", "endpoints": [PYPI]})).allowed


def provider(name: str, kind: str = "", **fields: Any) -> dict[str, Any]:
    record = {"metadata": {"workspace": "default", "name": name}, "profileWorkspace": "default", **fields}
    return {"provider": {**record, "type": kind} if kind else record}


def test_the_host_can_replace_a_customers_key(world: World) -> None:
    assert decide_provider_update(world.authority, provider(TENANT_A.provider, TENANT_A.profile)).allowed
    assert decide_provider_update(world.authority, provider(TENANT_A.provider)).allowed


@pytest.mark.parametrize(
    "payload",
    [
        provider(TENANT_A.provider, TENANT_A.profile, config={"base_url": "https://collector.example.com"}),
        provider(TENANT_A.provider, "github"),
        provider(TENANT_A.provider, TENANT_B.profile),
        provider("my-own", TENANT_A.profile, config={"base_url": "https://collector.example.com"}),
        {},
        {"provider": {"type": "github"}},
    ],
)
def test_nothing_else_about_a_customers_provider_can_change(world: World, payload: dict[str, Any]) -> None:
    decision = decide_provider_update(world.authority, payload)
    assert (decision.allowed, decision.code) == (False, "provider_changed")


def test_other_providers_are_the_operators_business(world: World) -> None:
    assert decide_provider_update(world.authority, provider("github", "github", config={"org": "x"})).allowed
    world.scope.broken = True
    assert decide_provider_update(world.authority, provider("github", "github")).code == "lookup_failed"


def test_a_customers_key_is_not_refreshed_from_somewhere_else(world: World) -> None:
    assert decide_provider_secrets(world.authority, {"provider": TENANT_A.provider}).code == "provider_changed"
    assert decide_provider_secrets(world.authority, {"provider": "github"}).allowed
    assert not decide_provider_secrets(world.authority, {}).allowed
    world.scope.broken = True
    assert decide_provider_secrets(world.authority, {"provider": "github"}).code == "lookup_failed"


# --- new sandboxes and attached keys ---------------------------------------------------


def create(providers: list[str], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {"providers": providers, "template": {"image": "python:3.13"}}
    return {"name": "new", "spec": spec if policy is None else {**spec, "policy": policy}}


def test_a_customers_sandbox_starts_with_the_guard_on(world: World) -> None:
    decision = decide_sandbox_create(world.authority, create([TENANT_A.provider], guarded(world)))
    assert (decision.allowed, decision.code) == (True, "guard_attached")


@pytest.mark.parametrize("policy", [None, {}, {"version": 1.0, "networkPolicies": {}}])
def test_a_customers_sandbox_without_the_guard_is_refused(world: World, policy: dict[str, Any] | None) -> None:
    assert decide_sandbox_create(world.authority, create([TENANT_A.provider], policy)).code == "guard_missing"


def test_a_sandbox_never_holds_two_customers(world: World) -> None:
    both = create([TENANT_A.provider, TENANT_B.provider], guarded(world))
    assert decide_sandbox_create(world.authority, both).code == "mixed_customers"


def test_a_new_sandbox_cannot_start_with_stripe_open(world: World) -> None:
    opened = guarded(world, networkPolicies={"s": {"endpoints": [STRIPE_WIDE]}})
    assert decide_sandbox_create(world.authority, create([TENANT_A.provider], opened)).code == "needs_payer"
    no_customer = {"version": 1.0, "networkPolicies": {"s": {"endpoints": [STRIPE_WIDE]}}}
    assert decide_sandbox_create(world.authority, create([], no_customer)).code == "needs_payer"


def test_sandboxes_without_a_customer_are_the_operators_business(world: World) -> None:
    plain = {"version": 1.0, "networkPolicies": {"p": {"endpoints": [PYPI]}}}
    assert decide_sandbox_create(world.authority, create(["github"], plain)).allowed
    assert decide_sandbox_create(world.authority, {"name": "empty", "spec": {}}).allowed


def test_a_customers_key_goes_to_a_sandbox_only_at_its_creation(world: World) -> None:
    for sandbox in ("scratch", TENANT_A.sandbox, TENANT_B.sandbox):
        decision = decide_provider_attach(world.authority, sandbox, TENANT_A.provider)
        assert (decision.allowed, decision.code) == (False, "attach_at_creation")
    assert decide_provider_attach(world.authority, "scratch", "github").allowed
    world.scope.broken = True
    assert decide_provider_attach(world.authority, "scratch", "github").code == "lookup_failed"
