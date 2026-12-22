"""The interceptor over real gRPC, called the way the OpenShell gateway calls it."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import grpc
import pytest
from google.protobuf import json_format, struct_pb2

from countersign import protos
from countersign.interceptor.dispatch import BINDINGS
from countersign.interceptor.service import INTERCEPTOR_NAME, serve
from countersign.ledger import Ledger, verify
from tests.unit.factories import STRIPE, TENANT_A, make_charge
from tests.unit.worlds import CHUNK, TOKEN, World

pytestmark = pytest.mark.integration

CONTRACT = "openshell.gateway-interceptor.contract"
USER = {"provider": "mtls", "kind": "user", "subject": "openshell-client", "roles": "openshell-user"}


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@pytest.fixture
def stub(world: World, tmp_path: Path) -> Iterator[Any]:
    # Unix socket paths are limited to about 100 bytes; pytest's tmp_path is longer.
    socket_dir = Path(tempfile.mkdtemp(prefix="cs-"))
    listen = f"unix://{socket_dir / 'i.sock'}"
    server = serve(listen, world.authority, Ledger(tmp_path / "ledger.jsonl"), "test")
    channel = grpc.insecure_channel(f"unix:{socket_dir / 'i.sock'}")
    try:
        yield protos.interceptor_grpc.GatewayInterceptorStub(channel)
    finally:
        channel.close()
        server.stop(grace=0).wait()
        shutil.rmtree(socket_dir, ignore_errors=True)


def evaluation(method: str, payload: dict[str, Any], phase: str = "validate") -> Any:
    operation = struct_pb2.Struct()
    json_format.ParseDict(payload, operation)
    request = protos.interceptor.InterceptorEvaluation(
        interceptor_name=INTERCEPTOR_NAME, service="openshell.v1.OpenShell", method=method,
        principal=USER,
    )
    if phase == "validate":
        request.validate.proposed_operation.CopyFrom(operation)
    else:
        request.post_commit.committed_response.CopyFrom(operation)
    return request


def describe_request(major: int = 1) -> Any:
    return protos.interceptor.DescribeRequest(
        gateway=protos.extension.PeerMetadata(
            protocol_version=protos.extension.ProtocolVersion(major=major),
            implementation_name="openshell-gateway",
            implementation_version="0.1.12",
            required_capabilities=[CONTRACT],
        )
    )


def test_describe_declares_all_bindings(stub: Any) -> None:
    manifest = stub.Describe(describe_request(), timeout=5)
    assert manifest.name == "payer-signature"
    assert manifest.failure_policy == "fail_closed"
    rpcs = {binding.selector.rpc for binding in manifest.bindings}
    assert "openshell.v1.OpenShell/ApproveDraftChunk" in rpcs
    assert "openshell.v1.OpenShell/UpdateConfig" in rpcs
    assert len(manifest.bindings) == len(BINDINGS)
    assert CONTRACT in manifest.extension.supported_capabilities


def test_describe_refuses_an_unknown_protocol_version(stub: Any) -> None:
    with pytest.raises(grpc.RpcError) as info:
        stub.Describe(describe_request(major=2), timeout=5)
    assert info.value.code() == grpc.StatusCode.FAILED_PRECONDITION


def test_an_approval_waits_for_the_customers_signature(stub: Any, world: World, tmp_path: Path) -> None:
    charge = make_charge()
    world.propose(charge)
    payload = {"chunkId": CHUNK, "reviewToken": TOKEN, "sandbox": TENANT_A.sandbox}

    denied = stub.Evaluate(evaluation("ApproveDraftChunk", payload), timeout=5)
    assert denied.allowed is False and denied.status_code == "PERMISSION_DENIED"
    assert denied.reason.startswith("payer-signature: customer has not signed")
    assert denied.log_annotations["countersign_code"] == "not_signed"

    world.sign(charge)
    allowed = stub.Evaluate(evaluation("ApproveDraftChunk", payload), timeout=5)
    assert allowed.allowed is True and allowed.status_code == ""
    assert "USD 385.00" in allowed.reason

    check = verify(tmp_path / "ledger.jsonl")
    assert check.ok and check.entries == 2
    assert TOKEN not in (tmp_path / "ledger.jsonl").read_text()  # names only, no payloads


def test_without_a_log_there_is_no_yes(stub: Any, world: World, tmp_path: Path) -> None:
    """OpenShell takes an interceptor that fails for a no: it is registered as fail_closed."""
    charge = make_charge()
    world.propose(charge)
    world.sign(charge)
    (tmp_path / "ledger.jsonl").mkdir()
    payload = {"chunkId": CHUNK, "reviewToken": TOKEN, "sandbox": TENANT_A.sandbox}
    with pytest.raises(grpc.RpcError):
        stub.Evaluate(evaluation("ApproveDraftChunk", payload), timeout=5)
    (tmp_path / "ledger.jsonl").rmdir()
    assert stub.Evaluate(evaluation("ApproveDraftChunk", payload), timeout=5).allowed


def test_struct_numbers_arrive_as_floats_and_are_still_judged(stub: Any) -> None:
    payload = {
        "sandbox": TENANT_A.sandbox,
        "mergeOperations": [{"addRule": {"ruleName": "x", "rule": {"endpoints": [{
            "host": STRIPE.host, "port": STRIPE.port, "ports": [STRIPE.port], "protocol": "rest",
            "enforcement": "NETWORK_ENFORCEMENT_MODE_ENFORCE",
            "rules": [{"allow": {"method": "POST", "path": "/v1/payment_intents/*/confirm"}}]}]}}}],
    }  # fmt: skip
    result = stub.Evaluate(evaluation("UpdateConfig", payload), timeout=5)
    assert result.allowed is False and result.status_code == "PERMISSION_DENIED"


def test_post_commit_observation_is_allowed(stub: Any) -> None:
    request = evaluation("SubmitPolicyAnalysis", {"acceptedChunkIds": [CHUNK]}, phase="post_commit")
    assert stub.Evaluate(request, timeout=5).allowed is True


def test_provider_profile_snapshot_is_not_offered(stub: Any) -> None:
    with pytest.raises(grpc.RpcError) as info:
        stub.SnapshotProviderProfiles(protos.interceptor.ProviderProfileSnapshotRequest(), timeout=5)
    assert info.value.code() == grpc.StatusCode.UNIMPLEMENTED
