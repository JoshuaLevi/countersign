"""One gateway, one Stripe account and two customers with their phones."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from countersign.attachment import attachment_section
from countersign.boundary import Proof, boundary_for, boundary_hash, save_boundary
from countersign.cards import CardOnFile, CardStore
from countersign.charges import Charge
from countersign.config import Settings, Tenant
from countersign.decisions import Authority, decide_approval
from countersign.drafts import Drafts
from countersign.evidence import charge_evidence
from countersign.gateway import GatewayError, Proposal
from countersign.mandate_decisions import MandateGate
from countersign.mandates import Mandate, new_mandate
from countersign.profiles import render_profile
from countersign.routes import charge_route
from countersign.scope import ScopeError
from countersign.signing import SoftwareSigner, payer_key_from_jwk
from countersign.spend import SPEND_LEDGER_NAME, SpendBook
from countersign.standing import Standing
from countersign.statements import build_statement
from countersign.storage import MandateStore, PayerKeyStore, RefusalStore, SignatureStore
from countersign.stripe.client import StripeError
from countersign.stripe.payments import CANCELED, PAID, Payment
from countersign.verdicts import Decision

from .factories import (
    CARD_A,
    CARD_B,
    TENANT_A,
    TENANT_B,
    charge_rule,
    make_payment,
    make_settings,
)

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
CHUNK = "2d4c4039-c9ab-433c-828f-fb58b72d925e"
TOKEN = "review-token-1"
OPENCLAW_SANDBOX = "oc-18fuzgm65eke4gml"


def effective_policy(settings: Settings, tenant: Tenant) -> dict[str, Any]:
    """What ``openshell policy get <sandbox> --full -o json`` reports for a customer's sandbox."""
    profile = render_profile(settings, tenant)
    return {
        "version": 1,
        "filesystem_policy": {"include_workdir": True, "read_only": ["/usr", "/lib"], "read_write": ["/tmp"]},
        "landlock": {"compatibility": "best_effort"},
        "network_middlewares": attachment_section(settings, tenant),
        "network_policies": {
            "_provider_stripe": {
                "name": "_provider_stripe",
                "endpoints": profile["endpoints"],
                "binaries": [{"path": path} for path in profile["binaries"]],
            }
        },
    }


class FakeChunks:
    """The gateway's record of pending proposals."""

    def __init__(self) -> None:
        self.rules: dict[tuple[str, str], dict[str, Any]] = {}
        self.broken = False

    def rule_for(self, sandbox: str, chunk_id: str) -> dict[str, Any] | None:
        if self.broken:
            raise RuntimeError("gateway unreachable")
        return self.rules.get((sandbox, chunk_id))


class FakeScope:
    """Whose Stripe provider each sandbox holds."""

    def __init__(self) -> None:
        self.sandboxes: dict[str, tuple[Tenant, ...]] = {
            TENANT_A.sandbox: (TENANT_A,),
            TENANT_B.sandbox: (TENANT_B,),
            OPENCLAW_SANDBOX: (TENANT_A,),
        }
        self.providers = {TENANT_A.provider: TENANT_A, TENANT_B.provider: TENANT_B}
        self.broken = False

    def customers_of_sandbox(self, sandbox: str) -> tuple[Tenant, ...]:
        if self.broken:
            raise ScopeError("gateway unreachable")
        return self.sandboxes.get(sandbox, ())

    def customers_of_providers(self, providers: Sequence[str]) -> tuple[Tenant, ...]:
        if self.broken:
            raise ScopeError("gateway unreachable")
        return tuple(self.providers[name] for name in providers if name in self.providers)


class FakePayments:
    """Stripe, as this host reads it."""

    def __init__(self) -> None:
        self.known: dict[str, Payment] = {}
        self.down = False
        self.asked = 0

    def payment(self, payment_id: str) -> Payment:
        self.asked += 1
        if self.down:
            raise StripeError("unreachable", "Stripe could not be read: timed out")
        if payment_id not in self.known:
            raise StripeError("resource_missing", f"Stripe refused: no such payment {payment_id}")
        return self.known[payment_id]

    def payments(self, card: CardOnFile) -> tuple[Payment, ...]:
        if self.down:
            raise StripeError("unreachable", "Stripe could not be read: timed out")
        return tuple(p for p in reversed(self.known.values()) if p.customer == card.customer)

    def cancel(self, payment_id: str) -> Payment:
        self.known[payment_id] = replace(self.payment(payment_id), status=CANCELED)
        return self.known[payment_id]

    def charge(self, payment_id: str) -> None:
        """The card is charged, by whatever way."""
        draft = self.known[payment_id]
        self.known[payment_id] = replace(draft, status=PAID, received_minor=draft.amount_minor)


