"""What the gateway answers when somebody asks it for a stored key."""

from __future__ import annotations

from typing import Any

import grpc
import pytest

from countersign import protos
from countersign.gateway import GatewayClient, GatewayError

pytestmark = pytest.mark.unit


class Refusal(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return "said the gateway"


class Stub:
    def __init__(self, answer: Any) -> None:
        self.answer, self.asked = answer, []  # type: ignore[var-annotated]

    def GetProviderCredentials(self, request: Any, timeout: float) -> Any:
        self.asked.append((request.name, tuple(request.credential_keys), request.workspace_scope.workspace))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def client(answer: Any) -> tuple[GatewayClient, Stub]:
    found, stub = object.__new__(GatewayClient), Stub(answer)
    found._stub, found._timeout = stub, 1.0
    found._scope = protos.datamodel.WorkspaceSelector(workspace="default")
    return found, stub


@pytest.mark.parametrize("code", [grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED])
def test_a_refused_key_stays_with_the_gateway(code: grpc.StatusCode) -> None:
    gateway, stub = client(Refusal(code))
    assert gateway.hands_out("stripe-home-a", "STRIPE_KEY") is False
    assert stub.asked == [("stripe-home-a", ("STRIPE_KEY",), "default")]


def test_an_answer_means_this_certificate_can_read_the_key() -> None:
    gateway, _ = client(protos.openshell.GetProviderCredentialsResponse())
    assert gateway.hands_out("stripe-home-a", "STRIPE_KEY") is True


def test_no_answer_is_not_taken_for_a_refusal() -> None:
    gateway, _ = client(Refusal(grpc.StatusCode.UNAVAILABLE))
    with pytest.raises(GatewayError, match="said the gateway"):
        gateway.hands_out("stripe-home-a", "STRIPE_KEY")
