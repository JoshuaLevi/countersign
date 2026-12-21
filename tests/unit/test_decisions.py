"""What the gateway interceptor allows and refuses."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.decisions import Authority, decide_approval, decide_approve_all
from countersign.passkeys import SoftwarePasskey, binding_for_origin
from countersign.policy_decisions import (
    decide_draft_edit,
    decide_policy_change,
    decide_profile_change,
    decide_provider_attach,
    decide_sandbox_create,
)
from countersign.routes import order_route_from_rule
from countersign.scope import ScopeError
from countersign.signing import Envelope, SoftwareSigner, payer_key_from_jwk
from countersign.statements import build_statement
from countersign.storage import PayerKeyStore, SignatureStore

from .factories import (
    AGENT_BINARIES,
    SUPPLIER,
    TENANT_A,
    TENANT_B,
    make_order,
    make_settings,
    order_rule,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
CHUNK = "2d4c4039-c9ab-433c-828f-fb58b72d925e"
TOKEN = "review-token-1"
USER = {"kind": "user", "subject": "openshell-client", "roles": "openshell-user"}
SANDBOX_BOOT = {"kind": "sandbox", "source": "bootstrap_jwt", "sandbox_id": "abc"}
ENFORCE = "NETWORK_ENFORCEMENT_MODE_ENFORCE"
OPENCLAW_SANDBOX = "oc-18fuzgm65eke4gml"


class FakeChunks:
    def __init__(self) -> None:
        self.rules: dict[tuple[str, str], dict[str, Any]] = {}

    def rule_for(self, sandbox: str, chunk_id: str) -> dict[str, Any] | None:
        return self.rules.get((sandbox, chunk_id))


class FakeScope:
    """Which customer's supplier credential each sandbox and provider holds."""

    def __init__(self) -> None:
        self.sandboxes: dict[str, tuple[Any, ...]] = {
            "job-a": (TENANT_A,),
            "job-b": (TENANT_B,),
            OPENCLAW_SANDBOX: (TENANT_A,),
        }
        self.providers = {TENANT_A.provider: TENANT_A, TENANT_B.provider: TENANT_B}
        self.broken = False

    def customers_of_sandbox(self, sandbox: str) -> tuple[Any, ...]:
        if self.broken:
            raise ScopeError("gateway unreachable")
        return self.sandboxes.get(sandbox, ())

    def customers_of_providers(self, providers: Any) -> tuple[Any, ...]:
        if self.broken:
            raise ScopeError("gateway unreachable")
        return tuple(self.providers[name] for name in providers if name in self.providers)


class World:
    """One gateway with two customers and their phones."""

    def __init__(self, tmp_path: Path) -> None:
        self.now = NOW
        self.chunks = FakeChunks()
        self.scope = FakeScope()
        self.keys = PayerKeyStore(tmp_path / "payers")
        self.signatures = SignatureStore(tmp_path / "signatures")
        self.phone_a = SoftwareSigner.generate()
        self.phone_b = SoftwareSigner.generate()
        for tenant, phone in ((TENANT_A, self.phone_a), (TENANT_B, self.phone_b)):
            key = payer_key_from_jwk(phone.public_jwk(), label=f"phone of {tenant.name}", enrolled_at="t")
            self.keys.enroll(tenant.name, key)
        self.authority = Authority(
            settings=make_settings(tmp_path),
            keys=self.keys,
            signatures=self.signatures,
            chunks=self.chunks,
            scope=self.scope,
            clock=lambda: self.now,
        )

    def propose(self, order: Any, chunk_id: str = CHUNK, sandbox: str = "job-a") -> dict[str, Any]:
        rule = order_rule(order)
        self.chunks.rules[(sandbox, chunk_id)] = rule
        return rule

    def sign(self, order: Any, phone: SoftwareSigner, *, chunk_id: str = CHUNK,
             review_token: str = TOKEN, tenant: Any = TENANT_A, ttl: int = 600,
             sandbox: str = "job-a") -> None:
        route = order_route_from_rule(order_rule(order), tenant, AGENT_BINARIES)
        statement = build_statement(tenant=tenant, sandbox=sandbox, chunk_id=chunk_id,
                                    review_token=review_token, route=route, order=order,
                                    now=NOW, ttl_seconds=ttl)
        self.signatures.put(chunk_id, phone.sign(statement.to_bytes()))

    def approve(self, sandbox: str = "job-a", chunk_id: str = CHUNK, review_token: str = TOKEN):
        return decide_approval(self.authority, sandbox, chunk_id, review_token)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# --- approving a proposal --------------------------------------------------


