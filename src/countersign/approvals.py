"""The cardholder's side: see what the agent wants to charge, sign it, close the route.

This service turns a pending OpenShell proposal into a statement the owner of
the card can sign, files the signature where the interceptor and the guard read
it, and then asks the gateway to approve. It holds no special power: the approve
call it makes is the one an operator can type, and it is judged the same way.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from countersign.charges import Charge, format_money
from countersign.config import Settings, Tenant
from countersign.drafts import STRIPE_UNREACHABLE, UNKNOWN_PAYMENT, Drafts
from countersign.gateway import NOT_FOUND, GatewayError, Proposal
from countersign.ledger import Ledger
from countersign.moments import format_time
from countersign.reach import rule_reaches
from countersign.routes import NotSignable, charge_route
from countersign.scope import ScopeError
from countersign.signing import Envelope, SignatureError, b64url_encode, verify_envelope
from countersign.statements import ChargeStatement, StatementError, build_statement
from countersign.storage import PayerKeyStore, Refusal, RefusalStore, SignatureStore, StorageError
from countersign.stripe.payments import CANCELED, VISIT_KEY
from countersign.verdicts import Refused

PENDING = "pending"
# An open route is watched in the guard's log, which costs nothing. Stripe is asked when the
# guard let the charge out, and now and then in case that log is lost.
ROUTE_POLL_SECONDS = 1.0
FOLLOW_SECONDS = 30.0
SLOW_POLL_SECONDS = 300.0
CLOSED_AFTER_USE = "used"
CLOSED_AFTER_TIMEOUT = "expired"
CLOSED_WITHOUT_BILL = "void"
NO_DRAFT = "none"
DRAFT_WITHDRAWN = "withdrawn"


class ApprovalError(Exception):
    """The request cannot be carried out; the message is safe to show to the customer."""


class Proposals(Protocol):
    """The part of the gateway this service talks to."""

    def proposals(self, sandbox: str, status: str = PENDING) -> tuple[Proposal, ...]: ...
    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]: ...
    def reject(self, sandbox: str, chunk_id: str, reason: str) -> None: ...
    def remove_rule(self, sandbox: str, rule_name: str) -> None: ...


@dataclass(frozen=True)
class PendingCharge:
    """A proposal the customer can sign, with the charge it would make possible."""

    proposal: Proposal
    statement: ChargeStatement

    def to_view(self) -> dict[str, Any]:
        charge = self.statement.charge
        return {
            "chunk_id": self.proposal.chunk_id,
            "sandbox": self.statement.sandbox,
            "rule_name": self.proposal.rule_name,
            "payment_id": charge.payment_id,
            "statement": b64url_encode(self.statement.to_bytes()),
            "total": format_money(charge.amount_minor, charge.currency),
            "route": self.statement.route.summary(),
            "agent_note": self.proposal.rationale,
            "gateway_check": self.proposal.validation_result,
            "expires_at": self.statement.expires_at,
        }


@dataclass(frozen=True)
class Unpayable:
    """A proposal that reaches Stripe but that no signature can approve."""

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
    """An open route: one payment can now be charged, once."""

    sandbox: str
    chunk_id: str
    rule_name: str
    policy_version: int
    policy_hash: str
    payment_id: str
    today_only: bool = False  # it counts in a daily limit, so it closes with the day

    def closes_at(self, opened: datetime, ttl_seconds: int) -> datetime:
        latest = opened + timedelta(seconds=ttl_seconds)
        if not self.today_only:
            return latest
        midnight = datetime.combine(opened.astimezone(UTC).date() + timedelta(days=1), datetime.min.time(), UTC)
        return min(latest, midnight)


class ApprovalService:
    def __init__(
        self,
        *,
        settings: Settings,
        gateway: Proposals,
        drafts: Drafts,
        keys: PayerKeyStore,
        signatures: SignatureStore,
        refusals: RefusalStore,
        ledger: Ledger,
        sandboxes_of: Callable[[Tenant], Sequence[str]],
        clock: Callable[[], datetime],
        let_through: Callable[[str], str],
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        self._gateway = gateway
        self._drafts = drafts
        self._keys = keys
        self._signatures = signatures
        self._refusals = refusals
        self._ledger = ledger
        self._sandboxes_of = sandboxes_of
        self._clock = clock
        self._let_through = let_through  # when the guard last let a payment's charge out, or ""
        self._sleep = sleep

    def _payment_of(self, proposal: Proposal) -> str:
        """The one payment this proposal is about; raises ``NotSignable`` otherwise."""
        settings = self._settings
        return charge_route(proposal.rule, settings.processor, settings.agent_binaries).payment_id

    def _classify(self, tenant: Tenant, proposal: Proposal) -> PendingCharge | Unpayable | None:
        """Sort a proposal: one charge, something nobody can sign, or not our business."""
        settings = self._settings
        if not rule_reaches(proposal.rule, settings):
            return None
        try:
            route = charge_route(proposal.rule, settings.processor, settings.agent_binaries)
            statement = build_statement(
                tenant=tenant,
                sandbox=proposal.sandbox,
                chunk_id=proposal.chunk_id,
                review_token=proposal.review_token,
                route=route,
                charge=self._drafts.waiting(tenant, route.payment_id),
                now=self._clock(),
                ttl_seconds=settings.statement_ttl_seconds,
            )
        except NotSignable as exc:
            return Unpayable(proposal, f"no signature can approve this: {exc}")
        except (Refused, StatementError) as exc:
            if isinstance(exc, Refused) and exc.code == STRIPE_UNREACHABLE:
                raise
            return Unpayable(proposal, f"the charge behind this request cannot be shown: {exc}")
        return PendingCharge(proposal, statement)

    def _waiting_in(self, sandbox: str) -> Sequence[Proposal]:
        try:
            return self._gateway.proposals(sandbox, PENDING)
        except GatewayError as exc:
            if exc.code == NOT_FOUND:
                return ()  # removed since the list of sandboxes was made
            raise

    def _proposals(self, tenant: Tenant) -> list[Proposal]:
        """What waits in the sandboxes that hold this customer's key."""
        try:
            return [p for sandbox in self._sandboxes_of(tenant) for p in self._waiting_in(sandbox)]
        except (GatewayError, ScopeError) as exc:
            raise ApprovalError(f"the gateway could not list what is waiting: {exc}") from exc

    def pending(
        self, tenant: Tenant, skip: Collection[str] = ()
    ) -> tuple[tuple[PendingCharge, ...], tuple[Unpayable, ...]]:
        """What waits for this customer, split into signable and not. Requests in ``skip`` are not read.

        Raises ``Refused`` while Stripe cannot be read: that says nothing about what is waiting.
        """
        waiting = [proposal for proposal in self._proposals(tenant) if proposal.chunk_id not in skip]
        items = [self._classify(tenant, proposal) for proposal in waiting]
        payable = tuple(item for item in items if isinstance(item, PendingCharge))
        unpayable = tuple(item for item in items if isinstance(item, Unpayable))
        return payable, unpayable

    def _waiting(self, tenant: Tenant, chunk_id: str) -> Proposal:
        found = next((p for p in self._proposals(tenant) if p.chunk_id == chunk_id), None)
        if found is None:
            raise ApprovalError("this request is no longer waiting")
        return found

    def _checked(self, tenant: Tenant, envelope: Envelope) -> ChargeStatement:
        try:
            statement = ChargeStatement.from_bytes(envelope.statement)
            key = self._keys.find(tenant.name, envelope.key_id)
            if key is None:
                raise ApprovalError("this device is not set up to sign for this card")
            verify_envelope(envelope, key)
        except (StatementError, SignatureError, StorageError) as exc:
            raise ApprovalError(f"the signature was not accepted: {exc}") from exc
        if statement.tenant != tenant.name:
            raise ApprovalError("this statement belongs to another customer")
        if statement.expired(self._clock()):
            raise ApprovalError("this statement has expired; reload the page and sign again")
        return statement

    def _check_payment(self, proposal: Proposal, charge: Charge) -> None:
        """A signature is filed under its payment, so that has to be the one that was asked about."""
        try:
            asked = self._payment_of(proposal)
        except NotSignable as exc:
            raise ApprovalError(f"no signature can approve this: {exc}") from exc
        if asked != charge.payment_id:
            raise ApprovalError("this signature is about another payment")

    def submit(self, tenant: Tenant, envelope: Envelope) -> Approved:
        """File a signature and ask the gateway to approve the proposal it covers."""
        statement = self._checked(tenant, envelope)
        proposal = self._waiting(tenant, statement.chunk_id)
        if proposal.sandbox != statement.sandbox:
            raise ApprovalError("this request is no longer waiting")
        charge = statement.charge
        self._check_payment(proposal, charge)
        try:
            self._signatures.put(charge.payment_id, envelope)
        except StorageError as exc:
            raise ApprovalError(f"the signature could not be stored: {exc}") from exc
        self._ledger.append(
            "signature",
            {
                "tenant": tenant.name,
                "payment_id": charge.payment_id,
                "chunk_id": statement.chunk_id,
                "total": format_money(charge.amount_minor, charge.currency),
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
            statement.sandbox, statement.chunk_id, proposal.rule_name, version, policy_hash,
            charge.payment_id,
        )  # fmt: skip

    def reject(self, tenant: Tenant, chunk_id: str, reason: str) -> None:
        """Turn a request down. The agent gets the reason, and the draft is withdrawn at Stripe.

        The no is written down first. Whatever fails after that, no standing permission will let this
        bill, or a smaller one for the same visit, through without a question.
        """
        proposal = self._waiting(tenant, chunk_id)
        payment_id = self._remember_no(tenant, proposal)
        try:
            self._gateway.reject(proposal.sandbox, chunk_id, reason)
        except GatewayError as exc:
            raise ApprovalError(f"the gateway could not record the refusal: {exc.message}") from exc
        draft = self._withdraw(tenant, payment_id) if payment_id else NO_DRAFT
        self._ledger.append(
            "rejection",
            {
                "tenant": tenant.name, "chunk_id": chunk_id, "payment_id": payment_id,
                "reason": reason, "draft": draft,
            },
        )  # fmt: skip

    def _remember_no(self, tenant: Tenant, proposal: Proposal) -> str:
        """Keep the refused payment and its visit; empty when the request was not about one payment."""
        try:
            payment_id = self._payment_of(proposal)
        except NotSignable:
            return ""
        try:
            draft = self._drafts.own(tenant, payment_id)
            customer, visit = draft.customer, draft.metadata.get(VISIT_KEY, "")
        except Refused:
            customer = visit = ""  # Stripe is away, or it is not their payment; the no still counts for this one
        try:
            self._refusals.add(tenant.name, Refusal(payment_id, customer, visit, format_time(self._clock())))
        except StorageError as exc:
            raise ApprovalError(f"the refusal could not be stored: {exc}") from exc
        return payment_id

    def _withdraw(self, tenant: Tenant, payment_id: str) -> str:
        """The refusal already stands; withdrawing the draft makes sure it can never be charged."""
        try:
            self._drafts.withdraw(tenant, payment_id)
        except Refused as refused:
            return refused.reason
        return DRAFT_WITHDRAWN

    def _settled(self, tenant: Tenant, payment_id: str) -> str:
        """Why nobody needs the route any more: charged, or a bill that can never be. Empty while it may still be."""
        try:
            payment = self._drafts.own(tenant, payment_id)
        except Refused as refused:
            # Any other trouble says nothing about the bill; the route still closes when its time is up.
            return CLOSED_WITHOUT_BILL if refused.code == UNKNOWN_PAYMENT else ""
        if payment.paid:
            return CLOSED_AFTER_USE
        return CLOSED_WITHOUT_BILL if payment.status == CANCELED else ""

    def _worth_asking(self, payment_id: str, now: float, asked: float) -> bool:
        """Stripe has news shortly after the guard let the charge out, and hardly ever otherwise."""
        if now - asked >= SLOW_POLL_SECONDS:
            return True
        left = self._let_through(payment_id)
        return bool(left) and now - datetime.fromisoformat(left).timestamp() < FOLLOW_SECONDS

    def close_route(self, tenant: Tenant, approved: Approved) -> str:
        """Remove the route once the card was charged, the bill is gone, or its time is up."""
        closes = approved.closes_at(self._clock(), self._settings.route_ttl_seconds).timestamp()
        asked, outcome = float("-inf"), CLOSED_AFTER_TIMEOUT
        while (now := self._clock().timestamp()) < closes:
            if self._worth_asking(approved.payment_id, now, asked):
                asked = now
                if settled := self._settled(tenant, approved.payment_id):
                    outcome = settled
                    break
            self._sleep(ROUTE_POLL_SECONDS)
        try:
            self._gateway.remove_rule(approved.sandbox, approved.rule_name)
        except GatewayError as exc:
            raise ApprovalError(f"the route could not be closed: {exc.message}") from exc
        self._ledger.append(
            "route_closed",
            {
                "tenant": tenant.name, "payment_id": approved.payment_id,
                "rule_name": approved.rule_name, "outcome": outcome,
            },
        )  # fmt: skip
        return outcome