class FakeGateway:
    """The gateway's pending proposals. Approving one asks the interceptor first, as OpenShell does."""

    def __init__(self, judge: Any) -> None:
        self._judge = judge
        self.items: list[Proposal] = []
        self.approved: list[tuple[str, str, str]] = []
        self.rejected: list[tuple[str, str, str]] = []
        self.removed: list[tuple[str, str]] = []
        self.down = False

    def offer(self, rule: dict[str, Any], sandbox: str, chunk_id: str, note: str = "") -> None:
        self._make_way(rule, sandbox, chunk_id)
        self.items.append(
            Proposal(
                chunk_id=chunk_id, sandbox=sandbox, status="pending", rule_name=rule.get("name", "r"),
                rule=rule, rationale=note, review_token=TOKEN, validation_result="prover: no new findings",
                security_notes="",
            )
        )  # fmt: skip

    def _make_way(self, rule: dict[str, Any], sandbox: str, chunk_id: str) -> None:
        """OpenShell 0.1.12 keeps one pending proposal per destination and program: the newest."""

        def key(rule: dict[str, Any]) -> tuple[Any, ...]:
            endpoint = (rule.get("endpoints") or [{}])[0]
            binary = (rule.get("binaries") or [{}])[0]
            return endpoint.get("host"), endpoint.get("port"), binary.get("path")

        for older in self.items:
            if (older.sandbox, older.status, key(older.rule)) == (sandbox, "pending", key(rule)):
                self._decided(older.chunk_id, "rejected")
                self.rejected.append((sandbox, older.chunk_id, f"superseded by chunk {chunk_id}"))

    def _up(self) -> None:
        if self.down:
            raise GatewayError("UNAVAILABLE", "gateway down")

    def _decided(self, chunk_id: str, status: str) -> None:
        self.items = [replace(p, status=status) if p.chunk_id == chunk_id else p for p in self.items]

    def proposals(self, sandbox: str, status: str = "pending") -> tuple[Proposal, ...]:
        self._up()
        return tuple(p for p in self.items if p.sandbox == sandbox and status in ("", p.status))

    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]:
        self._up()
        decision = self._judge(sandbox, chunk_id, review_token)
        if not decision.allowed:
            raise GatewayError("PERMISSION_DENIED", f"payer-signature: {decision.reason}")
        if any(p.chunk_id == chunk_id and p.review_token != review_token for p in self.items):
            raise GatewayError("FAILED_PRECONDITION", "review token does not match the fetched proposal")
        self._decided(chunk_id, "approved")
        self.approved.append((sandbox, chunk_id, review_token))
        return 7, "hash7"

    def rules_changed(self, token: str) -> None:
        """OpenShell gives what waits a new review token whenever a route opens or closes in that sandbox."""
        self.items = [replace(p, review_token=token) if p.status == "pending" else p for p in self.items]

    def reject(self, sandbox: str, chunk_id: str, reason: str) -> None:
        self._up()
        self._decided(chunk_id, "rejected")
        self.rejected.append((sandbox, chunk_id, reason))

    def remove_rule(self, sandbox: str, rule_name: str) -> None:
        self._up()
        self.removed.append((sandbox, rule_name))


class FakePolicies:
    def __init__(self, policy: dict[str, Any]) -> None:
        self.policy = policy
        self.error: Exception | None = None

    def effective_policy(self, sandbox: str) -> dict[str, Any]:
        if self.error:
            raise self.error
        return self.policy


class FakeProver:
    def __init__(self) -> None:
        self.answer = Proof(True, "proven inside the boundary")
        self.calls: list[tuple[Any, Any]] = []

    def check(self, boundary: Any, candidate: Any) -> Proof:
        self.calls.append((boundary, candidate))
        return self.answer


