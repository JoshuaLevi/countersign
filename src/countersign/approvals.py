"""The cardholder's side: see what the agent wants to charge, sign it, close the route.

This service turns a pending OpenShell proposal into a statement the owner of
the card can sign. A no withdraws the draft at Stripe, and a route closes once
the card was charged.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from countersign.approval_desk import (
    CLOSED_AFTER_TIMEOUT,
    CLOSED_AFTER_USE,
    PENDING,
    ROUTE_POLL_SECONDS,
    ApprovalDesk,
    ApprovalError,
    Approved,
    Counter,
    Proposals,
    Unsignable,
    Waiting,
)
from countersign.charges import Charge, format_money
from countersign.config import Tenant
from countersign.drafts import STRIPE_UNREACHABLE, UNKNOWN_PAYMENT, Drafts
from countersign.gateway import Proposal
from countersign.moments import format_time
from countersign.reach import rule_reaches
from countersign.routes import NotSignable, charge_route
from countersign.signing import Envelope, b64url_encode
from countersign.statements import ChargeStatement, StatementError, build_statement
from countersign.storage import Refusal, RefusalStore, StorageError
from countersign.stripe.payments import CANCELED, VISIT_KEY
from countersign.verdicts import Refused

__all__ = [
    "PENDING",
    "ApprovalError",
    "ApprovalService",
    "Approved",
    "Counter",
    "PendingCharge",
    "Proposals",
    "Unsignable",
]

# An open route is watched in the guard's log, which costs nothing. Stripe is asked when the
# guard let the charge out, and now and then in case that log is lost.
FOLLOW_SECONDS = 30.0
SLOW_POLL_SECONDS = 300.0
CLOSED_WITHOUT_BILL = "void"
NO_DRAFT = "none"
DRAFT_WITHDRAWN = "withdrawn"


@dataclass(frozen=True)
class PendingCharge(Waiting[ChargeStatement]):
    """A proposal the customer can sign, with the charge it would make possible."""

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


class ApprovalService(ApprovalDesk[ChargeStatement, PendingCharge]):
    def __init__(
        self,
        counter: Counter,
        *,
        drafts: Drafts,
        refusals: RefusalStore,
        let_through: Callable[[str], str],
    ) -> None:
        super().__init__(counter)
        self._drafts = drafts
        self._refusals = refusals
        self._let_through = let_through  # when the guard last let a payment's charge out, or ""

    def _read(self, data: bytes) -> ChargeStatement:
        return ChargeStatement.from_bytes(data)

    def _payment_of(self, proposal: Proposal) -> str:
        """The one payment this proposal is about; raises ``NotSignable`` otherwise."""
        settings = self._settings
        return charge_route(proposal.rule, settings.processor, settings.agent_binaries).payment_id

    def _classify(self, tenant: Tenant, proposal: Proposal) -> PendingCharge | Unsignable | None:
        """Raises ``Refused`` while Stripe cannot be read: that says nothing about what is waiting."""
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
            return Unsignable(proposal, f"no signature can approve this: {exc}")
        except (Refused, StatementError) as exc:
            if isinstance(exc, Refused) and exc.code == STRIPE_UNREACHABLE:
                raise
            return Unsignable(proposal, f"the charge behind this request cannot be shown: {exc}")
        return PendingCharge(proposal, statement)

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
        proposal, charge = self._answered(tenant, statement), statement.charge
        self._check_payment(proposal, charge)
        record = {
            "tenant": tenant.name,
            "payment_id": charge.payment_id,
            "chunk_id": statement.chunk_id,
            "total": format_money(charge.amount_minor, charge.currency),
        }
        return self._open(statement, envelope, proposal, "signature", record)

    def reject(self, tenant: Tenant, chunk_id: str, reason: str) -> None:
        """Turn a request down. The agent gets the reason, and the draft is withdrawn at Stripe.

        The no is written down first. Whatever fails after that, no standing permission will let this
        bill, or a smaller one for the same visit, through without a question.
        """
        proposal = self._waiting(tenant, chunk_id)
        payment_id = self._remember_no(tenant, proposal)
        self._turn_down(proposal, reason)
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
            if self._worth_asking(approved.about, now, asked):
                asked = now
                if settled := self._settled(tenant, approved.about):
                    outcome = settled
                    break
            self._sleep(ROUTE_POLL_SECONDS)
        self._close(approved, {"tenant": tenant.name, "payment_id": approved.about, "outcome": outcome})
        return outcome
