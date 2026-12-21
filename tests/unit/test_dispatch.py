"""Gateway calls as they arrive, and which decision each one gets."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from countersign.attachment import attachment_section
from countersign.interceptor.dispatch import BINDINGS, evaluate
from countersign.profiles import render_profile

from .factories import TENANT_A, TENANT_B, make_charge
from .test_decisions import PYPI
from .test_policy_decisions import STRIPE_WIDE, add_rule, create, guarded, provider
from .worlds import CHUNK, TOKEN, World

pytestmark = pytest.mark.unit

GUARDED = (
    "ApproveDraftChunk", "ApproveAllDraftChunks", "EditDraftChunk", "UpdateConfig", "ImportProviderProfiles",
    "UpdateProviderProfiles", "UpdateProvider", "ConfigureProviderRefresh", "RotateProviderCredential",
    "CreateSandbox", "AttachSandboxProvider",
)  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def decide(world: World, method: str, payload: dict[str, Any], phase: str = "validate") -> Any:
    return evaluate(world.authority, method, phase, payload)


def test_every_call_that_could_reach_a_card_is_bound_and_fails_closed() -> None:
    by_method = {binding.method: binding for binding in BINDINGS}
    assert set(by_method) == {*GUARDED, "SubmitPolicyAnalysis"}
    for method in GUARDED:
        assert (by_method[method].phases, by_method[method].failure_policy) == (("validate",), "fail_closed")
    assert by_method["SubmitPolicyAnalysis"].phases == ("post_commit",)
    assert by_method["ApproveDraftChunk"].rpc == "openshell.v1.OpenShell/ApproveDraftChunk"


def test_approving_one_or_all_as_the_gateway_sends_it(world: World) -> None:
    charge = make_charge()
    world.propose(charge)
    one = {"chunkId": CHUNK, "reviewToken": TOKEN, "sandbox": "home-a", "workspaceScope": {"workspace": "default"}}
    every = {"sandbox": "home-a", "approvals": [{"chunkId": CHUNK, "reviewToken": TOKEN}]}
    assert decide(world, "ApproveDraftChunk", one).code == "not_signed"
    assert decide(world, "ApproveAllDraftChunks", every).code == "not_signed"
    world.sign(charge)
    assert decide(world, "ApproveDraftChunk", one).allowed and decide(world, "ApproveAllDraftChunks", every).allowed


@pytest.mark.parametrize("approvals", [None, [], ["x"], [{}], "x"])
def test_an_approval_that_names_nothing_is_refused(world: World, approvals: Any) -> None:
    assert not decide(world, "ApproveAllDraftChunks", {"sandbox": "home-a", "approvals": approvals}).allowed
    assert not decide(world, "ApproveDraftChunk", {"sandbox": "home-a"}).allowed


def test_each_other_call_reaches_its_own_rule(world: World) -> None:
    profile = render_profile(world.settings, TENANT_A)
    greedy = {"profile": {**profile, "endpoints": [PYPI]}}
    refused = {
        "UpdateConfig": (add_rule(STRIPE_WIDE), "needs_payer"),
        "EditDraftChunk": ({"sandbox": "home-a", "proposedRule": {"endpoints": [STRIPE_WIDE]}}, "needs_payer"),
        "ImportProviderProfiles": ({"profiles": [greedy]}, "profile_changed"),
        "UpdateProviderProfiles": ({"id": TENANT_A.profile, "profile": greedy}, "profile_changed"),
        "UpdateProvider": (provider(TENANT_A.provider, "github"), "provider_changed"),
        "ConfigureProviderRefresh": ({"provider": TENANT_A.provider}, "provider_changed"),
        "RotateProviderCredential": ({"provider": TENANT_A.provider}, "provider_changed"),
        "CreateSandbox": (create([TENANT_A.provider]), "guard_missing"),
        "AttachSandboxProvider": ({"sandbox": "home-b", "provider": TENANT_A.provider}, "attach_at_creation"),
    }
    for method, (payload, code) in refused.items():
        assert decide(world, method, payload).code == code, method
    allowed = {
        "UpdateConfig": add_rule(PYPI),
        "EditDraftChunk": {"sandbox": "home-a", "proposedRule": {"endpoints": [PYPI]}},
        "ImportProviderProfiles": {"profiles": [{"profile": profile}]},
        "UpdateProvider": provider(TENANT_A.provider, TENANT_A.profile),
        "CreateSandbox": create([TENANT_B.provider], guarded(world, TENANT_B)),
        "AttachSandboxProvider": {"sandbox": "home-a", "provider": "github"},
    }
    for method, payload in allowed.items():
        assert decide(world, method, payload).allowed, method


def test_names_somebody_chose_arrive_as_written(world: World) -> None:
    # Folding "aB" into "a_b" would hide the first rule behind the second.
    names = {"aB": {"endpoints": [STRIPE_WIDE]}, "a_b": {"endpoints": [PYPI]}}
    payload = {"sandbox": "home-a", "policy": guarded(world, networkPolicies=names)}
    assert decide(world, "UpdateConfig", payload).code == "needs_payer"
    section = attachment_section(world.settings, TENANT_A)
    section["charge-guard"]["config"] = {"payer": TENANT_B.name, "Payer": TENANT_A.name}
    disguised = {"sandbox": "home-a", "policy": {"version": 1.0, "networkMiddlewares": section}}
    assert decide(world, "UpdateConfig", disguised).code == "guard_missing"


def test_a_field_sent_in_two_spellings_is_an_error_not_a_choice(world: World) -> None:
    with pytest.raises(ValueError, match="two spellings"):
        decide(world, "UpdateConfig", {"sandbox": "home-a", "mergeOperations": [], "merge_operations": [{}]})


def test_what_already_happened_is_only_observed(world: World) -> None:
    decision = decide(world, "SubmitPolicyAnalysis", {"acceptedChunkIds": [CHUNK]}, phase="post_commit")
    assert (decision.allowed, decision.code) == (True, "observed")


def test_a_call_or_phase_nobody_expected_is_refused(world: World) -> None:
    assert decide(world, "DeleteSandbox", {"sandbox": "home-a"}).code == "unexpected_method"
    for phase in ("modify_operation", ""):
        assert decide(world, "UpdateConfig", add_rule(PYPI), phase=phase).code == "unexpected_phase"