def test_unsigned_order_route_is_refused(world: World) -> None:
    world.propose(make_order())
    decision = world.approve()
    assert not decision.allowed and decision.code == "unsigned"
    assert "has not signed" in decision.reason and "Job 1001" in decision.reason


def test_signed_order_route_is_allowed(world: World) -> None:
    order = make_order()
    world.propose(order)
    world.sign(order, world.phone_a)
    decision = world.approve()
    assert decision.allowed and decision.code == "payer_signed"
    assert "USD 84.50" in decision.reason and "phone of customer-a" in decision.reason


def passkey_world(world: World, **overrides: Any) -> Any:
    """Customer A also has a passkey; returns the gateway's decision on an order signed with it."""
    origin = "https://pay.harbor-garage.example"
    passkey = SoftwarePasskey.generate(binding_for_origin(origin, credential_id="Y3JlZA"))
    key = payer_key_from_jwk(
        passkey.public_jwk(), label="customer's iPhone", enrolled_at="t", passkey=passkey.binding
    )
    world.keys.enroll(TENANT_A.name, key)
    order = make_order()
    route = order_route_from_rule(world.propose(order), TENANT_A, AGENT_BINARIES)
    statement = build_statement(tenant=TENANT_A, sandbox="job-a", chunk_id=CHUNK, review_token=TOKEN,
                                route=route, order=order, now=NOW, ttl_seconds=600).to_bytes()
    assertion = passkey.assert_statement(statement, **overrides)
    world.signatures.put(CHUNK, Envelope.from_assertion(key.key_id, statement, assertion))
    return world.approve()


def test_an_order_signed_with_a_passkey_is_allowed_and_says_so(world: World) -> None:
    decision = passkey_world(world)
    assert decision.allowed and decision.code == "payer_signed"
    assert "customer's iPhone" in decision.reason
    assert "passkey" in decision.reason and "pay.harbor-garage.example" in decision.reason


def test_a_passkey_signature_from_a_lookalike_site_is_refused_at_the_gateway(world: World) -> None:
    decision = passkey_world(world, origin="https://pay.harbor-garage.example.evil.test")
    assert not decision.allowed and decision.code == "bad_signature"
    assert "another site" in decision.reason


def test_a_passkey_that_checked_nobody_is_refused_at_the_gateway(world: World) -> None:
    decision = passkey_world(world, flags=0x01)
    assert not decision.allowed and decision.code == "bad_signature"
    assert "fingerprint, face or PIN" in decision.reason


def test_a_removed_device_no_longer_opens_anything(world: World) -> None:
    # A lost phone: the shop takes it off file, and its signature stops counting at once.
    order = make_order()
    world.propose(order)
    world.sign(order, world.phone_a)
    assert world.approve().allowed
    world.keys.remove(TENANT_A.name, world.phone_a.key_id())
    decision = world.approve()
    assert not decision.allowed and decision.code == "unknown_key"


def test_signature_for_another_proposal_is_refused(world: World) -> None:
    order = make_order()
    world.propose(order, chunk_id="chunk-2")
    world.sign(order, world.phone_a, chunk_id=CHUNK)
    # The envelope is filed under the wrong chunk on purpose.
    envelope = world.signatures.get(CHUNK)
    assert envelope is not None
    world.signatures.put("chunk-2", envelope)
    decision = world.approve(chunk_id="chunk-2")
    assert not decision.allowed and decision.code == "wrong_proposal"


def test_signature_for_a_different_review_token_is_refused(world: World) -> None:
    order = make_order()
    world.propose(order)
    world.sign(order, world.phone_a, review_token="older-token")
    decision = world.approve(review_token=TOKEN)
    assert not decision.allowed and decision.code == "wrong_proposal"


def test_signature_does_not_cover_a_changed_order(world: World) -> None:
    # The payer signed one brake pad set; the pending proposal is for forty.
    world.propose(make_order(quantity=40))
    world.sign(make_order(quantity=1), world.phone_a)
    decision = world.approve()
    assert not decision.allowed and decision.code == "wrong_proposal"


