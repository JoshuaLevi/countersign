"""A service other than Stripe: a request opens only after its owner signed exactly that request."""

from __future__ import annotations

import copy
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.attachment import attachment_section
from countersign.interceptor.dispatch import evaluate
from countersign.profiles import credential_env, profile_problem, render_profile
from countersign.service import Service

from .service_world import (
    ADA,
    HOST,
    LOGIN,
    ME,
    OLD,
    SAYS,
    SERVICE,
    ServiceWorld,
    request_rule,
    service_settings,
)
from .test_decisions import PYPI
from .worlds import CHUNK, TOKEN

pytestmark = pytest.mark.unit


@pytest.fixture
def world(tmp_path: Path) -> ServiceWorld:
    return ServiceWorld(tmp_path)


def decide(world: ServiceWorld, method: str, payload: dict[str, Any]) -> Any:
    return evaluate(world.authority, method, "validate", payload)


def test_a_request_nobody_signed_stays_closed_and_says_what_it_does(world: ServiceWorld) -> None:
    world.propose()
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "not_signed")
    assert "Me has not signed" in decision.reason
    assert "Delete the branch feature/login of ada/shop" in decision.reason


def test_a_signed_request_opens(world: ServiceWorld) -> None:
    world.propose()
    world.sign()
    decision = world.approve()
    assert (decision.allowed, decision.code) == (True, "signed")
    assert "phone of Me" in decision.reason and "Delete the branch feature/login of ada/shop" in decision.reason


def test_the_yes_of_somebody_else_does_not_count(world: ServiceWorld) -> None:
    world.propose()
    world.sign(phone=world.adas_phone)
    assert world.approve().code == "unknown_key"
    hers = world.statement(tenant=ADA, sandbox=ME.sandbox)
    world.signatures.put(world.statement().about, world.adas_phone.sign(hers.to_bytes()))
    assert world.approve().code == "wrong_request"


def test_a_yes_to_another_request_does_not_count(world: ServiceWorld) -> None:
    signed = world.sign(OLD)
    world.propose(LOGIN)
    envelope = world.signatures.get(signed.about)
    assert envelope is not None
    world.signatures.put(world.statement(LOGIN).about, envelope)
    assert world.approve().code == "wrong_request"


@pytest.mark.parametrize("other", [{"chunk_id": "chunk-2"}, {"review_token": "older"}, {"sandbox": ADA.sandbox}])
def test_a_yes_to_another_proposal_does_not_count(world: ServiceWorld, other: dict[str, str]) -> None:
    world.propose()
    world.sign(**other)
    assert world.approve().code == "wrong_proposal"


def test_a_yes_works_once(world: ServiceWorld) -> None:
    world.propose()
    statement = world.sign()
    assert world.approve().allowed
    assert world.used.use(statement.to_bytes()) and not world.used.use(statement.to_bytes())
    assert world.approve().code == "already_used"


def test_a_yes_does_not_last(world: ServiceWorld) -> None:
    world.propose()
    world.sign()
    world.now += timedelta(seconds=601)
    assert world.approve().code == "expired"


def test_a_removed_device_no_longer_opens_anything(world: ServiceWorld) -> None:
    world.propose()
    world.sign()
    world.keys.remove(ME.name, world.phone.key_id())
    assert world.approve().code == "unknown_key"


def test_the_words_that_were_signed_are_the_words_in_the_settings(tmp_path: Path) -> None:
    signer = ServiceWorld(tmp_path)
    signer.sign()
    softer = {"DELETE /repos/*/*/git/refs/heads/**": "Tidy up {3} of {1}/{2}"}
    changed = Service.from_dict({**as_written(), "needs_a_yes": softer})
    world = ServiceWorld(tmp_path / "again", service=changed)
    world.keys, world.signatures = signer.keys, signer.signatures
    world.authority = type(world.authority)(
        settings=world.settings, chunks=world.chunks, scope=world.scope, evidence=signer.evidence, used=world.used
    )
    world.propose()
    assert world.approve().code == "words_changed"


def as_written() -> dict[str, Any]:
    return {
        "name": SERVICE.name, "host": SERVICE.host, "port": SERVICE.port, "key": SERVICE.key,
        "open": [str(pattern) for pattern in SERVICE.open],
        "needs_a_yes": {str(ask.pattern): ask.words for ask in SERVICE.needs_a_yes},
    }  # fmt: skip


def test_the_settings_can_be_written_down_again() -> None:
    assert Service.from_dict(as_written()) == SERVICE and as_written()["needs_a_yes"] == {
        "DELETE /repos/*/*/git/refs/heads/**": SAYS
    }


@pytest.mark.parametrize(
    "asked",
    [
        {"path": "/repos/ada/shop/git/refs/heads/*"},
        {"path": "/repos/ada/shop/git/refs/heads/**"},
        {"path": "/repos/ada/shop/git/refs/heads/feature%2Flogin"},
        {"path": "/repos/ada/shop"},
        {"path": "/repos/ada/shop/branches", "method": "GET"},
        {"method": "*"},
        {"method": "POST"},
        {"port": 80, "ports": [80, 443]},
        {"tls": "skip"},
        {"protocol": "tcp"},
        {"enforcement": "audit"},
        {"rules": []},
        {"rules": [{"allow": {"method": "DELETE", "path": LOGIN, "query": {"force": "1"}}}]},
        {"rules": [{"allow": {"method": "DELETE", "path": LOGIN}}, {"allow": {"method": "DELETE", "path": OLD}}]},
    ],
)
def test_no_signature_opens_more_than_one_exact_request(world: ServiceWorld, asked: dict[str, Any]) -> None:
    world.propose(**asked)
    world.sign()
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "not_signable")


