"""The owner's side of a standing permission: draft, show, sign, withdraw, use.

The company drafts a mandate (the most per day, the most per month, an end
date); the owner of the card reads it on their own device and signs it with
their enrolled key, or declines. While it is in force, a clerk asks the gateway
to approve waiting charges that fit it. The clerk's opinion is only a filter:
the gateway interceptor judges every approval again on its own.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from countersign.approvals import Approved, PendingCharge
from countersign.attachment import attachment_problem
from countersign.boundary import (
    ANY_DRAFT,
    RULES,
    BoundaryError,
    boundary_for,
    boundary_hash,
    load_boundary,
    save_boundary,
)
from countersign.charges import Charge, format_money
from countersign.config import Tenant
from countersign.drafts import Drafts
from countersign.gateway import GatewayError
from countersign.ledger import Ledger
from countersign.mandate_decisions import MORE_THAN_AGREED, MandateGate
from countersign.mandates import (
    Mandate,
    MandateError,
    Passed,
    day_of,
    month_of,
    new_mandate,
    spent_in,
)
from countersign.routes import CONFIRM_METHOD, PAYMENTS_PATH
from countersign.scope import ScopeError
from countersign.signing import Envelope, SignatureError, b64url_encode, verify_envelope
from countersign.spend import SpendError
from countersign.storage import StorageError
from countersign.verdicts import Refused

ID_BYTES = 6
FIRST_RETRY, LONGEST_RETRY = timedelta(seconds=10), timedelta(minutes=10)
MOST_DOUBLINGS = 6  # past ten minutes; more would not fit in a timedelta one day
FINGERPRINT_SHOWN = 12
PLAIN_WORDS = {
    f"POST {PAYMENTS_PATH}": "draft a charge; a draft charges nothing",
    f"GET {PAYMENTS_PATH}": "list the charges on your card",
    f"GET {PAYMENTS_PATH}/*": "look up one of them",
    f"{CONFIRM_METHOD} {ANY_DRAFT}": "charge a draft, within the limits above",
}


class MandateOfficeError(Exception):
    """The request about a standing permission cannot be carried out."""


class Approver(Protocol):
    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]: ...


class Pending(Protocol):
    def __call__(
        self, tenant: Tenant, skip: Collection[str] = ()
    ) -> tuple[Sequence[PendingCharge], Sequence[Any]]: ...


def describe_boundary(boundary: Mapping[str, Any]) -> list[dict[str, str]]:
    """The network rules of a boundary, each with a plain reading where one is known."""
    rules: list[str] = []
    for policy in (boundary.get(RULES) or {}).values():
        for endpoint in policy.get("endpoints") or []:
            allowed = [item.get("allow") or {} for item in endpoint.get("rules") or []]
            rules += [f"{item.get('method')} {item.get('path')}" for item in allowed]
            if not allowed:
                rules.append(f"any request to {endpoint.get('host')}:{endpoint.get('port')}")
    return [{"rule": rule, "plain": PLAIN_WORDS.get(rule, "")} for rule in rules]


@dataclass(frozen=True)
class Setback:
    """The gateway refused a charge that fits the limits. When is it worth asking again?"""

    policy: str  # fingerprint of the sandbox's policy at that moment
    firm: bool  # the agent has more access than was signed, and time does not change that
    times: int
    at: datetime

    def stands(self, policy: str, now: datetime) -> bool:
        if policy != self.policy:
            return False
        # A busy machine or a check that was away: try again, and wait twice as long every time.
        wait = min(FIRST_RETRY * 2 ** min(self.times - 1, MOST_DOUBLINGS), LONGEST_RETRY)
        return self.firm or now - self.at < wait


@dataclass
class MandateOffice:
    gate: MandateGate
    drafts: Drafts
    gateway: Approver
    pending: Pending
    sandboxes_of: Callable[[Tenant], Sequence[str]]
    ledger: Ledger
    new_id: Callable[[], str] = lambda: "m-" + secrets.token_hex(ID_BYTES)
    # chunk id -> how the gateway refused it
    _refused: dict[str, Setback] = field(default_factory=dict)
    # chunk id -> the permission and the day it does not fit
    _outside: dict[str, tuple[str, str]] = field(default_factory=dict)

    def _boundary(self, tenant: Tenant) -> str:
        """Store what the agent may do today, plus charging a draft; returns its hash."""
        gate = self.gate
        sandboxes = tuple(self.sandboxes_of(tenant))
        if not sandboxes:
            raise MandateOfficeError("no sandbox can use this customer's card yet")
        boundary = boundary_for(gate.policies.effective_policy(sandboxes[0]), gate.settings)
        for sandbox in sandboxes:
            policy = gate.policies.effective_policy(sandbox)
            problem = attachment_problem(policy, gate.settings, tenant)
            if problem:
                raise MandateOfficeError(f"sandbox {sandbox}: {problem}")
            proof = gate.prover.check(boundary, policy)
            if not proof.within:
                raise MandateOfficeError(f"sandbox {sandbox} is already outside the boundary: {proof.detail}")
        return save_boundary(gate.settings.state_dir, boundary)

    def draft(self, tenant: Tenant, *, daily_minor: int, monthly_minor: int, days: int) -> Mandate:
        """Prepare a mandate, and the boundary it names, for the owner to read."""
        try:
            mandate = new_mandate(
                card=self.drafts.card(tenant), mandate_id=self.new_id(),
                boundary_sha256=self._boundary(tenant), daily_minor=daily_minor,
                monthly_minor=monthly_minor, now=self.gate.standing.clock(), days=days,
            )  # fmt: skip
            self.gate.standing.store.save_draft(mandate)
        except (Refused, BoundaryError, MandateError, StorageError, ScopeError) as exc:
            raise MandateOfficeError(f"the standing permission could not be drafted: {exc}") from exc
        self.ledger.append("mandate_drafted", mandate.to_dict())
        return mandate

    def _waiting(self, tenant: Tenant) -> Mandate | None:
        """The draft that waits for a signature. One for a card that is no longer on file does not."""
        draft = self.gate.standing.store.draft(tenant.name)
        if draft is None:
            return None
        card = self.drafts.card(tenant)
        same = (draft.customer, draft.payment_method) == (card.customer, card.payment_method)
        return draft if same else None

    def sign(self, tenant: Tenant, envelope: Envelope) -> Mandate:
        """Put the drafted mandate in force with the owner's signature."""
        standing = self.gate.standing
        try:
            draft = self._waiting(tenant)
            if draft is None:
                raise MandateOfficeError("there is no standing permission waiting for a signature")
            if envelope.statement != draft.to_bytes():
                raise MandateOfficeError("that is not the standing permission that was shown")
            if draft.expired(standing.clock()):
                raise MandateOfficeError("this standing permission has already run out")
            key = standing.keys.find(tenant.name, envelope.key_id)
            if key is None:
                raise MandateOfficeError("this device is not set up to sign for this card")
            verify_envelope(envelope, key)
            standing.store.put_signed(tenant.name, envelope)
        except (SignatureError, StorageError, Refused) as exc:
            raise MandateOfficeError(f"the signature was not accepted: {exc}") from exc
        record = {"tenant": tenant.name, "mandate_id": draft.mandate_id, **envelope.to_dict()}
        self.ledger.append("mandate_signed", record)
        return draft

    def decline(self, tenant: Tenant) -> None:
        store = self.gate.standing.store
        try:
            draft = store.draft(tenant.name)
            store.discard_draft(tenant.name)
        except StorageError as exc:
            raise MandateOfficeError(f"the records are unreadable: {exc}") from exc
        if draft is not None:
            self.ledger.append("mandate_declined", {"tenant": tenant.name, "mandate_id": draft.mandate_id})

    def withdraw(self, tenant: Tenant) -> str | None:
        """Take the signed mandate out of force. Needs no signature: it only removes authority."""
        try:
            mandate_id = self.gate.standing.store.withdraw(tenant.name)
        except StorageError as exc:
            raise MandateOfficeError(f"the records are unreadable: {exc}") from exc
        if mandate_id is not None:
            self.ledger.append("mandate_withdrawn", {"tenant": tenant.name, "mandate_id": mandate_id})
        return mandate_id

    def _in_force(self, tenant: Tenant) -> tuple[Mandate | None, str]:
        """The permission that holds, or why the one on file does not."""
        try:
            return self.gate.standing.in_force(tenant), ""
        except Refused as refused:
            return None, refused.reason

    def assess(self, tenant: Tenant, charge: Charge) -> dict[str, Any] | None:
        """Would this charge pass on the mandate? ``None`` when no mandate is in force."""
        mandate, _ = self._in_force(tenant)
        if mandate is None:
            return None
        try:
            reasons = self.gate.standing.outside(mandate, charge)
        except Refused as refused:
            reasons = (refused.reason,)
        return {"inside": not reasons, "reasons": list(reasons)}

    def about(self, tenant: Tenant, item: PendingCharge) -> dict[str, Any] | None:
        """The same for a waiting charge, and whether it goes through without the owner.

        A charge that fits can still be refused by the gateway. Then the owner decides after all.
        """
        verdict = self.assess(tenant, item.statement.charge)
        if verdict is None:
            return None
        by_itself = verdict["inside"] and item.proposal.chunk_id not in self._refused
        return {**verdict, "by_itself": by_itself}

    def _terms(self, mandate: Mandate) -> dict[str, Any]:
        try:
            boundary = load_boundary(self.gate.settings.state_dir, mandate.boundary_sha256)
        except BoundaryError:
            boundary = {}
        return {
            "mandate_id": mandate.mandate_id,
            "card": mandate.card,
            "daily": format_money(mandate.daily_minor, mandate.currency),
            "monthly": format_money(mandate.monthly_minor, mandate.currency),
            "expires_at": mandate.expires_at,
            "boundary": {
                "fingerprint": mandate.boundary_sha256[:FINGERPRINT_SHOWN],
                "rules": describe_boundary(boundary),
            },
        }

    def _active(self, mandate: Mandate, passed: Sequence[Passed], used: int) -> dict[str, Any]:
        return {
            **self._terms(mandate),
            "charges": [
                {"at": item.at, "total": format_money(item.charge.amount_minor, item.charge.currency)}
                for item in passed
            ],
            "used": format_money(used, mandate.currency),
            "left": format_money(max(0, mandate.monthly_minor - used), mandate.currency),
            "expired": mandate.expired(self.gate.standing.clock()),
        }

    def view(self, tenant: Tenant) -> dict[str, Any]:
        """What the page shows about this customer's standing permission."""
        standing = self.gate.standing
        draft = self._waiting(tenant)
        mandate, problem = self._in_force(tenant)
        view: dict[str, Any] = {"draft": None, "active": None, "problem": problem}
        if draft is not None:
            view["draft"] = {**self._terms(draft), "statement": b64url_encode(draft.to_bytes())}
        if mandate is not None:
            try:
                passed = standing.book.passed(mandate)
                used = spent_in(month_of(standing.clock()), passed)
            except SpendError as exc:
                passed, used, view["problem"] = (), mandate.monthly_minor, str(exc)
            view["active"] = self._active(mandate, passed, used)
        return view

    def _policy_fingerprint(self, sandbox: str) -> str:
        """Changes when the sandbox's effective policy changes; empty while it cannot be read."""
        try:
            return boundary_hash(self.gate.policies.effective_policy(sandbox))
        except BoundaryError:
            return ""

    def _still_refused(self, sandbox: str, chunk_id: str) -> bool:
        setback, now = self._refused.get(chunk_id), self.gate.standing.clock()
        return setback is not None and setback.stands(self._policy_fingerprint(sandbox), now)

    def _set_back(self, sandbox: str, chunk_id: str, message: str) -> None:
        """Remember a refusal. Until it is over, the owner can sign this charge themselves."""
        before, policy = self._refused.get(chunk_id), self._policy_fingerprint(sandbox)
        times = before.times + 1 if before and before.policy == policy else 1
        firm = MORE_THAN_AGREED in message
        self._refused[chunk_id] = Setback(policy, firm, times, self.gate.standing.clock())

    def approve_inside(self, tenant: Tenant) -> tuple[Approved, ...]:
        """Ask the gateway to approve every waiting charge that fits the mandate.

        Returns what the gateway accepted, so the caller can close each route after use. A charge that
        does not fit is read once; it only gets another look with a new mandate or on a new day.
        """
        mandate, _ = self._in_force(tenant)
        if mandate is None:
            return ()
        terms = (mandate.mandate_id, day_of(self.gate.standing.clock()))
        settled = {chunk for chunk, seen in self._outside.items() if seen == terms}
        fitting = []
        for item in self.pending(tenant, skip=settled)[0]:
            try:
                reasons = self.gate.standing.outside(mandate, item.statement.charge)
            except Refused:
                continue  # what was spent cannot be read now; the owner can still sign for this one
            if reasons:
                self._outside[item.proposal.chunk_id] = terms
            else:
                fitting.append(item)
        return tuple(done for item in fitting if (done := self._try(tenant, item)) is not None)

    def _try(self, tenant: Tenant, item: PendingCharge) -> Approved | None:
        proposal, charge = item.proposal, item.statement.charge
        if self._still_refused(proposal.sandbox, proposal.chunk_id):
            return None
        record = {"tenant": tenant.name, "chunk_id": proposal.chunk_id, "payment_id": charge.payment_id}
        try:
            version, policy_hash = self.gateway.approve(
                proposal.sandbox, proposal.chunk_id, proposal.review_token
            )
        except GatewayError as exc:
            self._set_back(proposal.sandbox, proposal.chunk_id, exc.message)
            self.ledger.append("mandate_charge_refused", {**record, "reason": exc.message})
            return None
        total = format_money(charge.amount_minor, charge.currency)
        self.ledger.append("mandate_charge", {**record, "total": total})
        return Approved(
            proposal.sandbox, proposal.chunk_id, proposal.rule_name, version, policy_hash,
            charge.payment_id, today_only=True,
        )  # fmt: skip
