"""What approving a charge and approving any other request have in common.

A desk reads what waits at the gateway, checks a signature that comes in, files
it where the interceptor and the guard read it, and then asks the gateway to
approve. It holds no special power: the approve call it makes is the one an
operator can type, and it is judged the same way.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from countersign.config import Settings, Tenant
from countersign.evidence import Statement
from countersign.gateway import NOT_FOUND, GatewayError, Proposal
from countersign.ledger import Ledger
from countersign.scope import ScopeError
from countersign.signing import Envelope, SignatureError, verify_envelope
from countersign.statements import StatementError
from countersign.storage import PayerKeyStore, SignatureStore, StorageError

PENDING = "pending"
ROUTE_POLL_SECONDS = 1.0
CLOSED_AFTER_USE = "used"
CLOSED_AFTER_TIMEOUT = "expired"
CROSSED = "something else was finished at that very moment. Please approve this once more."


class ApprovalError(Exception):
    """The request cannot be carried out; the message is safe to show to whoever signs."""


class Proposals(Protocol):
    """The part of the gateway that a desk talks to."""

    def proposals(self, sandbox: str, status: str = PENDING) -> tuple[Proposal, ...]: ...
    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]: ...
    def reject(self, sandbox: str, chunk_id: str, reason: str) -> None: ...
    def remove_rule(self, sandbox: str, rule_name: str) -> None: ...


@dataclass(frozen=True)
class Waiting[S: Statement]:
    """A proposal that somebody can sign, with the statement they would sign."""

    proposal: Proposal
    statement: S


@dataclass(frozen=True)
class Unsignable:
    """A proposal that reaches what the key opens, but that no signature can approve."""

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
    """An open route: one payment can now be charged, or one request can go out, once."""

    sandbox: str
    chunk_id: str
    rule_name: str
    policy_version: int
    policy_hash: str
    about: str  # what its signature is filed under
    today_only: bool = False  # it counts in a daily limit, so it closes with the day

    def closes_at(self, opened: datetime, ttl_seconds: int) -> datetime:
        latest = opened + timedelta(seconds=ttl_seconds)
        if not self.today_only:
            return latest
        midnight = datetime.combine(opened.astimezone(UTC).date() + timedelta(days=1), datetime.min.time(), UTC)
        return min(latest, midnight)


@dataclass(frozen=True)
class Counter:
    """What every desk works with."""

    settings: Settings
    gateway: Proposals
    keys: PayerKeyStore
    signatures: SignatureStore
    ledger: Ledger
    sandboxes_of: Callable[[Tenant], Sequence[str]]
    clock: Callable[[], datetime]
    sleep: Callable[[float], None] = time.sleep


class ApprovalDesk[S: Statement, W: Waiting[Any]](ABC):
    def __init__(self, counter: Counter) -> None:
        self._counter = counter
        self._settings = counter.settings
        self._gateway = counter.gateway
        self._signatures = counter.signatures
        self._sandboxes_of = counter.sandboxes_of
        self._ledger = counter.ledger
        self._clock = counter.clock
        self._sleep = counter.sleep

    @abstractmethod
    def _classify(self, tenant: Tenant, proposal: Proposal) -> W | Unsignable | None:
        """Sort a proposal: something one person can sign, something nobody can sign, or not our business."""

    @abstractmethod
    def submit(self, tenant: Tenant, envelope: Envelope) -> Approved:
        """File a signature and ask the gateway to approve the proposal it covers."""

    @abstractmethod
    def reject(self, tenant: Tenant, chunk_id: str, reason: str) -> None:
        """Turn a request down. The agent gets the reason."""

    @abstractmethod
    def close_route(self, tenant: Tenant, approved: Approved) -> str:
        """Remove the route after its one use, or when its time is up. Returns which of the two."""

    @abstractmethod
    def _read(self, data: bytes) -> S:
        """The statement in these signed bytes; raises ``StatementError``."""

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
    ) -> tuple[tuple[W, ...], tuple[Unsignable, ...]]:
        """What waits for this customer, split into signable and not. Requests in ``skip`` are not read."""
        waiting = [proposal for proposal in self._proposals(tenant) if proposal.chunk_id not in skip]
        items = [item for proposal in waiting if (item := self._classify(tenant, proposal)) is not None]
        refused = tuple(item for item in items if isinstance(item, Unsignable))
        return tuple(item for item in items if not isinstance(item, Unsignable)), refused

    def _waiting(self, tenant: Tenant, chunk_id: str) -> Proposal:
        found = next((p for p in self._proposals(tenant) if p.chunk_id == chunk_id), None)
        if found is None:
            raise ApprovalError("this request is no longer waiting")
        return found

    def _checked(self, tenant: Tenant, envelope: Envelope) -> S:
        """What was signed, by a device of this customer, not too long ago."""
        try:
            statement = self._read(envelope.statement)
            key = self._counter.keys.find(tenant.name, envelope.key_id)
            if key is None:
                raise ApprovalError("this device is not set up to sign here")
            verify_envelope(envelope, key)
        except (StatementError, SignatureError, StorageError) as exc:
            raise ApprovalError(f"the signature was not accepted: {exc}") from exc
        if statement.tenant != tenant.name:
            raise ApprovalError("this statement belongs to someone else")
        if statement.expired(self._clock()):
            raise ApprovalError("this statement has expired; reload the page and sign again")
        return statement

    def _answered(self, tenant: Tenant, statement: S) -> Proposal:
        """The waiting proposal that this statement answers."""
        proposal = self._waiting(tenant, statement.chunk_id)
        if proposal.sandbox != statement.sandbox:
            raise ApprovalError("this request is no longer waiting")
        return proposal

    def _open(
        self, statement: S, envelope: Envelope, proposal: Proposal, kind: str, record: Mapping[str, Any]
    ) -> Approved:
        """File the signature, write it down, and ask the gateway to approve what it covers."""
        try:
            self._signatures.put(statement.about, envelope)
        except StorageError as exc:
            raise ApprovalError(f"the signature could not be stored: {exc}") from exc
        # scheme, key id, statement and signature: all a third party needs to re-check
        self._ledger.append(kind, {**record, **envelope.to_dict()})
        try:
            version, policy_hash = self._gateway.approve(
                statement.sandbox, statement.chunk_id, statement.review_token
            )
        except GatewayError as exc:
            raise ApprovalError(self._why_not(statement, exc)) from exc
        return Approved(
            statement.sandbox, statement.chunk_id, proposal.rule_name, version, policy_hash, statement.about
        )  # fmt: skip

    def _why_not(self, signed: S, refusal: GatewayError) -> str:
        """OpenShell gives what waits a new review token whenever another route opens or closes there."""
        try:
            tokens = [p.review_token for p in self._waiting_in(signed.sandbox) if p.chunk_id == signed.chunk_id]
        except GatewayError:
            tokens = []  # what the gateway said first is the better answer
        if tokens and tokens != [signed.review_token]:
            return CROSSED
        return f"the gateway refused the approval: {refusal.message}"

    def _turn_down(self, proposal: Proposal, reason: str) -> None:
        try:
            self._gateway.reject(proposal.sandbox, proposal.chunk_id, reason)
        except GatewayError as exc:
            raise ApprovalError(f"the gateway could not record the refusal: {exc.message}") from exc

    def _close(self, approved: Approved, record: Mapping[str, Any]) -> None:
        try:
            self._gateway.remove_rule(approved.sandbox, approved.rule_name)
        except GatewayError as exc:
            raise ApprovalError(f"the route could not be closed: {exc.message}") from exc
        self._ledger.append("route_closed", {**record, "rule_name": approved.rule_name})
