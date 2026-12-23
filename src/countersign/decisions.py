"""What the gateway interceptor says about approving a proposal.

The rule in one sentence: on this gateway, a route that charges a card opens
only for one payment, and only when the owner of that card has said yes to it.
A sandbox belongs to the customer whose credential provider it holds.
Everything that does not reach Stripe is left to the operator.

The yes is a signature for this charge, or a standing permission that covers it
(see ``mandate_decisions``). Policy changes, provider profiles, keys and new
sandboxes are judged in ``policy_decisions``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from countersign.config import Settings, Tenant
from countersign.drafts import Drafts
from countersign.evidence import NOT_SIGNED, UNSIGNED, Evidence, RouteRequest
from countersign.mandate_decisions import MandateGate
from countersign.reach import rule_reaches
from countersign.routes import NotSignable, RouteGrant, charge_route
from countersign.scope import CustomerScope, ScopeError
from countersign.statements import ChargeStatement
from countersign.verdicts import Decision, Refused, allow, answers, deny


class ChunkSource(Protocol):
    """Looks up the network rule of a pending proposal."""

    def rule_for(self, sandbox: str, chunk_id: str) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class Grounds:
    """What every decision may consult, whatever the key opens."""

    settings: Settings
    chunks: ChunkSource
    scope: CustomerScope


@dataclass(frozen=True)
class Authority(Grounds):
    """Everything a decision about a charge may consult."""

    evidence: Evidence[ChargeStatement]
    drafts: Drafts
    mandates: MandateGate


def single_customer(tenants: Sequence[Tenant], where: str) -> Tenant | None:
    """The one customer involved. Two customers in one place is refused."""
    if len(tenants) > 1:
        names = ", ".join(tenant.title for tenant in tenants)
        raise Refused("mixed_customers", f"{where} would hold the keys of more than one customer ({names})")
    return tenants[0] if tenants else None


def customer_of_sandbox(authority: Grounds, sandbox: str) -> Tenant | None:
    try:
        tenants = authority.scope.customers_of_sandbox(sandbox)
    except ScopeError as exc:
        raise Refused("lookup_failed", f"cannot tell whose sandbox {sandbox} is: {exc}") from exc
    return single_customer(tenants, f"sandbox {sandbox}")


def route_request(
    authority: Grounds, sandbox: str, chunk_id: str, review_token: str, route_of: Callable[[Any], RouteGrant]
) -> RouteRequest | None:
    """The proposal as a request to open one route; ``None`` when it does not reach what the key opens."""
    settings = authority.settings
    try:
        rule = authority.chunks.rule_for(sandbox, chunk_id)
    except Exception as exc:  # whatever went wrong, nothing opens on a guess
        raise Refused("lookup_failed", f"could not look up proposal {chunk_id}: {exc}") from exc
    if rule is None:
        raise Refused("unknown_chunk", f"proposal {chunk_id} is unknown, refusing")
    if not rule_reaches(rule, settings):
        return None
    tenant = customer_of_sandbox(authority, sandbox)
    if tenant is None:
        raise Refused("no_customer", f"sandbox {sandbox} holds no customer's key, so nobody could sign")
    try:
        route = route_of(rule)
    except NotSignable as exc:
        raise Refused("not_signable", f"no signature can approve this rule: {exc}") from exc
    return RouteRequest(tenant, sandbox, chunk_id, review_token, rule, route)


def outside_scope(settings: Settings, what: str) -> Decision:
    return allow("outside_scope", f"{what} does not reach {settings.place}; the operator decides")


def _decide_unsigned(authority: Authority, request: RouteRequest) -> Decision:
    try:
        charge = authority.drafts.waiting(request.tenant, request.route.payment_id)
    except Refused as refused:
        return deny(refused.code, f"{NOT_SIGNED}, and {refused.reason}")
    decision = authority.mandates.decide_unsigned(request, charge)
    if decision is not None:
        return decision
    return deny(
        UNSIGNED,
        f"{NOT_SIGNED}. {request.tenant.title}: {charge.summary()} stays closed until the owner "
        "of the card signs it on their own phone",
    )


@answers
def decide_approval(authority: Authority, sandbox: str, chunk_id: str, review_token: str) -> Decision:
    """ApproveDraftChunk: may this pending proposal become policy?"""
    settings = authority.settings

    def route_of(rule: Any) -> RouteGrant:
        return charge_route(rule, settings.processor, settings.agent_binaries)

    request = route_request(authority, sandbox, chunk_id, review_token, route_of)
    if request is None:
        return outside_scope(settings, "rule")
    try:
        yes = authority.evidence.signed(request.tenant, request.route.payment_id)
    except Refused as refused:
        if refused.code != UNSIGNED:
            raise
        return _decide_unsigned(authority, request)
    if not request.covered_by(yes.statement):
        raise Refused("wrong_proposal", "the signature on file covers a different proposal than this one")
    charge = authority.drafts.waiting(request.tenant, request.route.payment_id)
    if charge != yes.statement.charge:
        raise Refused("charge_changed", "the charge at Stripe is not the one the customer signed")
    return allow("payer_signed", f"signed by {yes.device} for {request.tenant.title}: {charge.summary()}")


def decide_approve_all[A: Grounds](
    authority: A,
    sandbox: str,
    approvals: Sequence[tuple[str, str]],
    decide_one: Callable[[A, str, str, str], Decision],
) -> Decision:
    """ApproveAllDraftChunks: every listed proposal must pass on its own."""
    if not approvals:
        return deny("no_chunk_list", "approve-all without an explicit chunk list is refused")
    refused = [
        (chunk_id, decision)
        for chunk_id, token in approvals
        if not (decision := decide_one(authority, sandbox, chunk_id, token)).allowed
    ]
    if refused:
        details = "; ".join(f"{chunk_id}: {decision.reason}" for chunk_id, decision in refused)
        return deny(refused[0][1].code, details)
    return allow("all_pass", f"all {len(approvals)} proposal(s) pass")