def test_another_customers_phone_cannot_sign(world: World) -> None:
    order = make_order()
    world.propose(order)
    world.sign(order, world.phone_b)
    decision = world.approve()
    assert not decision.allowed and decision.code == "unknown_key"


def test_expired_signature_is_refused(world: World) -> None:
    order = make_order()
    world.propose(order)
    world.sign(order, world.phone_a, ttl=60)
    world.now = NOW + timedelta(seconds=61)
    decision = world.approve()
    assert not decision.allowed and decision.code == "expired"


def test_tampered_signature_is_refused(world: World) -> None:
    order = make_order()
    world.propose(order)
    world.sign(order, world.phone_a)
    envelope = world.signatures.get(CHUNK)
    assert envelope is not None
    flipped = bytes([envelope.signature[0] ^ 1]) + envelope.signature[1:]
    world.signatures.put(CHUNK, dataclasses.replace(envelope, signature=flipped))
    decision = world.approve()
    assert not decision.allowed and decision.code == "bad_signature"


def test_unknown_chunk_fails_closed(world: World) -> None:
    decision = world.approve(chunk_id="never-proposed")
    assert not decision.allowed and decision.code == "unknown_chunk"


def test_corrupt_signature_file_fails_closed(world: World, tmp_path: Path) -> None:
    world.propose(make_order())
    (tmp_path / "signatures").mkdir(exist_ok=True)
    (tmp_path / "signatures" / f"{CHUNK}.json").write_text("{broken")
    decision = world.approve()
    assert not decision.allowed and decision.code == "storage_error"


def test_wildcard_order_route_is_refused_even_when_signed(world: World) -> None:
    order = make_order()
    rule = world.propose(order)
    rule["endpoints"][0]["rules"][0]["allow"]["path"] = "/accounts/acct-a/orders/*"
    world.sign(order, world.phone_a)
    decision = world.approve()
    assert not decision.allowed and decision.code == "not_signable"
    assert "wildcards" in decision.reason


def test_rule_for_another_host_is_left_to_the_operator(world: World) -> None:
    world.chunks.rules[("job-a", CHUNK)] = {
        "endpoints": [{"host": "api.github.com", "port": 443, "protocol": "rest",
                       "enforcement": ENFORCE, "rules": [{"allow": {"method": "POST", "path": "/**"}}]}],
        "binaries": [{"path": "/usr/bin/git"}],
    }
    decision = world.approve()
    assert decision.allowed and decision.code == "outside_scope"


def test_extra_supplier_reads_need_no_signature(world: World) -> None:
    world.chunks.rules[("job-a", CHUNK)] = {
        "endpoints": [{"host": SUPPLIER.host, "port": SUPPLIER.port, "protocol": "rest",
                       "enforcement": ENFORCE,
                       "rules": [{"allow": {"method": "GET", "path": "/catalogue/parts/*"}}]}],
        "binaries": [{"path": "/usr/bin/bash"}],
    }
    decision = world.approve()
    assert decision.allowed and decision.code == "within_baseline"


def test_the_credential_decides_the_customer_not_the_sandbox_name(world: World) -> None:
    # A sandbox the agent framework named itself, holding customer A's credential.
    order = make_order()
    world.propose(order, sandbox=OPENCLAW_SANDBOX)
    assert world.approve(sandbox=OPENCLAW_SANDBOX).code == "unsigned"
    world.sign(order, world.phone_a, sandbox=OPENCLAW_SANDBOX)
    assert world.approve(sandbox=OPENCLAW_SANDBOX).code == "payer_signed"


def test_signature_is_bound_to_one_sandbox(world: World) -> None:
    order = make_order()
    world.propose(order, sandbox="job-a")
    world.propose(order, sandbox=OPENCLAW_SANDBOX)
    world.sign(order, world.phone_a, sandbox="job-a")
    assert world.approve(sandbox="job-a").allowed
    assert world.approve(sandbox=OPENCLAW_SANDBOX).code == "wrong_proposal"


def test_sandbox_without_a_customer_credential_cannot_get_an_order_route(world: World) -> None:
    order = make_order()
    world.propose(order, sandbox="scratch")
    world.sign(order, world.phone_a, sandbox="scratch")
    decision = world.approve(sandbox="scratch")
    assert not decision.allowed and decision.code == "no_customer"


