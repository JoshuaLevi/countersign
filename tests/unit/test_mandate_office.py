"""The payer side of a standing permission."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from countersign.approvals import PendingOrder
from countersign.boundary import BoundaryError, Proof, boundary_hash
from countersign.gateway import GatewayError, Proposal
from countersign.ledger import Ledger, verify
from countersign.mandate_decisions import MandateGate, boundary_file
from countersign.mandate_office import MandateOffice, MandateOfficeError, describe_boundary
from countersign.mandates import Mandate
from countersign.routes import order_route_from_rule
from countersign.signing import SoftwareSigner, payer_key_from_jwk
from countersign.spend import SPEND_LEDGER_NAME, SpendBook
from countersign.statements import build_statement
from countersign.storage import MandateStore, PayerKeyStore

from .factories import AGENT_BINARIES, TENANT_A, make_order, make_settings, order_rule
from .test_boundary import EFFECTIVE
from .test_mandate_gate import FakePolicies, FakeProver, FakeQuotes

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
TERMS = {"budget_minor": 10000, "max_line_quantity": 2, "days": 7,
         "delivery_address": "Brightside Dental, 12 Dock Street", "currency": "USD"}


class RealisticPolicies(FakePolicies):
    text = EFFECTIVE

    def effective_policy(self, sandbox: str) -> str:
        super().effective_policy(sandbox)
        return self.text


class FakeApprover:
    def __init__(self) -> None:
        self.approved: list[tuple[str, str, str]] = []
        self.refuse: GatewayError | None = None

    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]:
        if self.refuse:
            raise self.refuse
        self.approved.append((sandbox, chunk_id, review_token))
        return 7, "hash"


class Desk:
    def __init__(self, state: Path) -> None:
        self.state = state
        settings = make_settings(state)
        self.keys = PayerKeyStore(state / "payers")
        self.phone = SoftwareSigner.generate()
        self.keys.enroll(TENANT_A.name, payer_key_from_jwk(self.phone.public_jwk(), label="phone", enrolled_at="t"))
        self.prover, self.policies, self.approver = FakeProver(), RealisticPolicies(), FakeApprover()
        self.gate = MandateGate(
            settings=settings, keys=self.keys, store=MandateStore(state / "mandates"),
            book=SpendBook(state / SPEND_LEDGER_NAME), quotes=FakeQuotes(), policies=self.policies,
            prover=self.prover, clock=lambda: NOW,
        )  # fmt: skip
        self.sandboxes: tuple[str, ...] = ("job-a", "oc-abc")
        self.waiting: list[PendingOrder] = []
        self.ledger_path = state / "ledger-payer.jsonl"
        self.office = MandateOffice(
            gate=self.gate, gateway=self.approver, pending=lambda tenant: (tuple(self.waiting), ()),
            sandboxes_of=lambda tenant: self.sandboxes, ledger=Ledger(self.ledger_path), new_id=lambda: "m-test",
        )  # fmt: skip

    def in_force(self, **terms: Any) -> Mandate:
        draft = self.office.draft(TENANT_A, **{**TERMS, **terms})
        return self.office.sign(TENANT_A, self.phone.sign(draft.to_bytes()))

    def offer(self, order: Any, chunk_id: str = "chunk-1") -> None:
        rule = order_rule(order)
        proposal = Proposal(chunk_id=chunk_id, sandbox="job-a", status="pending", rule_name=rule["name"], rule=rule,
                            rationale="note", review_token="tok-1", validation_result="", security_notes="")
        route = order_route_from_rule(rule, TENANT_A, AGENT_BINARIES)
        statement = build_statement(tenant=TENANT_A, sandbox="job-a", chunk_id=chunk_id, review_token="tok-1",
                                    route=route, order=order, now=NOW, ttl_seconds=600)
        self.waiting.append(PendingOrder(proposal, statement))


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def test_a_draft_names_a_boundary_stored_under_its_own_hash(desk: Desk) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    path = boundary_file(desk.state, draft.boundary_sha256)
    text = path.read_text()
    assert boundary_hash(text) == draft.boundary_sha256 and "/accounts/acct-a/orders/*" in text
    assert draft.mandate_id == "m-test" and draft.budget_minor == 10000 and draft.account == "acct-a"
    assert desk.gate.store.draft("customer-a") == draft and desk.gate.in_force(TENANT_A)[0] is None
    assert [candidate for _, candidate in desk.prover.calls] == [EFFECTIVE, EFFECTIVE]


def test_no_draft_without_a_sandbox_or_when_a_sandbox_is_already_outside(desk: Desk) -> None:
    desk.prover.answer = Proof(False, "it would also allow (network) method=GET host=evil.example")
    with pytest.raises(MandateOfficeError, match="already outside the boundary"):
        desk.office.draft(TENANT_A, **TERMS)
    desk.sandboxes = ()
    with pytest.raises(MandateOfficeError, match="no sandbox"):
        desk.office.draft(TENANT_A, **TERMS)
    with pytest.raises(MandateOfficeError):
        desk.office.draft(TENANT_A, **{**TERMS, "days": 0})
    assert desk.gate.store.draft("customer-a") is None


def test_the_customers_device_puts_the_draft_in_force(desk: Desk) -> None:
    mandate = desk.in_force()
    assert desk.gate.in_force(TENANT_A) == (mandate, "") and desk.gate.store.draft("customer-a") is None
    kinds = [line.split('"kind": "')[1].split('"')[0] for line in desk.ledger_path.read_text().splitlines()]
    assert kinds == ["mandate_drafted", "mandate_signed"] and verify(desk.ledger_path).ok


def test_signing_something_else_or_with_another_device_is_refused(desk: Desk) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    wider = Mandate.from_dict({**draft.to_dict(), "budget_minor": 999999})
    with pytest.raises(MandateOfficeError, match="not the standing permission that was shown"):
        desk.office.sign(TENANT_A, desk.phone.sign(wider.to_bytes()))
    with pytest.raises(MandateOfficeError, match="not enrolled"):
        desk.office.sign(TENANT_A, SoftwareSigner.generate().sign(draft.to_bytes()))
    forged = desk.phone.sign(draft.to_bytes())
    forged = dataclasses.replace(forged, signature=forged.signature[::-1])
    with pytest.raises(MandateOfficeError, match="not accepted"):
        desk.office.sign(TENANT_A, forged)
    assert desk.gate.in_force(TENANT_A)[0] is None
    desk.office.decline(TENANT_A)
    with pytest.raises(MandateOfficeError, match="no standing permission waiting"):
        desk.office.sign(TENANT_A, desk.phone.sign(draft.to_bytes()))


def test_withdrawing_needs_no_signature_and_ends_the_permission(desk: Desk) -> None:
    desk.in_force()
    assert desk.office.withdraw(TENANT_A) == "m-test" and desk.gate.in_force(TENANT_A)[0] is None
    assert desk.office.withdraw(TENANT_A) is None


def test_the_page_sees_the_draft_and_then_the_running_total(desk: Desk) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    view = desk.office.view(TENANT_A)
    assert view["active"] is None and view["draft"]["budget"] == "USD 100.00"
    assert view["draft"]["boundary"]["fingerprint"] == draft.boundary_sha256[:12]
    rules = {item["rule"]: item["plain"] for item in view["draft"]["boundary"]["rules"]}
    assert rules["POST /accounts/acct-a/orders/*"].startswith("place an order on your account")
    assert rules["GET /catalogue/**"] == "look up parts in the supplier's catalogue"
    desk.office.sign(TENANT_A, desk.phone.sign(draft.to_bytes()))
    desk.gate.book.record(mandate_id="m-test", tenant="customer-a", chunk_id="c", order_digest="d" * 64, total_minor=8450)
    active = desk.office.view(TENANT_A)["active"]
    assert (active["spent"], active["left"], active["expired"]) == ("USD 84.50", "USD 15.50", False)
    assert desk.office.view(TENANT_A)["draft"] is None


def test_assessing_an_order_gives_the_customers_reasons(desk: Desk) -> None:
    assert desk.office.assess(TENANT_A, make_order()) is None
    desk.in_force()
    assert desk.office.assess(TENANT_A, make_order()) == {"inside": True, "reasons": []}
    outside = desk.office.assess(TENANT_A, make_order(quantity=40))
    assert outside is not None and not outside["inside"] and len(outside["reasons"]) == 2


def test_the_clerk_asks_the_gateway_only_for_orders_that_fit(desk: Desk) -> None:
    desk.offer(make_order())
    assert desk.office.approve_inside(TENANT_A) == [] and desk.approver.approved == []
    desk.in_force()
    desk.offer(make_order(quantity=40, quote_id="q_000002"), chunk_id="chunk-2")
    accepted = desk.office.approve_inside(TENANT_A)
    assert desk.approver.approved == [("job-a", "chunk-1", "tok-1")]
    approved, digest = accepted[0]
    assert (approved.sandbox, approved.chunk_id, approved.policy_version) == ("job-a", "chunk-1", 7)
    assert digest == make_order().digest()


def test_after_a_refusal_the_clerk_asks_again_only_once_the_sandbox_has_changed(desk: Desk) -> None:
    desk.in_force()
    desk.offer(make_order())
    desk.approver.refuse = GatewayError("permission_denied", "payer-signature: outside the signed boundary")
    assert desk.office.approve_inside(TENANT_A) == []
    desk.approver.refuse = None
    # Nothing about the sandbox changed, so asking again would only repeat the refusal.
    assert desk.office.approve_inside(TENANT_A) == [] and desk.approver.approved == []
    assert desk.ledger_path.read_text().count("mandate_order_refused") == 1
    # The shop put the sandbox's policy back: now it is worth asking once more.
    desk.policies.text = EFFECTIVE.replace("    - /tmp\n", "    - /tmp\n    - /var/tmp\n")
    accepted = desk.office.approve_inside(TENANT_A)
    assert [approved.chunk_id for approved, _ in accepted] == ["chunk-1"]


def test_a_refusal_stands_while_the_sandbox_policy_cannot_be_read(desk: Desk) -> None:
    desk.in_force()
    desk.offer(make_order())
    desk.approver.refuse = GatewayError("permission_denied", "payer-signature: order unknown")
    desk.policies.error = BoundaryError("the gateway did not answer")
    assert desk.office.approve_inside(TENANT_A) == []
    desk.approver.refuse = None
    assert desk.office.approve_inside(TENANT_A) == [] and desk.approver.approved == []


def test_boundary_rules_without_a_known_reading_are_shown_raw() -> None:
    text = "      - host: h\n        port: 1\n          - allow:\n              method: DELETE\n              path: /x\n"
    assert describe_boundary(text) == [{"rule": "DELETE /x", "plain": ""}]
    assert describe_boundary("") == []
