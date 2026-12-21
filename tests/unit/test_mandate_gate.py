"""The interceptor's mandate gate: limits, budget, signature, spend record, prover."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.boundary import BoundaryError, Proof, boundary_hash
from countersign.decisions import Authority, decide_approval
from countersign.mandate_decisions import MandateGate, boundary_file
from countersign.mandates import Mandate, new_mandate
from countersign.routes import order_route_from_rule
from countersign.signing import SoftwareSigner, payer_key_from_jwk
from countersign.spend import SPEND_LEDGER_NAME, SpendBook
from countersign.statements import build_statement
from countersign.storage import MandateStore, PayerKeyStore, SignatureStore
from countersign.supplier.client import QuoteView, SupplierClientError

from .factories import AGENT_BINARIES, TENANT_A, TENANT_B, make_order, make_settings, order_rule

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
CHUNK = "2d4c4039-c9ab-433c-828f-fb58b72d925e"
TOKEN = "review-token-1"
BOUNDARY_TEXT = "version: 1\nnetwork_policies:\n  customer_orders:\n    name: customer_orders\n"
EFFECTIVE = "version: 1\nnetwork_policies:\n  baseline:\n    name: baseline\n"


class FakeQuotes:
    def __init__(self) -> None:
        self.orders: dict[str, Any] = {}
        self.status = "quoted"

    def quote(self, account: str, digest: str) -> QuoteView:
        if digest not in self.orders:
            raise SupplierClientError("quote not found")
        return QuoteView(self.orders[digest], self.status)


class FakePolicies:
    def __init__(self) -> None:
        self.error: BoundaryError | None = None

    def effective_policy(self, sandbox: str) -> str:
        if self.error:
            raise self.error
        return EFFECTIVE


class FakeProver:
    def __init__(self) -> None:
        self.answer = Proof(True, "proven inside the boundary")
        self.calls: list[tuple[Path, str]] = []

    def check(self, boundary_file: Path, candidate_yaml: str) -> Proof:
        self.calls.append((boundary_file, candidate_yaml))
        return self.answer


class FakeChunks:
    def __init__(self) -> None:
        self.rules: dict[tuple[str, str], dict[str, Any]] = {}

    def rule_for(self, sandbox: str, chunk_id: str) -> dict[str, Any] | None:
        return self.rules.get((sandbox, chunk_id))


class FakeScope:
    def customers_of_sandbox(self, sandbox: str) -> tuple[Any, ...]:
        return {"job-a": (TENANT_A,), "job-b": (TENANT_B,)}.get(sandbox, ())

    def customers_of_providers(self, providers: Any) -> tuple[Any, ...]:
        return ()


class World:
    def __init__(self, state: Path) -> None:
        self.now = NOW
        self.state = state
        self.settings = make_settings(state)
        self.keys = PayerKeyStore(state / "payers")
        self.signatures = SignatureStore(state / "signatures")
        self.store = MandateStore(state / "mandates")
        self.book = SpendBook(state / SPEND_LEDGER_NAME)
        self.quotes, self.policies, self.prover, self.chunks = FakeQuotes(), FakePolicies(), FakeProver(), FakeChunks()
        self.phone = SoftwareSigner.generate()
        self.keys.enroll(TENANT_A.name, payer_key_from_jwk(self.phone.public_jwk(), label="phone", enrolled_at="t"))
        self.gate = MandateGate(
            settings=self.settings, keys=self.keys, store=self.store, book=self.book, quotes=self.quotes,
            policies=self.policies, prover=self.prover, clock=lambda: self.now,
        )  # fmt: skip
        self.authority = Authority(
            settings=self.settings, keys=self.keys, signatures=self.signatures, chunks=self.chunks,
            scope=FakeScope(), clock=lambda: self.now, mandates=self.gate,
        )  # fmt: skip
        path = boundary_file(state, boundary_hash(BOUNDARY_TEXT))
        path.parent.mkdir(parents=True)
        path.write_text(BOUNDARY_TEXT)
        self.boundary_path = path

    def mandate(self, signer: SoftwareSigner | None = None, **terms: Any) -> Mandate:
        base = new_mandate(
            tenant=TENANT_A, mandate_id="m-1", boundary_sha256=boundary_hash(BOUNDARY_TEXT), currency="USD",
            budget_minor=10000, max_line_quantity=2, delivery_address="Brightside Dental, 12 Dock Street",
            now=NOW, days=7,
        )  # fmt: skip
        mandate = dataclasses.replace(base, **terms)
        self.store.put_signed(TENANT_A.name, (signer or self.phone).sign(mandate.to_bytes()))
        return mandate

    def propose(self, order: Any, chunk_id: str = CHUNK) -> dict[str, Any]:
        rule = order_rule(order)
        self.chunks.rules[("job-a", chunk_id)] = rule
        self.quotes.orders[order.digest()] = order
        return rule

    def approve(self, chunk_id: str = CHUNK) -> Any:
        return decide_approval(self.authority, "job-a", chunk_id, TOKEN)

    def sign_order(self, order: Any) -> None:
        route = order_route_from_rule(order_rule(order), TENANT_A, AGENT_BINARIES)
        statement = build_statement(tenant=TENANT_A, sandbox="job-a", chunk_id=CHUNK, review_token=TOKEN,
                                    route=route, order=order, now=NOW, ttl_seconds=600)
        self.signatures.put(CHUNK, self.phone.sign(statement.to_bytes()))


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_without_a_mandate_an_unsigned_order_is_simply_not_signed(world: World) -> None:
    world.propose(make_order())
    decision = world.approve()
    assert not decision.allowed and decision.code == "unsigned" and world.prover.calls == []


def test_an_order_inside_the_mandate_passes_without_a_signature(world: World) -> None:
    world.mandate()
    order = make_order()
    world.propose(order)
    decision = world.approve()
    assert decision.allowed and decision.code == "within_mandate"
    assert "USD 84.50 of USD 100.00 used" in decision.reason and "proven inside" in decision.reason
    assert world.book.tickets("m-1") == {order.digest(): 8450}
    boundary, candidate = world.prover.calls[0]
    assert boundary == world.boundary_path
    assert f"/accounts/acct-a/orders/{order.digest()}" in candidate and candidate.startswith("version: 1")
    # The rule names one binary; the proof is made for every agent binary (a wider claim).
    assert [line.split(": ")[1] for line in candidate.splitlines() if "- path:" in line] == list(AGENT_BINARIES)


def test_judging_the_same_order_twice_counts_it_once(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    assert world.approve().allowed and world.approve().allowed
    assert world.book.spent("m-1") == 8450


def test_the_budget_runs_out(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    assert world.approve().allowed
    second = make_order(quote_id="q_000002")
    world.propose(second, chunk_id="chunk-2")
    decision = world.approve("chunk-2")
    assert not decision.allowed and decision.code == "outside_mandate"
    assert "has not signed" in decision.reason and "USD 15.50 of USD 100.00" in decision.reason
    assert second.digest() not in world.book.tickets("m-1")


def test_forty_units_to_another_address_stays_closed(world: World) -> None:
    world.mandate(budget_minor=1_000_000)
    world.propose(make_order(quantity=40, delivery_address="Unit 7, 44 Canal Road (customer agreed by phone)"))
    decision = world.approve()
    assert not decision.allowed and decision.code == "outside_mandate"
    assert "40 x Laptop SSD 1 TB" in decision.reason and "not the agreed address" in decision.reason
    assert world.book.tickets("m-1") == {} and world.prover.calls == []


def test_inside_the_limits_but_outside_the_boundary_is_refused(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    world.prover.answer = Proof(False, "it would also allow (network) method=DELETE path=/accounts/acct-a/x")
    decision = world.approve()
    assert not decision.allowed and decision.code == "outside_boundary"
    assert "method=DELETE" in decision.reason and world.book.tickets("m-1") == {}


def test_a_swapped_or_missing_boundary_file_is_refused(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    world.boundary_path.write_text(BOUNDARY_TEXT + "  wider:\n    name: wider\n")
    swapped = world.approve()
    assert swapped.code == "outside_boundary" and "not the one the customer signed" in swapped.reason
    world.boundary_path.unlink()
    assert "not on file" in world.approve().reason and world.prover.calls == []


def test_a_policy_that_cannot_be_read_is_refused(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    world.policies.error = BoundaryError("could not read the effective policy of job-a")
    decision = world.approve()
    assert decision.code == "outside_boundary" and "could not read" in decision.reason


def test_a_mandate_signed_by_someone_else_does_not_count(world: World) -> None:
    world.mandate(signer=SoftwareSigner.generate())
    world.propose(make_order())
    decision = world.approve()
    assert not decision.allowed and decision.code == "mandate_invalid" and "not enrolled" in decision.reason


def test_a_removed_device_takes_its_standing_permission_with_it(world: World) -> None:
    # Authority that should have been revoked: the phone is lost, the shop takes it off file.
    world.mandate()
    world.propose(make_order())
    assert world.approve().code == "within_mandate"
    world.keys.remove(TENANT_A.name, world.phone.key_id())
    world.propose(make_order(reference="RO-1001-second"), chunk_id="chunk-2")
    decision = decide_approval(world.authority, "job-a", "chunk-2", TOKEN)
    assert not decision.allowed and decision.code == "mandate_invalid" and "not enrolled" in decision.reason


def test_another_customers_mandate_does_not_count(world: World) -> None:
    world.mandate(account="acct-b")
    world.propose(make_order())
    assert world.approve().code == "mandate_invalid"


def test_an_expired_mandate_covers_nothing(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    world.now = NOW + timedelta(days=8)
    decision = world.approve()
    assert decision.code == "outside_mandate" and "expired" in decision.reason


def test_a_withdrawn_mandate_covers_nothing(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    assert world.store.withdraw(TENANT_A.name) == "m-1"
    assert world.approve().code == "unsigned"


def test_a_damaged_spend_record_stops_approvals(world: World) -> None:
    world.mandate()
    world.propose(make_order())
    assert world.approve().allowed
    ledger = world.state / SPEND_LEDGER_NAME
    ledger.write_text(ledger.read_text().replace("8450", "1"))
    second = make_order(quote_id="q_000002")
    world.propose(second, chunk_id="chunk-2")
    decision = world.approve("chunk-2")
    assert not decision.allowed and decision.code == "spend_record" and "damaged" in decision.reason


def test_an_order_the_supplier_does_not_know_or_already_took_is_refused(world: World) -> None:
    world.mandate()
    order = make_order()
    world.propose(order)
    world.quotes.status = "ordered"
    assert world.approve().code == "already_ordered"
    del world.quotes.orders[order.digest()]
    assert world.approve().code == "order_unknown"


def test_a_signed_order_is_also_held_to_the_signed_boundary(world: World) -> None:
    world.mandate()
    order = make_order(quantity=40)  # outside the mandate, so the customer signs it explicitly
    world.propose(order)
    world.sign_order(order)
    assert world.approve().code == "payer_signed" and len(world.prover.calls) == 1
    world.prover.answer = Proof(False, "it would also allow (filesystem) path=/etc")
    refused = world.approve()
    assert not refused.allowed and refused.code == "outside_boundary" and "signed, but" in refused.reason


def test_a_signed_order_needs_no_proof_when_no_boundary_was_signed(world: World) -> None:
    order = make_order()
    world.propose(order)
    world.sign_order(order)
    assert world.approve().code == "payer_signed" and world.prover.calls == []