def test_sandbox_holding_two_customers_credentials_is_refused(world: World) -> None:
    world.scope.sandboxes["mixed"] = (TENANT_A, TENANT_B)
    world.propose(make_order(), sandbox="mixed")
    decision = world.approve(sandbox="mixed")
    assert not decision.allowed and decision.code == "mixed_customers"


def test_failed_customer_lookup_fails_closed(world: World) -> None:
    world.propose(make_order())
    world.scope.broken = True
    decision = world.approve()
    assert not decision.allowed and decision.code == "lookup_failed"


def test_rules_for_other_hosts_need_no_customer_lookup(world: World) -> None:
    world.chunks.rules[("scratch", CHUNK)] = {
        "endpoints": [{"host": "pypi.org", "port": 443, "protocol": "rest", "enforcement": ENFORCE,
                       "rules": [{"allow": {"method": "GET", "path": "/**"}}]}]}
    world.scope.broken = True
    assert world.approve(sandbox="scratch").code == "outside_scope"


def test_approve_all_needs_every_chunk_signed(world: World) -> None:
    first, second = make_order(), make_order(quote_id="q_000002")
    world.propose(first, chunk_id="c1")
    world.propose(second, chunk_id="c2")
    world.sign(first, world.phone_a, chunk_id="c1")
    approvals = [("c1", TOKEN), ("c2", TOKEN)]
    decision = decide_approve_all(world.authority, "job-a", approvals)
    assert not decision.allowed and "c2" in decision.reason and "c1" not in decision.reason
    world.sign(second, world.phone_a, chunk_id="c2")
    assert decide_approve_all(world.authority, "job-a", approvals).allowed


def test_approve_all_without_an_explicit_list_is_refused(world: World) -> None:
    decision = decide_approve_all(world.authority, "job-a", [])
    assert not decision.allowed and decision.code == "no_chunk_list"


# --- direct policy changes by the operator ---------------------------------


def supplier_endpoint(method: str, path: str) -> dict[str, Any]:
    return {"host": SUPPLIER.host, "port": SUPPLIER.port, "protocol": "rest", "enforcement": ENFORCE,
            "rules": [{"allow": {"method": method, "path": path}}]}


def add_rule(endpoint: dict[str, Any]) -> dict[str, Any]:
    return {"sandbox": "job-a", "mergeOperations": [
        {"addRule": {"ruleName": "x", "rule": {"endpoints": [endpoint], "binaries": [{"path": "/usr/bin/bash"}]}}}]}


def test_operator_cannot_add_an_order_route_directly(world: World) -> None:
    payload = add_rule(supplier_endpoint("POST", "/accounts/acct-a/orders/*"))
    decision = decide_policy_change(world.authority, payload, USER)
    assert not decision.allowed and decision.code == "needs_payer"
    assert "signature" in decision.reason


def test_operator_can_still_manage_other_hosts(world: World) -> None:
    payload = add_rule({"host": "pypi.org", "port": 443, "protocol": "rest", "enforcement": ENFORCE,
                        "access": "NETWORK_ACCESS_PRESET_READ_ONLY"})
    assert decide_policy_change(world.authority, payload, USER).allowed


def test_removing_rules_is_always_allowed(world: World) -> None:
    payload = {"sandbox": "job-a", "mergeOperations": [{"removeRule": {"ruleName": "order_x"}}]}
    assert decide_policy_change(world.authority, payload, USER).allowed


def test_add_allow_rules_on_the_supplier_is_judged(world: World) -> None:
    def payload(method: str, path: str, host: str = SUPPLIER.host) -> dict[str, Any]:
        return {"sandbox": "job-a", "mergeOperations": [{"addAllowRules": {
            "target": {"ruleName": "supplier", "host": host, "ports": [18990.0]},
            "rules": [{"allow": {"method": method, "path": path}}]}}]}

    assert not decide_policy_change(world.authority, payload("POST", "/accounts/acct-a/orders/**"), USER).allowed
    assert decide_policy_change(world.authority, payload("GET", "/catalogue/parts/*"), USER).allowed
    assert decide_policy_change(world.authority, payload("POST", "/x", host="api.github.com"), USER).allowed
    assert not decide_policy_change(world.authority, payload("POST", "/x", host=""), USER).allowed


