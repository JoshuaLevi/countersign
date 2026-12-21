"""The interceptor's second way to say yes: inside a signed standing permission.

Without a signature for the exact order, a proposal can still pass when all of
this holds: the customer's enrolled key signed a mandate, the order the route
names (read from the supplier, bound by its digest) is inside the mandate's
limits and remaining budget, and OpenShell's prover shows that the sandbox's
whole policy plus the new rule stays inside the boundary the mandate names.

Once a customer has signed a boundary, orders they sign one by one are held
to it as well.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from countersign.boundary import (
    BoundaryError,
    PolicyReader,
    Proof,
    Prover,
    boundary_hash,
    candidate_for,
)
from countersign.config import Settings, Tenant
from countersign.mandates import Mandate, breaches
from countersign.orders import format_money
from countersign.routes import RouteGrant, normalise
from countersign.signing import SignatureError, verify_envelope
from countersign.spend import SPEND_LEDGER_NAME, SpendBook, SpendError
from countersign.storage import MandateStore, PayerKeyStore, StorageError
from countersign.supplier.client import QuoteView, SupplierClientError

BOUNDARIES_DIR_NAME = "boundaries"
MANDATES_DIR_NAME = "mandates"
ORDERED_STATUS = "ordered"
NOT_SIGNED = "customer has not signed"


class Quotes(Protocol):
    def quote(self, account: str, digest: str) -> QuoteView: ...


class Policies(Protocol):
    def effective_policy(self, sandbox: str) -> str: ...


class Proofs(Protocol):
    def check(self, boundary_file: Path, candidate_yaml: str) -> Proof: ...


@dataclass(frozen=True)
class Verdict:
    """Same shape as the interceptor's Decision, without importing it (no cycle)."""

    allowed: bool
    code: str
    reason: str


def boundary_file(state_dir: Path, sha256: str) -> Path:
    """Boundaries are stored under their own hash, so a signed one cannot be swapped."""
    return state_dir / BOUNDARIES_DIR_NAME / f"{sha256}.yaml"


