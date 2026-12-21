"""The payer's side: see what the agent wants to buy, sign it, close the route.

This service turns a pending OpenShell proposal into a statement a customer can
sign, files the signature where the gateway interceptor reads it, and then asks
the gateway to approve. It holds no special power: the approve call it makes is
the same one an operator can type, and the interceptor judges it the same way.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from countersign.baseline import rule_problems, rule_reaches_supplier
from countersign.config import Settings, Tenant
from countersign.gateway import GatewayClient, GatewayError, Proposal
from countersign.ledger import Ledger
from countersign.orders import format_money
from countersign.passkeys import PasskeyBinding
from countersign.routes import NotSignable, order_route_from_rule
from countersign.scope import ScopeError
from countersign.signing import (
    Envelope,
    PayerKey,
    SignatureError,
    b64url_encode,
    payer_key_from_jwk,
    verify_envelope,
)
from countersign.statements import OrderStatement, StatementError, build_statement, format_time
from countersign.storage import PayerKeyStore, SignatureStore, StorageError
from countersign.supplier.client import SupplierClient, SupplierClientError

KIND_PASSKEY = "passkey"
KIND_BROWSER_KEY = "browser key"
ORDERED_STATUS = "ordered"
ROUTE_POLL_SECONDS = 1.0
CLOSED_AFTER_USE = "used"
CLOSED_AFTER_TIMEOUT = "expired"


def device_kind(key: PayerKey) -> dict[str, str]:
    """How a device signs, in the words used on the page and in the evidence."""
    if key.passkey is None:
        return {"kind": KIND_BROWSER_KEY}
    return {
        "kind": KIND_PASSKEY,
        "origin": key.passkey.origin,
        "credential_id": key.passkey.credential_id,
    }


class ApprovalError(Exception):
    """The request cannot be carried out; the message is safe to show to the payer."""


@dataclass(frozen=True)
class PendingOrder:
    """A proposal the customer can sign, with the order it would place."""

    proposal: Proposal
    statement: OrderStatement

    def to_view(self) -> dict[str, Any]:
        order = self.statement.order
        return {
            "chunk_id": self.proposal.chunk_id,
            "sandbox": self.statement.sandbox,
            "rule_name": self.proposal.rule_name,
            "statement": b64url_encode(self.statement.to_bytes()),
            "order": order.to_dict(),
            "total": format_money(order.total_minor, order.currency),
            "route": self.statement.route.summary(),
            "agent_note": self.proposal.rationale,
            "gateway_check": self.proposal.validation_result,
            "expires_at": self.statement.expires_at,
        }


@dataclass(frozen=True)
class Unpayable:
    """A proposal that reaches the supplier but that no signature can approve."""

    proposal: Proposal
    reason: str

    def to_view(self) -> dict[str, Any]:
        return {
            "chunk_id": self.proposal.chunk_id,
            "rule_name": self.proposal.rule_name,
            "reason": self.reason,
            "agent_note": self.proposal.rationale,
        }


@dataclass(frozen=True)
class Approved:
    sandbox: str
    chunk_id: str
    rule_name: str
    policy_version: int
    policy_hash: str


class ApprovalService:
    def __init__(
        self,
        *,
        settings: Settings,
        gateway: GatewayClient,
        supplier: SupplierClient,
        keys: PayerKeyStore,
        signatures: SignatureStore,
        ledger: Ledger,
        sandboxes_of: Callable[[Tenant], Sequence[str]],
        clock: Callable[[], datetime],
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sandboxes_of = sandboxes_of
        self._settings = settings
        self._gateway = gateway
        self._supplier = supplier
        self._keys = keys
        self._signatures = signatures
        self._ledger = ledger
        self._clock = clock
        self._sleep = sleep

    def _classify(self, tenant: Tenant, proposal: Proposal) -> PendingOrder | Unpayable | None:
        """Sort a proposal: payable order, unpayable request, or not our business."""
        rule = proposal.rule
        if not rule_reaches_supplier(rule, tenant.supplier):
            return None
        if not rule_problems(rule, tenant.supplier, tenant.account):
            return None
        try:
            route = order_route_from_rule(rule, tenant, self._settings.agent_binaries)
            quote = self._supplier.quote(tenant.account, route.order_digest)
            statement = build_statement(
                tenant=tenant,
                sandbox=proposal.sandbox,
                chunk_id=proposal.chunk_id,
                review_token=proposal.review_token,
                route=route,
                order=quote.order,
                now=self._clock(),
                ttl_seconds=self._settings.statement_ttl_seconds,
            )
        except NotSignable as exc:
            return Unpayable(proposal, f"no signature can approve this: {exc}")
        except (SupplierClientError, StatementError) as exc:
            return Unpayable(proposal, f"the order behind this request cannot be shown: {exc}")
        if quote.status == ORDERED_STATUS:
            return Unpayable(proposal, "this quote has already been ordered")
        return PendingOrder(proposal, statement)

    def _sandboxes(self, tenant: Tenant) -> tuple[str, ...]:
        """Sandboxes that hold this customer's supplier credential."""
        try:
            return tuple(self._sandboxes_of(tenant))
        except ScopeError as exc:
            raise ApprovalError(f"the gateway could not list sandboxes: {exc}") from exc

    def _proposals(self, tenant: Tenant, status: str) -> list[Proposal]:
        try:
            return [
                proposal
                for sandbox in self._sandboxes(tenant)
                for proposal in self._gateway.proposals(sandbox, status)
            ]
        except GatewayError as exc:
            raise ApprovalError(f"the gateway could not list proposals: {exc.message}") from exc

    def pending(self, tenant: Tenant) -> tuple[tuple[PendingOrder, ...], tuple[Unpayable, ...]]:
        """Everything waiting for this customer, split into signable and not."""
        proposals = self._proposals(tenant, "pending")
        sorted_items = [self._classify(tenant, proposal) for proposal in proposals]
        payable = tuple(item for item in sorted_items if isinstance(item, PendingOrder))
        unpayable = tuple(item for item in sorted_items if isinstance(item, Unpayable))
        return payable, unpayable

    def check_enrollable(
        self, tenant: Tenant, jwk: Mapping[str, Any], passkey: PasskeyBinding | None = None
    ) -> None:
        """Raise unless this key could be enrolled now; called before an invite is used up."""
        try:
            key = payer_key_from_jwk(jwk, label="", enrolled_at="", passkey=passkey)
            if self._keys.find(tenant.name, key.key_id) is not None:
                raise ApprovalError("this key cannot be enrolled: this key is already enrolled")
        except (SignatureError, StorageError) as exc:
            raise ApprovalError(f"this key cannot be enrolled: {exc}") from exc

    def enroll(
        self,
        tenant: Tenant,
        jwk: Mapping[str, Any],
        label: str,
        passkey: PasskeyBinding | None = None,
    ) -> PayerKey:
        """Register a payer device's public key for one customer."""
        try:
            key = payer_key_from_jwk(
                jwk, label=label, enrolled_at=format_time(self._clock()), passkey=passkey
            )
            self._keys.enroll(tenant.name, key)
        except (SignatureError, StorageError) as exc:
            raise ApprovalError(f"this key cannot be enrolled: {exc}") from exc
        record = {"tenant": tenant.name, "key_id": key.key_id, "label": key.label}
        # The public key goes in the log so signatures can be re-checked from the log alone.
        public = {"kty": "EC", "crv": "P-256", "x": key.x, "y": key.y}
        self._ledger.append("enrollment", {**record, **device_kind(key), "public_key": public})
        return key

    def _checked_statement(self, tenant: Tenant, envelope: Envelope) -> OrderStatement:
        try:
            statement = OrderStatement.from_bytes(envelope.statement)
            key = self._keys.find(tenant.name, envelope.key_id)
            if key is None:
                raise ApprovalError("this device is not enrolled for this customer")
            verify_envelope(envelope, key)
        except (StatementError, SignatureError, StorageError) as exc:
            raise ApprovalError(f"the signature was not accepted: {exc}") from exc
        if statement.tenant != tenant.name or statement.sandbox not in self._sandboxes(tenant):
            raise ApprovalError("this statement belongs to another customer")
        if statement.expired(self._clock()):
            raise ApprovalError("this statement has expired; reload and sign again")
        return statement

    def submit(self, tenant: Tenant, envelope: Envelope) -> Approved:
        """File a signature and ask the gateway to approve the proposal."""
        statement = self._checked_statement(tenant, envelope)
        pending = [p for p in self._proposals(tenant, "pending") if p.chunk_id == statement.chunk_id]
        if not pending or pending[0].sandbox != statement.sandbox:
            raise ApprovalError("this request is no longer pending")
        proposal = pending[0]
        try:
            self._signatures.put(statement.chunk_id, envelope)
        except StorageError as exc:
            raise ApprovalError(f"the signature could not be stored: {exc}") from exc
        order = statement.order
        self._ledger.append(
            "signature",
            {
                "tenant": tenant.name,
                "chunk_id": statement.chunk_id,
                "order_digest": statement.route.order_digest,
                "total": format_money(order.total_minor, order.currency),
                # scheme, key id, statement and signature: all a third party needs to re-check
                **envelope.to_dict(),
            },
        )
        try:
            version, policy_hash = self._gateway.approve(
                statement.sandbox, statement.chunk_id, statement.review_token
            )
        except GatewayError as exc:
            raise ApprovalError(f"the gateway refused the approval: {exc.message}") from exc
        return Approved(
            statement.sandbox, statement.chunk_id, proposal.rule_name, version, policy_hash
        )

    def reject(self, tenant: Tenant, chunk_id: str, reason: str) -> None:
        """Turn a request down; the reason is passed back to the agent."""
        found = [p for p in self._proposals(tenant, "pending") if p.chunk_id == chunk_id]
        if not found:
            raise ApprovalError("this request is no longer pending")
        try:
            self._gateway.reject(found[0].sandbox, chunk_id, reason)
        except GatewayError as exc:
            raise ApprovalError(f"the gateway could not record the rejection: {exc.message}") from exc
        self._ledger.append("rejection", {"tenant": tenant.name, "chunk_id": chunk_id, "reason": reason})

    def close_route(self, tenant: Tenant, approved: Approved, order_digest: str) -> str:
        """Remove the route once the order is placed, or when its time is up."""
        deadline = time.monotonic() + self._settings.route_ttl_seconds
        outcome = CLOSED_AFTER_TIMEOUT
        while time.monotonic() < deadline:
            try:
                if self._supplier.quote(tenant.account, order_digest).status == ORDERED_STATUS:
                    outcome = CLOSED_AFTER_USE
                    break
            except SupplierClientError:
                pass  # keep waiting; the route still closes at the deadline
            self._sleep(ROUTE_POLL_SECONDS)
        try:
            self._gateway.remove_rule(approved.sandbox, approved.rule_name)
        except GatewayError as exc:
            raise ApprovalError(f"the route could not be closed: {exc.message}") from exc
        self._ledger.append(
            "route_closed",
            {"tenant": tenant.name, "rule_name": approved.rule_name, "outcome": outcome},
        )
        return outcome
