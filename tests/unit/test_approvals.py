"""The payer-side service, with a fake gateway and a fake supplier."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.approvals import ApprovalError, ApprovalService, Approved
from countersign.gateway import GatewayError, Proposal
from countersign.ledger import Ledger, verify
from countersign.signing import SoftwareSigner
from countersign.storage import PayerKeyStore, SignatureStore
from countersign.supplier.client import QuoteView, SupplierClientError

from .factories import SUPPLIER, TENANT_A, TENANT_B, make_order, make_settings, order_rule

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
ENFORCE = "NETWORK_ENFORCEMENT_MODE_ENFORCE"


def proposal(rule: dict[str, Any], chunk_id: str = "chunk-1", status: str = "pending") -> Proposal:
    return Proposal(chunk_id=chunk_id, sandbox="job-a", status=status, rule_name=rule.get("name", "r"),
                    rule=rule, rationale="Order the laptop parts for ticket 1001.", review_token="tok-1",
                    validation_result="prover: no new findings", security_notes="")


class FakeGateway:
    def __init__(self) -> None:
        self.items: list[Proposal] = []
        self.approved: list[tuple[str, str, str]] = []
        self.rejected: list[tuple[str, str, str]] = []
        self.removed: list[tuple[str, str]] = []
        self.refuse_with: GatewayError | None = None

    def proposals(self, sandbox: str, status: str = "pending") -> tuple[Proposal, ...]:
        return tuple(p for p in self.items if p.sandbox == sandbox and (not status or p.status == status))

    def proposal(self, sandbox: str, chunk_id: str) -> Proposal | None:
        return next((p for p in self.proposals(sandbox, "") if p.chunk_id == chunk_id), None)

    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]:
        if self.refuse_with is not None:
            raise self.refuse_with
        self.approved.append((sandbox, chunk_id, review_token))
        return 7, "hash7"

    def reject(self, sandbox: str, chunk_id: str, reason: str) -> None:
        self.rejected.append((sandbox, chunk_id, reason))

    def remove_rule(self, sandbox: str, rule_name: str) -> None:
        self.removed.append((sandbox, rule_name))


class FakeSupplier:
    def __init__(self) -> None:
        self.quotes: dict[str, QuoteView] = {}

    def add(self, order: Any, status: str = "open") -> None:
        self.quotes[order.digest()] = QuoteView(order, status)

    def quote(self, account: str, digest: str) -> QuoteView:
        view = self.quotes.get(digest)
        if view is None or view.order.account != account:
            raise SupplierClientError("supplier answered HTTP 404")
        return view


class Desk:
    def __init__(self, tmp_path: Path, sandboxes: dict[str, tuple[str, ...]] | None = None) -> None:
        self.sandboxes = sandboxes or {}
        self.now = NOW
        self.gateway = FakeGateway()
        self.supplier = FakeSupplier()
        self.signatures = SignatureStore(tmp_path / "signatures")
        self.ledger_path = tmp_path / "ledger-payer.jsonl"
        settings = dataclasses.replace(make_settings(tmp_path), route_ttl_seconds=1)
        self.service = ApprovalService(
            settings=settings, gateway=self.gateway, supplier=self.supplier,  # type: ignore[arg-type]
            keys=PayerKeyStore(tmp_path / "payers"), signatures=self.signatures,
            ledger=Ledger(self.ledger_path), clock=lambda: self.now, sleep=lambda _: None,
            sandboxes_of=lambda tenant: self.sandboxes.get(tenant.name, (tenant.sandbox,)),
        )
        self.phone = SoftwareSigner.generate()
        self.service.enroll(TENANT_A, self.phone.public_jwk(), "customer phone")

    def offer(self, order: Any, chunk_id: str = "chunk-1") -> None:
        self.supplier.add(order)
        self.gateway.items.append(proposal(order_rule(order), chunk_id))


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def test_pending_shows_the_suppliers_order_not_the_agents_story(desk: Desk) -> None:
    order = make_order()
    desk.offer(order)
    payable, unpayable = desk.service.pending(TENANT_A)
    assert unpayable == () and len(payable) == 1
    view = payable[0].to_view()
    assert view["total"] == "USD 84.50"
    assert view["order"]["items"][0]["name"] == "Laptop SSD 1 TB, performance"
    assert view["order"]["delivery_address"] == "Brightside Dental, 12 Dock Street"
    assert view["agent_note"] == "Order the laptop parts for ticket 1001."
    assert payable[0].statement.review_token == "tok-1"
    assert view["sandbox"] == payable[0].statement.sandbox != ""


def test_proposals_for_other_hosts_and_harmless_reads_are_not_shown(desk: Desk) -> None:
    desk.gateway.items.append(proposal({"endpoints": [{"host": "pypi.org", "port": 443, "protocol": "rest"}]}))
    desk.gateway.items.append(proposal({"endpoints": [{
        "host": SUPPLIER.host, "port": SUPPLIER.port, "protocol": "rest", "enforcement": ENFORCE,
        "rules": [{"allow": {"method": "GET", "path": "/catalogue/parts/*"}}]}]}, "chunk-2"))
    assert desk.service.pending(TENANT_A) == ((), ())


def test_wildcard_request_is_listed_as_unpayable(desk: Desk) -> None:
    rule = order_rule(make_order())
    rule["endpoints"][0]["rules"][0]["allow"]["path"] = "/accounts/acct-a/orders/*"
    desk.gateway.items.append(proposal(rule))
    payable, unpayable = desk.service.pending(TENANT_A)
    assert payable == () and "no signature can approve" in unpayable[0].reason
    assert unpayable[0].to_view()["chunk_id"] == "chunk-1"


def test_request_without_a_real_quote_is_unpayable(desk: Desk) -> None:
    desk.gateway.items.append(proposal(order_rule(make_order())))  # supplier knows no such quote
    payable, unpayable = desk.service.pending(TENANT_A)
    assert payable == () and "cannot be shown" in unpayable[0].reason


def test_already_ordered_quote_is_unpayable(desk: Desk) -> None:
    order = make_order()
    desk.supplier.add(order, status="ordered")
    desk.gateway.items.append(proposal(order_rule(order)))
    assert "already been ordered" in desk.service.pending(TENANT_A)[1][0].reason


def test_signing_files_the_signature_and_asks_the_gateway(desk: Desk) -> None:
    desk.offer(make_order())
    pending = desk.service.pending(TENANT_A)[0][0]
    approved = desk.service.submit(TENANT_A, desk.phone.sign(pending.statement.to_bytes()))
    assert approved == Approved("job-a", "chunk-1", pending.proposal.rule_name, 7, "hash7")
    assert desk.gateway.approved == [("job-a", "chunk-1", "tok-1")]
    assert desk.signatures.get("chunk-1") is not None
    assert verify(desk.ledger_path).ok


def test_gateway_refusal_is_reported_to_the_payer(desk: Desk) -> None:
    desk.offer(make_order())
    pending = desk.service.pending(TENANT_A)[0][0]
    desk.gateway.refuse_with = GatewayError("PERMISSION_DENIED", "payer-signature: signature expired")
    with pytest.raises(ApprovalError, match="signature expired"):
        desk.service.submit(TENANT_A, desk.phone.sign(pending.statement.to_bytes()))


def test_unenrolled_device_cannot_submit(desk: Desk) -> None:
    desk.offer(make_order())
    pending = desk.service.pending(TENANT_A)[0][0]
    stranger = SoftwareSigner.generate()
    with pytest.raises(ApprovalError, match="not enrolled"):
        desk.service.submit(TENANT_A, stranger.sign(pending.statement.to_bytes()))
    assert desk.gateway.approved == []


def test_statement_of_another_customer_is_refused(desk: Desk) -> None:
    desk.offer(make_order())
    pending = desk.service.pending(TENANT_A)[0][0]
    desk.service.enroll(TENANT_B, desk.phone.public_jwk(), "same phone, other customer")
    with pytest.raises(ApprovalError, match="another customer"):
        desk.service.submit(TENANT_B, desk.phone.sign(pending.statement.to_bytes()))


def test_expired_or_withdrawn_requests_are_refused(desk: Desk) -> None:
    desk.offer(make_order())
    pending = desk.service.pending(TENANT_A)[0][0]
    envelope = desk.phone.sign(pending.statement.to_bytes())
    desk.now = NOW + timedelta(seconds=601)
    with pytest.raises(ApprovalError, match="expired"):
        desk.service.submit(TENANT_A, envelope)
    desk.now = NOW
    desk.gateway.items.clear()
    with pytest.raises(ApprovalError, match="no longer pending"):
        desk.service.submit(TENANT_A, envelope)


def test_garbage_envelopes_are_refused(desk: Desk) -> None:
    with pytest.raises(ApprovalError, match="not accepted"):
        desk.service.submit(TENANT_A, desk.phone.sign(b"not a statement"))


def test_enrolling_the_same_key_twice_is_refused(desk: Desk) -> None:
    with pytest.raises(ApprovalError, match="already enrolled"):
        desk.service.enroll(TENANT_A, desk.phone.public_jwk(), "again")
    with pytest.raises(ApprovalError):
        desk.service.enroll(TENANT_A, {"kty": "RSA"}, "wrong kind")


def test_rejecting_passes_the_reason_to_the_gateway(desk: Desk) -> None:
    desk.offer(make_order())
    desk.service.reject(TENANT_A, "chunk-1", "40 units is not what we agreed")
    assert desk.gateway.rejected == [("job-a", "chunk-1", "40 units is not what we agreed")]
    with pytest.raises(ApprovalError, match="no longer pending"):
        desk.service.reject(TENANT_A, "never-proposed", "x")


def test_orders_from_every_sandbox_of_the_customer_are_shown(tmp_path: Path) -> None:
    desk = Desk(tmp_path, sandboxes={"customer-a": ("job-a", "oc-18fuzgm65eke4gml")})
    order = make_order()
    desk.supplier.add(order)
    desk.gateway.items.append(
        dataclasses.replace(proposal(order_rule(order), "chunk-9"), sandbox="oc-18fuzgm65eke4gml")
    )
    pending = desk.service.pending(TENANT_A)[0][0]
    assert pending.statement.sandbox == "oc-18fuzgm65eke4gml"
    approved = desk.service.submit(TENANT_A, desk.phone.sign(pending.statement.to_bytes()))
    assert approved.sandbox == "oc-18fuzgm65eke4gml"
    assert desk.gateway.approved == [("oc-18fuzgm65eke4gml", "chunk-9", "tok-1")]


def test_route_is_closed_after_the_order_is_placed(desk: Desk) -> None:
    order = make_order()
    desk.offer(order)
    desk.supplier.add(order, status="ordered")
    approved = Approved("job-a", "chunk-1", "order_rule", 7, "hash7")
    assert desk.service.close_route(TENANT_A, approved, order.digest()) == "used"
    assert desk.gateway.removed == [("job-a", "order_rule")]


def test_unused_route_is_closed_when_its_time_is_up(desk: Desk) -> None:
    order = make_order()
    desk.offer(order)
    approved = Approved("job-a", "chunk-1", "order_rule", 7, "hash7")
    assert desk.service.close_route(TENANT_A, approved, order.digest()) == "expired"
    assert desk.gateway.removed == [("job-a", "order_rule")]