def _rule_identity(rule: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    doc = normalise(rule)
    binaries = tuple(
        str(binary.get("path")) for binary in doc.get("binaries") or [] if isinstance(binary, Mapping)
    )
    return str(doc.get("name") or ""), binaries


@dataclass(frozen=True)
class MandateGate:
    settings: Settings
    keys: PayerKeyStore
    store: MandateStore
    book: SpendBook
    quotes: Quotes
    policies: Policies
    prover: Proofs
    clock: Callable[[], datetime]
    lock: threading.Lock = field(default_factory=threading.Lock)

    def in_force(self, tenant: Tenant) -> tuple[Mandate | None, str]:
        """The customer's validly signed mandate, or why the one on file does not count."""
        try:
            signed = self.store.signed(tenant.name)
            if signed is None:
                return None, ""
            key = self.keys.find(tenant.name, signed.envelope.key_id)
        except StorageError as exc:
            return None, f"the standing permission on file is unreadable: {exc}"
        mandate = signed.mandate
        if (mandate.tenant, mandate.account) != (tenant.name, tenant.account):
            return None, "the standing permission on file belongs to another customer"
        if key is None:
            return None, "the standing permission is signed by a key that is not enrolled"
        try:
            verify_envelope(signed.envelope, key)
        except SignatureError as exc:
            return None, f"the standing permission's signature check failed: {exc}"
        return mandate, ""

    def proof(
        self, mandate: Mandate, sandbox: str, rule: Mapping[str, Any], route: RouteGrant
    ) -> Proof:
        """Is the sandbox, with this rule added, still inside the signed boundary?"""
        path = boundary_file(self.settings.state_dir, mandate.boundary_sha256)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return Proof(False, "the boundary the customer signed is not on file")
        if boundary_hash(text) != mandate.boundary_sha256:
            return Proof(False, "the boundary on file is not the one the customer signed")
        name, binaries = _rule_identity(rule)
        allowed = self.settings.agent_binaries
        if binaries and set(binaries) <= set(allowed):
            # Prove the rule for every agent binary, not just the ones it names.
            # That is a wider claim, so the proof still covers the real rule,
            # and it is the form the prover decides in milliseconds: with a
            # strict subset of the boundary's binaries the same proof takes
            # 4 to 10 seconds, longer than the gateway waits for an interceptor.
            binaries = tuple(allowed)
        try:
            effective = self.policies.effective_policy(sandbox)
            candidate = candidate_for(effective, name, route, binaries)
        except BoundaryError as exc:
            return Proof(False, str(exc))
        return self.prover.check(path, candidate)

    def check_signed(
        self, tenant: Tenant, sandbox: str, rule: Mapping[str, Any], route: RouteGrant
    ) -> Verdict | None:
        """A signed order is still refused when it takes the sandbox outside a signed boundary."""
        mandate, _ = self.in_force(tenant)
        if mandate is None or mandate.expired(self.clock()):
            return None
        proof = self.proof(mandate, sandbox, rule, route)
        if proof.within:
            return None
        return Verdict(
            False,
            "outside_boundary",
            f"signed, but not provably inside the boundary {tenant.title} signed: {proof.detail}",
        )

    def decide_unsigned(
        self, tenant: Tenant, sandbox: str, rule: Mapping[str, Any], route: RouteGrant, chunk_id: str
    ) -> Verdict | None:
        """No signature for this order: does the standing permission cover it?

        ``None`` means there is no mandate at all, so the plain "not signed"
        refusal stands.
        """
        mandate, problem = self.in_force(tenant)
        if mandate is None:
            return Verdict(False, "mandate_invalid", f"{NOT_SIGNED}, and {problem}") if problem else None
        digest = route.order_digest
        try:
            quote = self.quotes.quote(tenant.account, digest)
        except SupplierClientError as exc:
            return Verdict(
                False, "order_unknown", f"{NOT_SIGNED}, and the order behind this route cannot be read: {exc}"
            )
        if quote.status == ORDERED_STATUS:
            return Verdict(False, "already_ordered", f"{NOT_SIGNED}, and this quote was already ordered")
        order = quote.order
        with self.lock:
            try:
                spent = self.book.spent(mandate.mandate_id, excluding=digest)
            except SpendError as exc:
                return Verdict(False, "spend_record", f"{NOT_SIGNED}, and {exc}")
            outside = breaches(mandate, order, spent, self.clock())
            if outside:
                return Verdict(
                    False,
                    "outside_mandate",
                    f"{NOT_SIGNED}, and this order is outside {tenant.title}'s standing "
                    f"permission: {'; '.join(outside)}",
                )
            proof = self.proof(mandate, sandbox, rule, route)
            if not proof.within:
                return Verdict(
                    False,
                    "outside_boundary",
                    f"{NOT_SIGNED}; the order fits the standing permission's limits but is not "
                    f"provably inside the signed boundary: {proof.detail}",
                )
            try:
                self.book.record(
                    mandate_id=mandate.mandate_id, tenant=tenant.name, chunk_id=chunk_id,
                    order_digest=digest, total_minor=order.total_minor,
                )  # fmt: skip
            except SpendError as exc:
                return Verdict(False, "spend_record", f"{NOT_SIGNED}, and {exc}")
        used = format_money(spent + order.total_minor, mandate.currency)
        budget = format_money(mandate.budget_minor, mandate.currency)
        return Verdict(
            True,
            "within_mandate",
            f"inside {tenant.title}'s signed standing permission {mandate.mandate_id}: "
            f"{format_money(order.total_minor, order.currency)}, {len(order.items)} line(s), "
            f"{route.summary()}; {used} of {budget} used; proven inside the signed boundary",
        )


def build_gate(settings: Settings, quotes: Quotes, clock: Callable[[], datetime]) -> MandateGate:
    """The gate on the real files, the real OpenShell CLI and the real prover."""
    state = settings.state_dir
    return MandateGate(
        settings=settings,
        keys=PayerKeyStore(state / "payers"),
        store=MandateStore(state / MANDATES_DIR_NAME),
        book=SpendBook(state / SPEND_LEDGER_NAME),
        quotes=quotes,
        policies=PolicyReader(),
        prover=Prover(),
        clock=clock,
    )
