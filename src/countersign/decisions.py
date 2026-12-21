"""Decisions of the gateway interceptor about approving proposals.

The rule in one sentence: on this gateway, access to the supplier beyond
reading and quoting can only come into existence as one exact order route that
the paying customer's enrolled key has signed. A sandbox belongs to the
customer whose supplier credential it holds. Everything that does not reach
the supplier is left to the operator.

A customer may also sign a standing permission (a mandate) once; orders
inside it pass without a fresh signature. That second way to say yes lives in
``mandate_decisions``.

Direct policy changes, profiles, sandbox creation and credential attachment
are judged in ``policy_decisions``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from countersign.baseline import rule_problems, rule_reaches_supplier
from countersign.config import Settings, Tenant
from countersign.orders import format_money
from countersign.routes import NotSignable, RouteGrant, order_route_from_rule
from countersign.scope import CustomerScope, ScopeError
from countersign.signing import PayerKey, SignatureError, verify_envelope
from countersign.statements import OrderStatement, StatementError
from countersign.storage import PayerKeyStore, SignatureStore, StorageError

PAYER_HINT = "only a proposal signed by the paying customer can open that"


class ChunkSource(Protocol):
    """Looks up the network rule of a pending proposal."""

    def rule_for(self, sandbox: str, chunk_id: str) -> Mapping[str, Any] | None: ...


class MandateChecks(Protocol):
    """The mandate gate (see ``mandate_decisions.MandateGate``)."""

    def check_signed(
        self, tenant: Tenant, sandbox: str, rule: Mapping[str, Any], route: RouteGrant
    ) -> Any | None: ...

    def decide_unsigned(
        self, tenant: Tenant, sandbox: str, rule: Mapping[str, Any], route: RouteGrant, chunk_id: str
    ) -> Any | None: ...


@dataclass(frozen=True)
class Authority:
    """Everything a decision may consult."""

    settings: Settings
    keys: PayerKeyStore
    signatures: SignatureStore
    chunks: ChunkSource
    scope: CustomerScope
    clock: Callable[[], datetime]
    mandates: MandateChecks | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str
    reason: str


def allow(code: str, reason: str) -> Decision:
    return Decision(True, code, reason)


def deny(code: str, reason: str) -> Decision:
    return Decision(False, code, reason)


def single_customer(
    tenants: Sequence[Tenant], where: str
) -> tuple[Tenant | None, Decision | None]:
    """The one customer involved, or a refusal when credentials are mixed."""
    if len(tenants) > 1:
        names = ", ".join(tenant.title for tenant in tenants)
        return None, deny(
            "mixed_customers",
            f"{where} would hold the supplier credentials of more than one customer ({names})",
        )
    return (tenants[0] if tenants else None), None


def customer_of_sandbox(
    authority: Authority, sandbox: str
) -> tuple[Tenant | None, Decision | None]:
    """The customer whose credential the sandbox holds; lookup failures refuse."""
    try:
        tenants = authority.scope.customers_of_sandbox(sandbox)
    except ScopeError as exc:
        return None, deny("lookup_failed", f"cannot tell whose sandbox {sandbox} is: {exc}")
    return single_customer(tenants, f"sandbox {sandbox}")


def _check_signature(
    authority: Authority,
    tenant: Tenant,
    sandbox: str,
    route: RouteGrant,
    chunk_id: str,
    review_token: str,
) -> Decision:
    """Decide whether a valid payer signature for exactly this proposal is on file."""
    try:
        envelope = authority.signatures.get(chunk_id)
    except StorageError as exc:
        return deny("storage_error", f"signature record unreadable, refusing: {exc}")
    if envelope is None:
        return deny(
            "unsigned",
            f"customer has not signed. {tenant.title}: {route.summary()} stays closed "
            "until the paying customer signs this order on their own device",
        )
    try:
        statement = OrderStatement.from_bytes(envelope.statement)
    except StatementError as exc:
        return deny("bad_statement", f"signed statement is invalid: {exc}")
    expected = (tenant.name, sandbox, chunk_id, review_token, route)
    signed = (
        statement.tenant,
        statement.sandbox,
        statement.chunk_id,
        statement.review_token,
        statement.route,
    )
    if signed != expected:
        return deny(
            "wrong_proposal",
            "the signature on file covers a different proposal or order than this one",
        )
    if statement.expired(authority.clock()):
        return deny("expired", f"the signature expired at {statement.expires_at}")
    try:
        key = authority.keys.find(tenant.name, envelope.key_id)
    except StorageError as exc:
        return deny("storage_error", f"payer key record unreadable, refusing: {exc}")
    if key is None:
        return deny("unknown_key", f"signing key is not enrolled for {tenant.title}")
    try:
        verify_envelope(envelope, key)
    except SignatureError as exc:
        return deny("bad_signature", f"signature check failed: {exc}")
    order = statement.order
    return allow(
        "payer_signed",
        f"signed by {_device(key)} for {tenant.title}: "
        f"{format_money(order.total_minor, order.currency)}, {len(order.items)} line(s), "
        f"{route.summary()}",
    )


def _device(key: PayerKey) -> str:
    if key.passkey is None:
        return key.label
    return f"{key.label} (passkey at {key.passkey.rp_id}: fingerprint, face or PIN checked)"


def decide_approval(
    authority: Authority, sandbox: str, chunk_id: str, review_token: str
) -> Decision:
    """ApproveDraftChunk: may this pending proposal become policy?"""
    supplier = authority.settings.supplier
    try:
        rule = authority.chunks.rule_for(sandbox, chunk_id)
    except Exception as exc:  # noqa: BLE001 - any lookup failure must fail closed
        return deny("lookup_failed", f"could not look up proposal {chunk_id}: {exc}")
    if rule is None:
        return deny("unknown_chunk", f"proposal {chunk_id} is unknown, refusing")
    if not rule_reaches_supplier(rule, supplier):
        return allow("outside_scope", "rule does not reach the supplier; operator decides")
    tenant, refusal = customer_of_sandbox(authority, sandbox)
    if refusal is not None:
        return refusal
    if not rule_problems(rule, supplier, tenant.account if tenant else None):
        return allow("within_baseline", "supplier reads and quotes need no signature")
    if tenant is None:
        return deny(
            "no_customer",
            f"sandbox {sandbox} holds no customer's supplier credential, so there is "
            "no customer who could sign for this route",
        )
    try:
        route = order_route_from_rule(rule, tenant, authority.settings.agent_binaries)
    except NotSignable as exc:
        return deny("not_signable", f"no signature can approve this rule: {exc}")
    decision = _check_signature(authority, tenant, sandbox, route, chunk_id, review_token)
    gate = authority.mandates
    if gate is None:
        return decision
    verdict = None
    if decision.allowed:
        verdict = gate.check_signed(tenant, sandbox, rule, route)
    elif decision.code == "unsigned":
        verdict = gate.decide_unsigned(tenant, sandbox, rule, route, chunk_id)
    return decision if verdict is None else Decision(verdict.allowed, verdict.code, verdict.reason)


def decide_approve_all(
    authority: Authority, sandbox: str, approvals: Sequence[tuple[str, str]]
) -> Decision:
    """ApproveAllDraftChunks: every listed proposal must pass on its own."""
    if not approvals:
        return deny("no_chunk_list", "approve-all without an explicit chunk list is refused")
    refused = [
        (chunk_id, decision)
        for chunk_id, token in approvals
        if not (decision := decide_approval(authority, sandbox, chunk_id, token)).allowed
    ]
    if refused:
        details = "; ".join(f"{chunk_id}: {decision.reason}" for chunk_id, decision in refused)
        return deny(refused[0][1].code, details)
    return allow("all_pass", f"all {len(approvals)} proposal(s) pass")
