"""The guard over real gRPC and TLS, between a sandbox and (a stand-in for) Stripe."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import grpc
import pytest
from google.protobuf import json_format

from countersign import protos
from countersign.cards import CardOnFile, CardStore
from countersign.charges import items_to_text
from countersign.config import Tenant
from countersign.drafts import Drafts
from countersign.evidence import charge_evidence
from countersign.guard.auth import TokenCheck
from countersign.guard.certs import make_certificates
from countersign.guard.judge import ChargeGuard
from countersign.guard.service import GuardService, serve
from countersign.httpkit import make_server
from countersign.ledger import Ledger
from countersign.routes import charge_route
from countersign.scope import ScopeError, Seat
from countersign.signing import SoftwareSigner, payer_key_from_jwk
from countersign.spend import SpendBook
from countersign.standing import Standing
from countersign.statements import build_statement
from countersign.storage import MandateStore, PayerKeyStore, RefusalStore, SignatureStore
from countersign.stripe.client import StripeClient
from countersign.stripe.double import StripeDouble, build_router
from tests.unit.factories import FILTER, IGNITER, TENANT_A, TENANT_B, charge_rule, make_settings

from .serving import serving
from .supervisor import Gateway, Supervisor

pytestmark = pytest.mark.integration

KEY = "sk_test_offline0123456789"
SEATS = {"id-a": Seat("home-a", (TENANT_A,)), "id-b": Seat("home-b", (TENANT_B,)), "id-none": Seat("scratch", ()),
         "id-both": Seat("mixed", (TENANT_A, TENANT_B))}  # fmt: skip


class Roster:
    broken = False

    def seat(self, sandbox_id: str) -> Seat:
        if self.broken or sandbox_id not in SEATS:
            raise ScopeError("the gateway knows no such sandbox")
        return SEATS[sandbox_id]


@dataclasses.dataclass
class Street:
    """Two homes with a card on file, the guard in front, Stripe behind."""

    state: Path
    double: StripeDouble
    client: StripeClient
    stripe_url: str
    gateway: Gateway = dataclasses.field(default_factory=Gateway)
    roster: Roster = dataclasses.field(default_factory=Roster)
    phone: SoftwareSigner = dataclasses.field(default_factory=SoftwareSigner.generate)
    address: str = ""

    def __post_init__(self) -> None:
        self.settings = make_settings(self.state)
        self.cards = CardStore(self.state)
        self.cards.save(self._card(t, m) for t, m in ((TENANT_A, "pm_card_visa"), (TENANT_B, "pm_card_mastercard")))
        self.keys, self.signatures = PayerKeyStore(self.state / "payers"), SignatureStore(self.state / "signatures")
        self.keys.enroll(TENANT_A.name, payer_key_from_jwk(self.phone.public_jwk(), label="iPhone", enrolled_at="t"))
        self.drafts = Drafts(self.client, self.cards)

    def _card(self, tenant: Tenant, method: str) -> CardOnFile:
        customer = self.client.add_customer(tenant.title)
        attached, label = self.client.attach_card(customer, method)
        return CardOnFile(tenant.name, customer, attached, label, "usd")

    @staticmethod
    def clock() -> datetime:
        return datetime.now(UTC)

    def guard(self) -> ChargeGuard:
        book = SpendBook(self.state / "ledger-mandate.jsonl")
        refusals = RefusalStore(self.state / "refusals")
        standing = Standing(self.keys, MandateStore(self.state / "mandates"), book, refusals, self.clock)
        return ChargeGuard(self.drafts, charge_evidence(self.keys, self.signatures, self.clock), standing)

    def sandbox(self, sandbox_id: str = "id-a", payer: str = TENANT_A.name, **changes: Any) -> Supervisor:
        return Supervisor(self.address, self.state / "tls" / "ca.crt", self.stripe_url, KEY, self.gateway,
                          sandbox_id, payer, **changes)  # fmt: skip

    def sign(self, payment_id: str) -> None:
        route = charge_route(charge_rule(payment_id), self.settings.processor, self.settings.agent_binaries)
        statement = build_statement(
            tenant=TENANT_A, sandbox="home-a", chunk_id="c-1", review_token="t", route=route,
            charge=self.drafts.waiting(TENANT_A, payment_id), now=self.clock(), ttl_seconds=600,
        )  # fmt: skip
        self.signatures.put(payment_id, self.phone.sign(statement.to_bytes()))

    def ledger(self) -> list[dict[str, Any]]:
        lines = (self.state / "ledger-guard.jsonl").read_text().splitlines()
        return [json.loads(line)["record"] for line in lines]


@pytest.fixture
def street(tmp_path: Path) -> Iterator[Street]:
    double = StripeDouble([KEY])
    with serving(make_server(("127.0.0.1", 0), build_router(double), max_body_bytes=65536)) as url:
        world = Street(tmp_path, double, StripeClient(url, KEY), url)
        service = GuardService(
            world.settings, world.guard(), world.roster, TokenCheck(world.gateway.trust(), "charge-guard"),
            Ledger(tmp_path / "ledger-guard.jsonl"), "test",
        )  # fmt: skip
        server, port = serve("127.0.0.1:0", service, make_certificates(tmp_path / "tls", ("127.0.0.1",), world.clock()))
        world.address = f"127.0.0.1:{port}"
        yield world
        server.stop(grace=0).wait()


def bill(items: Any = IGNITER, **changes: str) -> bytes:
    return urlencode({
        "amount": str(sum(item.amount_minor for item in items)), "description": "Igniter replaced and tested.",
        "metadata[visit]": "2026-12-18", "metadata[items]": items_to_text(items), **changes,
    }).encode()  # fmt: skip


def draft(sandbox: Supervisor, items: Any = IGNITER) -> str:
    answer = sandbox.go("POST", "/v1/payment_intents", bill(items))
    assert (answer.status, answer.code) == (200, "requires_confirmation")
    return str(answer.doc["id"])


def test_a_draft_charges_nothing_until_the_owner_signed(street: Street) -> None:
    agent = street.sandbox()
    payment = draft(agent)
    confirm = f"/v1/payment_intents/{payment}/confirm"
    refused = agent.go("POST", confirm, b"off_session=true")
    assert (refused.status, refused.code) == (403, "not_signed") and len(agent.sent) == 1
    street.sign(payment)
    changed = agent.go("POST", confirm, b"off_session=true&amount=99")
    assert (changed.status, changed.code) == (403, "body_not_allowed") and len(agent.sent) == 1
    charged = agent.go("POST", confirm, b"off_session=true")
    assert (charged.status, charged.code, charged.doc["amount_received"]) == (200, "succeeded", 38500)
    assert agent.sent[-1][3] == b"off_session=true"
    again = agent.go("POST", confirm, b"off_session=true")
    assert (again.status, again.code) == (403, "already_charged")


def test_the_key_is_never_in_what_the_guard_sees_or_logs(street: Street) -> None:
    agent = street.sandbox()
    draft(agent)
    assert all("authorization" not in headers for _, _, headers, _ in agent.sent)
    assert KEY not in (street.state / "ledger-guard.jsonl").read_text()


def test_every_request_leaves_a_line_with_the_outcome(street: Street) -> None:
    agent = street.sandbox()
    payment = draft(agent)
    agent.go("POST", f"/v1/payment_intents/{payment}/confirm")
    first, second = street.ledger()[-2:]
    assert (first["tenant"], first["sandbox"], first["kind"], first["allowed"]) == ("dock-street-14", "home-a", "draft", True)
    assert (second["code"], second["allowed"], second["payment_id"]) == ("not_signed", False, payment)
    assert "USD 385.00" in second["reason"]


def test_one_customers_sandbox_never_sees_the_other(street: Street) -> None:
    mine, theirs = street.sandbox(), street.sandbox("id-b", TENANT_B.name)
    payment = draft(theirs, FILTER)
    own = street.cards.card(TENANT_A.name).customer
    other = street.cards.card(TENANT_B.name).customer
    assert mine.go("GET", f"/v1/payment_intents/{payment}").code == "unknown_payment"
    assert mine.go("GET", f"/v1/payment_intents?customer={other}").code == "other_customer"
    assert mine.go("GET", f"/v1/payment_intents?customer={own}&limit=5").doc["data"] == []
    assert theirs.go("GET", f"/v1/payment_intents/{payment}").code == "requires_confirmation"


@pytest.mark.parametrize(
    ("sandbox_id", "payer", "expected"),
    [
        ("id-b", TENANT_A.name, "other_payer"),  # B's sandbox with A's name in its policy
        ("id-none", TENANT_A.name, "no_customer"),
        ("id-both", TENANT_A.name, "mixed_customers"),
        ("id-gone", TENANT_A.name, "lookup_failed"),
    ],
)
def test_the_gateways_record_decides_whose_card_it_is(
    street: Street, sandbox_id: str, payer: str, expected: str
) -> None:
    assert street.sandbox(sandbox_id, payer).go("POST", "/v1/payment_intents", bill()).code == expected


def test_another_host_or_port_is_not_stripe(street: Street) -> None:
    for changes in ({"host": "files.stripe.com"}, {"port": 8443}):
        assert street.sandbox(**changes).go("POST", "/v1/payment_intents", bill()).code == "other_host"


def test_a_compressed_body_is_refused_because_it_cannot_be_read(street: Street) -> None:
    answer = street.sandbox().go("POST", "/v1/payment_intents", bill(), {"content-encoding": "gzip"})
    assert answer.code == "body_not_readable"


def test_nothing_comes_after_the_body_and_nothing_instead_of_it(street: Street) -> None:
    pb, agent = protos.middleware, street.sandbox()
    trailers = [pb.HttpHeader(name="stripe-account", value="acct_1")]
    late = pb.HttpRequestHookEvent(whole_body=pb.HttpWholeBody(data=bill(), trailers=trailers))
    assert agent.go("POST", "/v1/payment_intents", bill(), whole=late).code == "trailers_not_allowed"
    second = agent.preflight("POST", "/v1/payment_intents", {}, bill())
    assert agent.go("POST", "/v1/payment_intents", bill(), whole=second).code == "unexpected_event"
    assert agent.sent == [] and street.double.intents == {}


def test_a_token_for_one_sandbox_does_not_speak_for_another(street: Street) -> None:
    impostor = street.sandbox()
    impostor.preflight = dataclasses.replace(impostor, sandbox_id="id-b").preflight  # type: ignore[method-assign]
    assert impostor.go("POST", "/v1/payment_intents", bill()).code == "other_sandbox"


def test_strangers_get_no_answer_at_all(street: Street) -> None:
    stranger = dataclasses.replace(street.sandbox(), gateway=Gateway())
    assert stranger.go("POST", "/v1/payment_intents", bill()).doc["detail"] == "UNAUTHENTICATED"


def stub(street: Street, channel: grpc.Channel) -> Any:
    return protos.middleware_grpc.SupervisorMiddlewareStub(channel)


def bearer(token: str) -> tuple[tuple[str, str], ...]:
    return (("authorization", f"Bearer {token}"),)


def test_the_gateway_registers_the_guard_and_checks_each_policy(street: Street) -> None:
    pb, token = protos.middleware, bearer(street.gateway.token())
    with street.sandbox().channel() as channel:
        calls = stub(street, channel)
        manifest = calls.Describe(pb.MiddlewareDescribeRequest(), timeout=5, metadata=token)
        assert manifest.expected_audience == "urn:openshell:extension:middleware:charge-guard"
        (binding,) = manifest.bindings
        assert binding.operation == pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_REQUEST
        assert binding.phase == pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS and binding.max_payload_bytes == 65536
        assert "openshell.supervisor-middleware.http-hooks" in manifest.extension.required_capabilities
        for config, valid in (
            ({"payer": TENANT_A.name}, True), ({"payer": "nobody"}, False), ({}, False),
            ({"payer": TENANT_A.name, "mode": "off"}, False), ({"payer": 5}, False),
        ):  # fmt: skip
            request = pb.ValidateConfigRequest(middleware_name="charge-guard")
            json_format.ParseDict(config, request.config)
            answer = calls.ValidateConfig(request, timeout=5, metadata=token)
            assert answer.valid is valid and bool(answer.reason) is not valid


def test_only_the_gateway_may_register_or_validate(street: Street) -> None:
    with street.sandbox().channel() as channel:
        for metadata in ((), bearer(Gateway().token())):
            with pytest.raises(grpc.RpcError) as info:
                stub(street, channel).Describe(protos.middleware.MiddlewareDescribeRequest(), timeout=5, metadata=metadata)
            assert info.value.code() == grpc.StatusCode.UNAUTHENTICATED


def test_a_bug_in_the_guard_is_a_refusal(street: Street, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ChargeGuard, "judge", lambda *_: 1 / 0)
    assert street.sandbox().go("POST", "/v1/payment_intents", bill()).code == "internal_error"
    assert street.double.intents == {}
