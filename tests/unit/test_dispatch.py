"""Routing of gateway evaluations to decisions."""

from __future__ import annotations

from pathlib import Path

import pytest

from countersign.interceptor.dispatch import BINDINGS, evaluate

from .factories import make_order
from .test_decisions import CHUNK, TOKEN, USER, World, add_rule, supplier_endpoint

pytestmark = pytest.mark.unit


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_every_access_adding_call_is_bound_fail_closed() -> None:
    by_method = {binding.method: binding for binding in BINDINGS}
    for method in ("ApproveDraftChunk", "ApproveAllDraftChunks", "EditDraftChunk", "UpdateConfig",
                   "ImportProviderProfiles", "UpdateProviderProfiles", "CreateSandbox",
                   "AttachSandboxProvider"):
        assert by_method[method].phases == ("validate",)
        assert by_method[method].failure_policy == "fail_closed"
    assert by_method["SubmitPolicyAnalysis"].phases == ("post_commit",)
    assert by_method["ApproveDraftChunk"].rpc == "openshell.v1.OpenShell/ApproveDraftChunk"


def test_approve_payload_as_the_gateway_sends_it(world: World) -> None:
    order = make_order()
    world.propose(order)
    payload = {"chunkId": CHUNK, "reviewToken": TOKEN, "sandbox": "job-a",
               "workspaceScope": {"workspace": "default"}}
    assert evaluate(world.authority, "ApproveDraftChunk", "validate", payload, USER).code == "unsigned"
    world.sign(order, world.phone_a)
    assert evaluate(world.authority, "ApproveDraftChunk", "validate", payload, USER).allowed


def test_approve_all_payload(world: World) -> None:
    order = make_order()
    world.propose(order)
    payload = {"sandbox": "job-a", "approvals": [{"chunkId": CHUNK, "reviewToken": TOKEN}]}
    assert not evaluate(world.authority, "ApproveAllDraftChunks", "validate", payload, USER).allowed
    world.sign(order, world.phone_a)
    assert evaluate(world.authority, "ApproveAllDraftChunks", "validate", payload, USER).allowed


def test_update_config_and_edit_and_profiles_are_routed(world: World) -> None:
    wide = supplier_endpoint("POST", "/accounts/acct-a/orders/*")
    assert not evaluate(world.authority, "UpdateConfig", "validate", add_rule(wide), USER).allowed
    edit = {"sandbox": "job-a", "chunkId": CHUNK, "proposedRule": {"endpoints": [wide]}}
    assert not evaluate(world.authority, "EditDraftChunk", "validate", edit, USER).allowed
    profiles = {"profiles": [{"profile": {"id": "p", "endpoints": [wide]}}]}
    assert not evaluate(world.authority, "ImportProviderProfiles", "validate", profiles, USER).allowed
    update = {"profile": {"profile": {"id": "p", "endpoints": [wide]}}}
    assert not evaluate(world.authority, "UpdateProviderProfiles", "validate", update, USER).allowed
    create = {"name": "n", "spec": {"providers": ["supplier-acct-a", "supplier-acct-b"]}}
    assert not evaluate(world.authority, "CreateSandbox", "validate", create, USER).allowed
    attach = {"sandbox": "job-a", "provider": "supplier-acct-b"}
    assert not evaluate(world.authority, "AttachSandboxProvider", "validate", attach, USER).allowed


def test_post_commit_is_only_observed(world: World) -> None:
    decision = evaluate(world.authority, "SubmitPolicyAnalysis", "post_commit",
                        {"acceptedChunkIds": [CHUNK]}, {"kind": "sandbox"})
    assert decision.allowed and decision.code == "observed"


def test_unexpected_method_in_validate_is_refused(world: World) -> None:
    decision = evaluate(world.authority, "DeleteSandbox", "validate", {"sandbox": "job-a"}, USER)
    assert not decision.allowed and decision.code == "unexpected_method"