def test_unknown_merge_operations_fail_closed(world: World) -> None:
    payload = {"sandbox": "job-a", "mergeOperations": [{"addSomethingNew": {}}]}
    assert not decide_policy_change(world.authority, payload, USER).allowed


def test_full_policy_replacement_is_judged_against_the_baseline(world: World) -> None:
    baseline = {"sandbox": "job-a", "policy": {"networkPolicies": {
        "supplier": {"endpoints": [supplier_endpoint("POST", "/accounts/acct-a/quotes")]}}}}
    wide = {"sandbox": "job-a", "policy": {"networkPolicies": {
        "supplier": {"endpoints": [supplier_endpoint("POST", "/**")]}}}}
    assert decide_policy_change(world.authority, baseline, USER).allowed
    assert decide_policy_change(world.authority, baseline, SANDBOX_BOOT).allowed
    assert not decide_policy_change(world.authority, wide, USER).allowed
    assert not decide_policy_change(world.authority, wide, SANDBOX_BOOT).allowed


@pytest.mark.parametrize("scope", [{"sandbox": "job-a"}, {"global": True}])
def test_automatic_approval_cannot_be_switched_on(world: World, scope: dict[str, Any]) -> None:
    payload = {**scope, "settingKey": "proposal_approval_mode", "settingValue": {"stringValue": "auto"}}
    decision = decide_policy_change(world.authority, payload, USER)
    assert not decision.allowed and decision.code == "auto_approval"


def test_other_settings_can_be_changed(world: World) -> None:
    payload = {"sandbox": "job-a", "settingKey": "agent_policy_proposals_enabled",
               "settingValue": {"boolValue": True}}
    assert decide_policy_change(world.authority, payload, USER).allowed
    manual = {"sandbox": "job-a", "settingKey": "proposal_approval_mode",
              "settingValue": {"stringValue": "manual"}}
    assert decide_policy_change(world.authority, manual, USER).allowed


def test_gateway_wide_policy_is_refused(world: World) -> None:
    payload = {"global": True, "policy": {"networkPolicies": {}}}
    decision = decide_policy_change(world.authority, payload, USER)
    assert not decision.allowed and decision.code == "global_policy"


def test_no_sandbox_on_the_gateway_can_get_an_order_route_directly(world: World) -> None:
    for sandbox in ("scratch", OPENCLAW_SANDBOX, "job-b"):
        payload = {"sandbox": sandbox, "mergeOperations": [
            {"addRule": {"rule": {"endpoints": [supplier_endpoint("POST", "/accounts/acct-a/orders/**")]}}}]}
        decision = decide_policy_change(world.authority, payload, USER)
        assert not decision.allowed and decision.code == "needs_payer", sandbox


def test_another_customers_account_is_outside_the_baseline(world: World) -> None:
    payload = add_rule(supplier_endpoint("POST", "/accounts/acct-b/quotes"))
    assert not decide_policy_change(world.authority, payload, USER).allowed


def test_changes_for_other_hosts_need_no_customer_lookup(world: World) -> None:
    world.scope.broken = True
    payload = {"sandbox": "scratch", "mergeOperations": [{"addRule": {"rule": {"endpoints": [
        {"host": "pypi.org", "port": 443, "protocol": "rest", "enforcement": ENFORCE,
         "access": "NETWORK_ACCESS_PRESET_READ_ONLY"}]}}}]}
    decision = decide_policy_change(world.authority, payload, USER)
    assert decision.allowed and decision.code == "outside_scope"
    supplier = add_rule(supplier_endpoint("GET", "/catalogue/**"))
    assert decide_policy_change(world.authority, supplier, USER).code == "lookup_failed"


def test_cedar_policy_is_refused_because_it_cannot_be_judged(world: World) -> None:
    for sandbox in ("job-a", "scratch"):
        payload = {"sandbox": sandbox, "policy": {"cedarPolicy": "permit(principal, action, resource);"}}
        assert not decide_policy_change(world.authority, payload, USER).allowed


# --- editing a pending proposal, changing provider profiles ----------------


