"""Which proposals become policy: what the interceptor says about approving."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.decisions import decide_approval, decide_approve_all
from countersign.passkeys import SoftwarePasskey, binding_for_origin
from countersign.signing import Envelope, payer_key_from_jwk

from .factories import (
    CARD_B,
    ENFORCE,
    OTHER_PAYMENT_ID,
    PAYMENT_ID,
    TENANT_A,
    TENANT_B,
    endpoint,
    make_charge,
)
from .worlds import CHUNK, NOW, OPENCLAW_SANDBOX, TOKEN, World

pytestmark = pytest.mark.unit

PYPI = {"host": "pypi.org", "port": 443, "protocol": "rest", "enforcement": ENFORCE,
        "rules": [{"allow": {"method": "GET", "path": "/**"}}]}  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_a_charge_nobody_signed_stays_closed_and_says_what_it_is(world: World) -> None:
    world.propose(make_charge())
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "not_signed")
    assert "customer has not signed" in decision.reason
    assert "14 Dock Street" in decision.reason and "USD 385.00" in decision.reason


def test_a_signed_charge_opens(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    decision = world.approve()
    assert (decision.allowed, decision.code) == (True, "payer_signed")
    assert "USD 385.00" in decision.reason and "phone of 14 Dock Street" in decision.reason


def passkey_decision(world: World, **overrides: Any) -> Any:
    """The customer signs on an iPhone with Face ID; returns what the gateway makes of it."""
    passkey = SoftwarePasskey.generate(
        binding_for_origin("https://pay.blueheron.example", credential_id="Y3JlZA")
    )
    key = payer_key_from_jwk(
        passkey.public_jwk(), label="customer's iPhone", enrolled_at="t", passkey=passkey.binding
    )
    world.keys.enroll(TENANT_A.name, key)
    charge = make_charge()
    world.propose(charge)
    statement = world.statement(charge)
    assertion = passkey.assert_statement(statement, **overrides)
    world.signatures.put(PAYMENT_ID, Envelope.from_assertion(key.key_id, statement, assertion))
    return world.approve()


def test_a_charge_signed_with_a_passkey_opens_and_says_so(world: World) -> None:
    decision = passkey_decision(world)
    assert (decision.allowed, decision.code) == (True, "payer_signed")
    assert "customer's iPhone" in decision.reason and "pay.blueheron.example" in decision.reason


def test_a_passkey_signature_from_a_lookalike_site_is_refused(world: World) -> None:
    decision = passkey_decision(world, origin="https://pay.blueheron.example.evil.test")
    assert (decision.allowed, decision.code) == (False, "bad_signature")
    assert "another site" in decision.reason


def test_a_passkey_that_checked_nobody_is_refused(world: World) -> None:
    decision = passkey_decision(world, flags=0x01)
    assert (decision.allowed, decision.code) == (False, "bad_signature")
    assert "fingerprint, face or PIN" in decision.reason


def test_a_removed_device_no_longer_opens_anything(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    assert world.approve().allowed
    world.keys.remove(TENANT_A.name, world.phone_a.key_id())
    assert world.approve().code == "unknown_key"


def test_a_signature_for_another_proposal_is_refused(world: World) -> None:
    charge = make_charge()
    world.propose(charge, chunk_id="chunk-2")
    world.sign(charge, chunk_id=CHUNK)
    assert world.approve(chunk_id="chunk-2").code == "wrong_proposal"


def test_a_proposal_that_changed_after_signing_is_refused(world: World) -> None:
    # The gateway gives an edited proposal a new review token.
    charge = make_charge()
    world.propose(charge)
    world.sign(charge, review_token="older-token")
    assert world.approve(review_token=TOKEN).code == "wrong_proposal"


def test_a_signature_filed_under_another_payment_is_refused(world: World) -> None:
    signed, pump = make_charge(), make_charge(payment_id=OTHER_PAYMENT_ID)
    world.sign(signed)
    envelope = world.signatures.get(PAYMENT_ID)
    assert envelope is not None
    world.propose(pump)
    world.signatures.put(OTHER_PAYMENT_ID, envelope)
    assert world.approve().code == "wrong_charge"


def test_a_draft_that_changed_at_stripe_after_signing_is_refused(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    world.draft(make_charge(description="Something else entirely"))
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "charge_changed")


@pytest.mark.parametrize(("status", "code"), [("succeeded", "already_charged"), ("canceled", "canceled")])
def test_a_signed_charge_that_is_over_does_not_open_again(world: World, status: str, code: str) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    world.draft(charge, status=status)
    assert world.approve().code == code


def test_a_signed_charge_waits_while_stripe_cannot_be_read(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    world.payments.down = True
    assert world.approve().code == "stripe_unreachable"


def test_a_charge_nobody_signed_is_refused_when_stripe_cannot_be_read_either(world: World) -> None:
    world.propose(make_charge())
    world.payments.down = True
    decision = world.approve()
    assert not decision.allowed and "customer has not signed" in decision.reason


def test_another_customers_phone_cannot_sign(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge, world.phone_b)
    assert world.approve().code == "unknown_key"


def test_a_charge_on_another_customers_card_never_opens(world: World) -> None:
    # The agent of 14 Dock Street names a payment on the card of 3 Ferry Lane.
    charge = make_charge(card=CARD_B)
    world.propose(charge)
    assert world.approve().code == "unknown_payment"
    world.sign(charge, world.phone_b, tenant=TENANT_B)
    assert world.approve().code == "wrong_charge"


def test_an_expired_signature_is_refused(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge, ttl=60)
    world.now = NOW + timedelta(seconds=61)
    assert world.approve().code == "expired"


def test_a_tampered_signature_is_refused(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    envelope = world.signatures.get(PAYMENT_ID)
    assert envelope is not None
    flipped = bytes([envelope.signature[0] ^ 1]) + envelope.signature[1:]
    world.signatures.put(PAYMENT_ID, dataclasses.replace(envelope, signature=flipped))
    assert world.approve().code == "bad_signature"


def test_what_cannot_be_looked_up_is_refused(world: World) -> None:
    assert world.approve(chunk_id="never-proposed").code == "unknown_chunk"
    world.propose(make_charge())
    world.scope.broken = True
    assert world.approve().code == "lookup_failed"
    world.chunks.broken = True
    assert world.approve().code == "lookup_failed"


def test_a_damaged_signature_file_refuses(world: World) -> None:
    world.propose(make_charge())
    (world.state / "signatures").mkdir(exist_ok=True)
    (world.state / "signatures" / f"{PAYMENT_ID}.json").write_text("{broken")
    assert world.approve().code == "storage_error"


def test_a_wildcard_is_refused_even_with_a_signature_on_file(world: World) -> None:
    charge = make_charge()
    rule = world.propose(charge)
    rule["endpoints"][0]["rules"][0]["allow"]["path"] = "/v1/payment_intents/*/confirm"
    world.sign(charge)
    decision = world.approve()
    assert decision.code == "not_signable" and "wildcards" in decision.reason


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1/refunds"), ("POST", f"/v1/payment_intents/{PAYMENT_ID}"), ("GET", "/v1/customers")],
)
def test_nothing_else_at_stripe_can_be_opened(world: World, method: str, path: str) -> None:
    rule = {"name": "x", "endpoints": [endpoint(method, path)], "binaries": [{"path": "/usr/bin/bash"}]}
    world.chunks.rules[(TENANT_A.sandbox, CHUNK)] = rule
    assert world.approve().code == "not_signable"


def test_other_destinations_are_left_to_the_operator(world: World) -> None:
    world.chunks.rules[("scratch", CHUNK)] = {"endpoints": [PYPI], "binaries": [{"path": "/usr/bin/pip"}]}
    world.scope.broken = True  # not even needed for this
    decision = world.approve(sandbox="scratch")
    assert (decision.allowed, decision.code) == (True, "outside_scope")


def test_the_credential_decides_the_customer_not_the_sandbox_name(world: World) -> None:
    # OpenClaw names its own sandboxes; this one holds the provider of 14 Dock Street.
    charge = make_charge()
    world.propose(charge, sandbox=OPENCLAW_SANDBOX)
    assert world.approve(sandbox=OPENCLAW_SANDBOX).code == "not_signed"
    world.sign(charge, sandbox=OPENCLAW_SANDBOX)
    assert world.approve(sandbox=OPENCLAW_SANDBOX).code == "payer_signed"


def test_a_signature_is_bound_to_one_sandbox(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    world.propose(charge, sandbox=OPENCLAW_SANDBOX)
    world.sign(charge)
    assert world.approve().allowed
    assert world.approve(sandbox=OPENCLAW_SANDBOX).code == "wrong_proposal"


def test_a_sandbox_without_a_customer_gets_no_charge_route(world: World) -> None:
    charge = make_charge()
    world.propose(charge, sandbox="scratch")
    world.sign(charge, sandbox="scratch")
    assert world.approve(sandbox="scratch").code == "no_customer"


def test_a_sandbox_with_two_customers_is_refused(world: World) -> None:
    world.scope.sandboxes["mixed"] = (TENANT_A, TENANT_B)
    world.propose(make_charge(), sandbox="mixed")
    assert world.approve(sandbox="mixed").code == "mixed_customers"


def test_approving_everything_needs_every_charge_signed(world: World) -> None:
    first, second = make_charge(), make_charge(payment_id=OTHER_PAYMENT_ID)
    world.propose(first, chunk_id="c1")
    world.propose(second, chunk_id="c2")
    world.sign(first, chunk_id="c1")
    approvals = [("c1", TOKEN), ("c2", TOKEN)]
    decision = decide_approve_all(world.authority, TENANT_A.sandbox, approvals, decide_approval)
    assert not decision.allowed and "c2" in decision.reason and "c1:" not in decision.reason
    world.sign(second, chunk_id="c2")
    assert decide_approve_all(world.authority, TENANT_A.sandbox, approvals, decide_approval).allowed


def test_approving_everything_without_a_list_is_refused(world: World) -> None:
    assert decide_approve_all(world.authority, TENANT_A.sandbox, [], decide_approval).code == "no_chunk_list"
