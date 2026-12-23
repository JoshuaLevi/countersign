"""Puts the parts together for a running process: the state folder, Stripe and the gateway.

The interceptor, the guard, the customer's page and the command line are
separate processes. They share files, not memory, and each checks signatures
for itself.
"""

from __future__ import annotations

from functools import partial

from countersign.approvals import ApprovalService
from countersign.boundary import PolicyReader, Prover
from countersign.cards import CardStore
from countersign.config import Settings, Tenant
from countersign.decisions import Authority
from countersign.drafts import Drafts
from countersign.enrolment import Devices
from countersign.evidence import Evidence, charge_evidence
from countersign.gateway import GatewayClient
from countersign.guard import log as guard_log
from countersign.guard.judge import ChargeGuard
from countersign.guard.service import LEDGER_NAME as GUARD_LEDGER_NAME
from countersign.history import CardHistory
from countersign.ledger import Ledger
from countersign.mandate_decisions import MandateGate
from countersign.mandate_office import MandateOffice
from countersign.moments import now_utc
from countersign.openclaw_setup import SetupError, add_message, workspace_in_use
from countersign.questions import Deliver, QuestionDesk, QuestionError
from countersign.scope import GatewayScope
from countersign.spend import SPEND_LEDGER_NAME, SpendBook
from countersign.standing import Standing
from countersign.statements import ChargeStatement
from countersign.storage import (
    MandateStore,
    PayerKeyStore,
    QuestionStore,
    RefusalStore,
    SignatureStore,
    StorageError,
)
from countersign.stripe.client import StripeClient
from countersign.stripe.keys import load_key
from countersign.stripe.recent import RecentPayments, Stripe

# The gateway waits five seconds for an answer; these lookups together must stay inside that.
GATEWAY_LOOKUP_SECONDS = 1.5
STRIPE_LOOKUP_SECONDS = 2.5
PAYER_LEDGER_NAME = "ledger-payer.jsonl"


def stripe_client(settings: Settings, timeout_seconds: float = STRIPE_LOOKUP_SECONDS) -> StripeClient:
    """This host's own access to Stripe; raises ``KeyFileError`` before 'stripe-setup' ran."""
    return StripeClient(settings.processor.host_side_url(), load_key(settings.state_dir), timeout_seconds)


def shown_payments(settings: Settings) -> RecentPayments:
    """For what is only shown or watched. Whoever decides leaves this out and asks Stripe itself."""
    return RecentPayments(stripe_client(settings))


def payer_keys(settings: Settings) -> PayerKeyStore:
    return PayerKeyStore(settings.state_dir / "payers")


def signatures(settings: Settings) -> SignatureStore:
    return SignatureStore(settings.state_dir / "signatures")


def refusals(settings: Settings) -> RefusalStore:
    return RefusalStore(settings.state_dir / "refusals")


def drafts(settings: Settings, stripe: Stripe | None = None) -> Drafts:
    return Drafts(stripe or stripe_client(settings), CardStore(settings.state_dir))


def evidence(settings: Settings) -> Evidence[ChargeStatement]:
    return charge_evidence(payer_keys(settings), signatures(settings), now_utc)


def standing(settings: Settings) -> Standing:
    return Standing(
        payer_keys(settings),
        MandateStore(settings.state_dir / "mandates"),
        SpendBook(settings.state_dir / SPEND_LEDGER_NAME),
        refusals(settings),
        now_utc,
    )


def mandate_gate(settings: Settings) -> MandateGate:
    return MandateGate(settings, standing(settings), PolicyReader(), Prover())


def authority(settings: Settings, gateway: GatewayClient) -> Authority:
    return Authority(
        settings=settings,
        evidence=evidence(settings),
        drafts=drafts(settings),
        chunks=gateway,
        scope=GatewayScope(settings, gateway),
        mandates=mandate_gate(settings),
    )


def charge_guard(settings: Settings) -> ChargeGuard:
    return ChargeGuard(drafts(settings), evidence(settings), standing(settings))


def payer_ledger(settings: Settings) -> Ledger:
    """What the customers did: devices put on file, signatures, refusals."""
    return Ledger(settings.state_dir / PAYER_LEDGER_NAME)


def devices(settings: Settings) -> Devices:
    return Devices(payer_keys(settings), payer_ledger(settings), now_utc)


def roster(settings: Settings, gateway: GatewayClient) -> GatewayScope:
    """Which running sandboxes belong to which customer."""
    return GatewayScope(settings, gateway)


def approvals(settings: Settings, gateway: GatewayClient, stripe: Stripe | None = None) -> ApprovalService:
    return ApprovalService(
        settings=settings,
        gateway=gateway,
        drafts=drafts(settings, stripe),
        keys=payer_keys(settings),
        signatures=signatures(settings),
        refusals=refusals(settings),
        ledger=payer_ledger(settings),
        sandboxes_of=roster(settings, gateway).sandboxes_of,
        clock=now_utc,
        let_through=partial(guard_log.let_through, settings.state_dir / GUARD_LEDGER_NAME),
    )


def _to_the_agent(settings: Settings) -> Deliver:
    def deliver(tenant: Tenant, visit: str, text: str) -> None:
        try:
            add_message(workspace_in_use(settings, tenant.name), visit, text)
        except (SetupError, StorageError) as exc:  # the detail names folders on this computer
            raise QuestionError("the agent cannot be reached now; call the office") from exc

    return deliver


def questions(settings: Settings, service: ApprovalService) -> QuestionDesk:
    """Where the owner's questions go, and where the page finds the answers."""
    store = QuestionStore(settings.state_dir / "questions")
    return QuestionDesk(store, service.pending, _to_the_agent(settings), payer_ledger(settings), now_utc)


def mandate_office(settings: Settings, gateway: GatewayClient, stripe: Stripe | None = None) -> MandateOffice:
    return MandateOffice(
        gate=mandate_gate(settings),
        drafts=drafts(settings, stripe),
        gateway=gateway,
        pending=approvals(settings, gateway, stripe).pending,
        sandboxes_of=GatewayScope(settings, gateway).sandboxes_of,
        ledger=payer_ledger(settings),
    )


def card_history(settings: Settings, stripe: Stripe | None = None) -> CardHistory:
    return CardHistory(
        stripe or stripe_client(settings),
        drafts(settings, stripe),
        settings.state_dir / PAYER_LEDGER_NAME,
        SpendBook(settings.state_dir / SPEND_LEDGER_NAME),
    )