class World:
    def __init__(self, state: Path, *, settings: Settings | None = None, payments: Any = None) -> None:
        self.now = NOW
        self.state = state
        self.settings = settings or make_settings(state)
        self.payments = payments or FakePayments()
        self.chunks, self.scope, self.prover = FakeChunks(), FakeScope(), FakeProver()
        self.policies = FakePolicies(effective_policy(self.settings, TENANT_A))
        self.keys = PayerKeyStore(state / "payers")
        self.signatures = SignatureStore(state / "signatures")
        self.store = MandateStore(state / "mandates")
        self.refusals = RefusalStore(state / "refusals")
        self.book = SpendBook(state / SPEND_LEDGER_NAME, clock=self.clock)
        cards = CardStore(state)
        cards.save((CARD_A, CARD_B))
        self.drafts = Drafts(self.payments, cards)
        self.evidence = charge_evidence(self.keys, self.signatures, self.clock)
        self.standing = Standing(self.keys, self.store, self.book, self.refusals, self.clock)
        self.gate = MandateGate(self.settings, self.standing, self.policies, self.prover)
        self.phone_a, self.phone_b = SoftwareSigner.generate(), SoftwareSigner.generate()
        for tenant, phone in ((TENANT_A, self.phone_a), (TENANT_B, self.phone_b)):
            key = payer_key_from_jwk(phone.public_jwk(), label=f"phone of {tenant.title}", enrolled_at="t")
            self.keys.enroll(tenant.name, key)
        self.authority = Authority(
            settings=self.settings, evidence=self.evidence, drafts=self.drafts, chunks=self.chunks,
            scope=self.scope, mandates=self.gate,
        )  # fmt: skip
        self.gateway = FakeGateway(self.approve)

    def clock(self) -> datetime:
        return self.now

    def draft(self, charge: Charge, **overrides: Any) -> None:
        """The charge is a draft at Stripe; ``overrides`` makes Stripe say something else."""
        self.payments.known[charge.payment_id] = make_payment(charge, **overrides)

    def propose(
        self, charge: Charge, sandbox: str = TENANT_A.sandbox, chunk_id: str = CHUNK, note: str = "",
        program: str = "/usr/bin/bash",
    ) -> dict[str, Any]:
        """Draft the charge at Stripe and ask the gateway for the route that would confirm it."""
        self.draft(charge)
        rule = charge_rule(charge.payment_id, binaries=(program,))
        self.ask(rule, sandbox, chunk_id, note)
        return rule

    def ask(
        self, rule: dict[str, Any], sandbox: str = TENANT_A.sandbox, chunk_id: str = CHUNK, note: str = ""
    ) -> None:
        """The agent asks for this rule; it waits at the gateway."""
        self.chunks.rules[(sandbox, chunk_id)] = rule
        self.gateway.offer(rule, sandbox, chunk_id, note)

    def sandboxes_of(self, tenant: Tenant) -> tuple[str, ...]:
        if self.scope.broken:
            raise ScopeError("gateway unreachable")
        return tuple(name for name, tenants in self.scope.sandboxes.items() if tenant in tenants)

    def statement(
        self, charge: Charge, *, tenant: Tenant = TENANT_A, sandbox: str = TENANT_A.sandbox,
        chunk_id: str = CHUNK, review_token: str = TOKEN, ttl: int = 600,
    ) -> bytes:  # fmt: skip
        route = charge_route(charge_rule(charge.payment_id), self.settings.processor, self.settings.agent_binaries)
        return build_statement(
            tenant=tenant, sandbox=sandbox, chunk_id=chunk_id, review_token=review_token, route=route,
            charge=charge, now=self.now, ttl_seconds=ttl,
        ).to_bytes()  # fmt: skip

    def sign(self, charge: Charge, phone: SoftwareSigner | None = None, **terms: Any) -> None:
        envelope = (phone or self.phone_a).sign(self.statement(charge, **terms))
        self.signatures.put(charge.payment_id, envelope)

    def approve(
        self, sandbox: str = TENANT_A.sandbox, chunk_id: str = CHUNK, review_token: str = TOKEN
    ) -> Decision:
        return decide_approval(self.authority, sandbox, chunk_id, review_token)

    def allow_in_advance(
        self, *, daily: int = 10_000, monthly: int = 25_000, days: int = 30, card: CardOnFile = CARD_A,
        phone: SoftwareSigner | None = None, tenant: Tenant = TENANT_A, mandate_id: str = "m-1",
    ) -> Mandate:  # fmt: skip
        """The customer signs a standing permission: up to USD 100 a day, USD 250 a month."""
        boundary = boundary_for(self.policies.policy, self.settings)
        save_boundary(self.state, boundary)
        mandate = new_mandate(
            card=card, mandate_id=mandate_id, boundary_sha256=boundary_hash(boundary), daily_minor=daily,
            monthly_minor=monthly, now=self.now, days=days,
        )  # fmt: skip
        self.store.put_signed(tenant.name, (phone or self.phone_a).sign(mandate.to_bytes()))
        return mandate