def test_a_request_that_is_open_already_needs_no_yes(world: ServiceWorld) -> None:
    world.propose("/repos/ada/shop/branches", method="GET")
    assert "by itself" in world.approve().reason


def test_other_hosts_stay_the_operators_business(world: ServiceWorld) -> None:
    world.chunks.rules[(ME.sandbox, CHUNK)] = {"endpoints": [PYPI], "binaries": [{"path": "/usr/bin/bash"}]}
    decision = world.approve()
    assert decision.allowed and HOST in decision.reason


def test_a_proposal_that_cannot_be_looked_up_opens_nothing(world: ServiceWorld) -> None:
    assert world.approve().code == "unknown_chunk"
    world.chunks.broken = True
    assert world.approve().code == "lookup_failed"


def test_a_sandbox_without_an_owner_has_nobody_to_ask(world: ServiceWorld) -> None:
    world.chunks.rules[("scratch", CHUNK)] = request_rule()
    assert world.approve("scratch").code == "no_customer"


def test_the_gateway_asks_for_one_and_for_all(world: ServiceWorld) -> None:
    world.propose()
    one = {"sandbox": ME.sandbox, "chunkId": CHUNK, "reviewToken": TOKEN}
    every = {"sandbox": ME.sandbox, "approvals": [{"chunkId": CHUNK, "reviewToken": TOKEN}]}
    assert [decide(world, "ApproveDraftChunk", one).code, decide(world, "ApproveAllDraftChunks", every).code] == [
        "not_signed", "not_signed",
    ]  # fmt: skip
    world.sign()
    assert decide(world, "ApproveDraftChunk", one).allowed and decide(world, "ApproveAllDraftChunks", every).allowed


# --- every other way that the operator has ------------------------------------------


def by_hand(path: str = LOGIN) -> dict[str, Any]:
    return {"sandbox": ME.sandbox, "mergeOperations": [{"addRule": {"ruleName": "x", "rule": request_rule(path)}}]}


def test_the_operator_cannot_open_it_by_hand(world: ServiceWorld) -> None:
    section = attachment_section(world.settings, ME)
    opened = {"version": 1.0, "networkMiddlewares": section, "networkPolicies": {"x": request_rule()}}
    bare = {"version": 1.0, "networkPolicies": {}}
    attempts = {
        "a rule": ("UpdateConfig", by_hand(), "needs_payer"),
        "a policy": ("UpdateConfig", {"sandbox": ME.sandbox, "policy": opened}, "needs_payer"),
        "no guard": ("UpdateConfig", {"sandbox": ME.sandbox, "policy": bare}, "guard_missing"),
        "an edit": ("EditDraftChunk", {"sandbox": ME.sandbox, "proposedRule": request_rule()}, "needs_payer"),
        "a new sandbox": ("CreateSandbox", {"spec": {"providers": [ME.provider], "policy": bare}}, "guard_missing"),
        "the key": ("AttachSandboxProvider", {"sandbox": "scratch", "provider": ME.provider}, "attach_at_creation"),
        "auto": (
            "UpdateConfig",
            {"sandbox": ME.sandbox, "settingKey": "proposal_approval_mode", "settingValue": {"stringValue": "auto"}},
            "auto_approval",
        ),
    }
    for name, (method, payload, code) in attempts.items():
        decision = decide(world, method, payload)
        assert (decision.allowed, decision.code) == (False, code), name
        assert "Stripe" not in decision.reason and "card" not in decision.reason, name
    assert HOST in decide(world, "UpdateConfig", by_hand()).reason


def test_the_key_goes_to_the_requests_that_are_open(world: ServiceWorld) -> None:
    profile = render_profile(world.settings, ME)
    allowed = [f"{rule['allow']['method']} {rule['allow']['path']}" for rule in profile["endpoints"][0]["rules"]]
    assert allowed == [str(pattern) for pattern in SERVICE.open]
    assert (profile["id"], profile["credentials"][0]["env_vars"]) == ("signed-github-me", ["GITHUB_TOKEN"])
    assert credential_env(world.settings) == "GITHUB_TOKEN"
    assert profile_problem(profile, world.settings) == ""


def test_the_profile_cannot_be_widened(world: ServiceWorld) -> None:
    wider = copy.deepcopy(render_profile(world.settings, ME))
    wider["endpoints"][0]["rules"].append({"allow": {"method": "DELETE", "path": "/**"}})
    problem = profile_problem(wider, world.settings)
    assert "signed-github-me" in problem and "Stripe" not in problem
    stranger = {"id": "github", "endpoints": [{"host": HOST, "port": 443, "access": "full"}]}
    assert HOST in profile_problem(stranger, service_settings())
