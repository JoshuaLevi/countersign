"""Whose yes it is, at a service other than Stripe: see one request in plain words, sign it, close the route.

The words come from the settings and are part of what gets signed. The agent's
own note is shown next to them, as a claim, and is never part of the yes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from countersign.approval_desk import (
    CLOSED_AFTER_TIMEOUT,
    CLOSED_AFTER_USE,
    ROUTE_POLL_SECONDS,
    ApprovalDesk,
    ApprovalError,
    Approved,
    Counter,
    Unsignable,
    Waiting,
)
from countersign.config import Tenant
from countersign.gateway import Proposal
from countersign.reach import rule_reaches
from countersign.request_decisions import words_for
from countersign.request_statements import RequestStatement, build_request_statement
from countersign.routes import NotSignable, request_route
from countersign.signing import Envelope, b64url_encode
from countersign.statements import StatementError

# The answer still has to come back over the route, so it stays a moment after the request went out.
ANSWER_SECONDS = 3.0


@dataclass(frozen=True)
class PendingRequest(Waiting[RequestStatement]):
    """A proposal that its owner can sign, with what it would do."""

    def to_view(self) -> dict[str, Any]:
        return {
            "chunk_id": self.proposal.chunk_id,
            "sandbox": self.statement.sandbox,
            "rule_name": self.proposal.rule_name,
            "statement": b64url_encode(self.statement.to_bytes()),
            "says": self.statement.says,
            "route": self.statement.route.summary(),
            "agent_note": self.proposal.rationale,
            "gateway_check": self.proposal.validation_result,
            "expires_at": self.statement.expires_at,
        }


class RequestApprovals(ApprovalDesk[RequestStatement, PendingRequest]):
    def __init__(self, counter: Counter, *, let_through: Callable[[str], str]) -> None:
        super().__init__(counter)
        self._let_through = let_through  # when the guard last let this request out, or ""

    def _read(self, data: bytes) -> RequestStatement:
        return RequestStatement.from_bytes(data)

    def _statement(self, tenant: Tenant, proposal: Proposal) -> RequestStatement:
        route = request_route(proposal.rule, self._settings)
        return build_request_statement(
            tenant=tenant, sandbox=proposal.sandbox, chunk_id=proposal.chunk_id, review_token=proposal.review_token,
            route=route, says=words_for(self._settings, route), now=self._clock(),
            ttl_seconds=self._settings.statement_ttl_seconds,
        )  # fmt: skip

    def _classify(self, tenant: Tenant, proposal: Proposal) -> PendingRequest | Unsignable | None:
        if not rule_reaches(proposal.rule, self._settings):
            return None
        try:
            return PendingRequest(proposal, self._statement(tenant, proposal))
        except (NotSignable, StatementError) as exc:
            return Unsignable(proposal, f"no signature can approve this: {exc}")

    def submit(self, tenant: Tenant, envelope: Envelope) -> Approved:
        """File a signature and ask the gateway to approve the proposal it covers."""
        statement = self._checked(tenant, envelope)
        proposal = self._answered(tenant, statement)
        try:
            asked = request_route(proposal.rule, self._settings)
        except NotSignable as exc:
            raise ApprovalError(f"no signature can approve this: {exc}") from exc
        if asked != statement.route:
            raise ApprovalError("this signature is about another request")
        if statement.says != words_for(self._settings, asked):
            raise ApprovalError("this request is described in other words now; reload the page and read it again")
        record = {
            "tenant": tenant.name, "request_id": statement.about, "chunk_id": statement.chunk_id,
            "says": statement.says,
        }  # fmt: skip
        return self._open(statement, envelope, proposal, "request_signature", record)

    def reject(self, tenant: Tenant, chunk_id: str, reason: str) -> None:
        """Turn a request down. The agent gets the reason."""
        proposal = self._waiting(tenant, chunk_id)
        self._turn_down(proposal, reason)
        try:
            says = words_for(self._settings, request_route(proposal.rule, self._settings))
        except NotSignable:
            says = ""
        record = {"tenant": tenant.name, "chunk_id": chunk_id, "says": says, "reason": reason}
        self._ledger.append("request_rejection", record)

    def close_route(self, tenant: Tenant, approved: Approved) -> str:
        """Remove the route shortly after its one use, or when its time is up."""
        opened = self._clock()
        closes = approved.closes_at(opened, self._settings.route_ttl_seconds)
        outcome = CLOSED_AFTER_TIMEOUT
        while self._clock() < closes:
            left = self._let_through(approved.about)
            if left and datetime.fromisoformat(left) >= opened:
                outcome = CLOSED_AFTER_USE
                self._sleep(ANSWER_SECONDS)
                break
            self._sleep(ROUTE_POLL_SECONDS)
        self._close(approved, {"tenant": tenant.name, "request_id": approved.about, "outcome": outcome})
        return outcome
