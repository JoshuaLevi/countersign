"""The interceptor's second way to say yes: inside a signed standing permission.

Without a signature for this charge, a proposal can still pass when all of this
holds: the customer's enrolled key signed a mandate, the charge (read at Stripe)
is inside its limits, and OpenShell's prover shows that the sandbox's whole
policy plus the new rule stays inside the boundary the mandate names.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from countersign.attachment import attachment_problem
from countersign.boundary import BoundaryError, Policy, Proof, candidate_for, load_boundary
from countersign.charges import Charge, format_money
from countersign.config import Settings
from countersign.evidence import NOT_SIGNED, ChargeRequest
from countersign.mandates import Mandate, spent_in_month
from countersign.spend import SpendError, Ticket
from countersign.standing import Standing
from countersign.verdicts import Decision, Refused, allow, deny


class Policies(Protocol):
    def effective_policy(self, sandbox: str) -> Mapping[str, Any]: ...


class Proofs(Protocol):
    def check(self, boundary: Policy, candidate: Policy) -> Proof: ...


@dataclass(frozen=True)
class MandateGate:
    settings: Settings
    standing: Standing
    policies: Policies
    prover: Proofs
    # Two requests judged at once must not both take the last of the budget.
    lock: threading.Lock = field(default_factory=threading.Lock)

    def proof(self, mandate: Mandate, request: ChargeRequest) -> Proof:
        """Is the sandbox, with this rule added, still inside the signed boundary?"""
        name = str(request.rule.get("name") or "")
        try:
            boundary = load_boundary(self.settings.state_dir, mandate.boundary_sha256)
            effective = self.policies.effective_policy(request.sandbox)
            candidate = candidate_for(effective, name, request.route, self.settings)
        except BoundaryError as exc:
            return Proof(False, str(exc))
        for policy in (boundary, candidate):
            problem = attachment_problem(policy, self.settings, request.tenant)
            if problem:
                return Proof(False, problem)
        return self.prover.check(boundary, candidate)

    def decide_unsigned(self, request: ChargeRequest, charge: Charge) -> Decision | None:
        """Does the standing permission cover this charge? ``None`` when there is none."""
        try:
            mandate = self.standing.in_force(request.tenant)
            if mandate is None:
                return None
            with self.lock:
                return self._judge(mandate, request, charge)
        except Refused as refused:
            return deny(refused.code, f"{NOT_SIGNED}, and {refused.reason}")

    def _judge(self, mandate: Mandate, request: ChargeRequest, charge: Charge) -> Decision:
        title = request.tenant.title
        outside = self.standing.outside(mandate, charge)
        if outside:
            raise Refused(
                "outside_mandate",
                f"this charge is outside the standing permission of {title}: {'; '.join(outside)}",
            )
        proof = self.proof(mandate, request)
        if not proof.within:
            raise Refused(
                "outside_boundary",
                f"the agent of {title} can do more than they agreed to, so they are asked again: {proof.detail}",
            )
        ticket = Ticket(mandate.mandate_id, request.tenant.name, request.sandbox, request.chunk_id, charge)
        try:
            self.standing.book.record(ticket)
            passed = self.standing.book.passed(mandate.mandate_id)
        except SpendError as exc:
            raise Refused("spend_record", str(exc)) from exc
        used = format_money(spent_in_month(passed, self.standing.clock()), mandate.currency)
        monthly = format_money(mandate.monthly_minor, mandate.currency)
        return allow(
            "within_mandate",
            f"inside the signed standing permission {mandate.mandate_id} of {title}: {charge.summary()}; "
            f"{used} of {monthly} used this month; proven inside the signed boundary",
        )