def test_editing_a_proposal_into_an_order_route_is_refused(world: World) -> None:
    wide = {"endpoints": [supplier_endpoint("POST", "/accounts/acct-a/orders/**")]}
    assert not decide_draft_edit(world.authority, "job-a", wide).allowed
    harmless = {"endpoints": [supplier_endpoint("GET", "/catalogue/**")]}
    assert decide_draft_edit(world.authority, "job-a", harmless).allowed


def profile(method: str, path: str, profile_id: str = "parts-supplier-acct-a") -> dict[str, Any]:
    return {"profiles": [{"profile": {"id": profile_id, "endpoints": [supplier_endpoint(method, path)]}}]}


def test_provider_profile_cannot_smuggle_in_order_routes(world: World) -> None:
    assert decide_profile_change(world.authority, profile("POST", "/accounts/acct-a/quotes")).allowed
    decision = decide_profile_change(world.authority, profile("POST", "/accounts/acct-a/orders/*"))
    assert not decision.allowed and decision.code == "needs_payer"
    other_account = decide_profile_change(world.authority, profile("POST", "/accounts/acct-b/quotes"))
    assert not other_account.allowed


def test_only_registered_customer_profiles_may_reach_the_supplier(world: World) -> None:
    decision = decide_profile_change(
        world.authority, profile("GET", "/catalogue/**", profile_id="handy-extra-profile")
    )
    assert not decision.allowed and decision.code == "unregistered_profile"
    unrelated = {"profiles": [{"profile": {"id": "github", "endpoints": [
        {"host": "api.github.com", "port": 443, "protocol": "rest", "access": "full"}]}}]}
    assert decide_profile_change(world.authority, unrelated).allowed


# --- creating sandboxes, attaching credentials ------------------------------


def create(providers: list[str], endpoint: dict[str, Any] | None = None) -> dict[str, Any]:
    policy = {"networkPolicies": {"x": {"endpoints": [endpoint]}}} if endpoint else {}
    return {"name": "new-sandbox", "spec": {"providers": providers, "policy": policy}}


def test_sandbox_created_with_a_customer_credential_starts_inside_the_baseline(world: World) -> None:
    assert decide_sandbox_create(world.authority, create(["supplier-acct-a"])).allowed
    quotes = create(["supplier-acct-a"], supplier_endpoint("POST", "/accounts/acct-a/quotes"))
    assert decide_sandbox_create(world.authority, quotes).allowed
    orders = create(["supplier-acct-a"], supplier_endpoint("POST", "/accounts/acct-a/orders/**"))
    decision = decide_sandbox_create(world.authority, orders)
    assert not decision.allowed and decision.code == "needs_payer"


def test_sandbox_cannot_be_created_with_two_customers_credentials(world: World) -> None:
    decision = decide_sandbox_create(world.authority, create(["supplier-acct-a", "supplier-acct-b"]))
    assert not decision.allowed and decision.code == "mixed_customers"


def test_sandbox_without_customer_credentials_is_the_operators_business(world: World) -> None:
    other = create(["github"], {"host": "api.github.com", "port": 443, "protocol": "rest", "access": "full"})
    assert decide_sandbox_create(world.authority, other).allowed
    sneaky = create([], supplier_endpoint("POST", "/accounts/acct-a/orders/**"))
    assert not decide_sandbox_create(world.authority, sneaky).allowed


def test_second_customers_credential_cannot_be_attached(world: World) -> None:
    refused = decide_provider_attach(world.authority, "job-a", "supplier-acct-b")
    assert not refused.allowed and refused.code == "mixed_customers"
    assert decide_provider_attach(world.authority, "job-a", "supplier-acct-a").allowed
    assert decide_provider_attach(world.authority, "job-a", "github").allowed
    assert decide_provider_attach(world.authority, "scratch", "supplier-acct-b").allowed
    world.scope.broken = True
    assert not decide_provider_attach(world.authority, "job-a", "supplier-acct-b").allowed
    update = {"profile": {"profile": {"id": "p", "endpoints": [supplier_endpoint("*", "/**")]}}}
    assert not decide_profile_change(world.authority, update).allowed
    unrelated = {"profiles": [{"profile": {"id": "github", "endpoints": [
        {"host": "api.github.com", "port": 443, "protocol": "rest", "access": "NETWORK_ACCESS_PRESET_FULL"}]}}]}
    assert decide_profile_change(world.authority, unrelated).allowed
