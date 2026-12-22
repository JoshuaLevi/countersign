"""Every charge on a customer's card, next to who said yes to it.

The gateway cannot stop somebody who charges the card outside it, for example
by hand in Stripe's dashboard. It can make that visible: this lists what Stripe
really charged, and looks up the owner's signature for each one in the evidence
log. What nobody signed for stands out, on the owner's own page.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from countersign.audit import VERIFIED, AuditError, SignatureCheck, read_entries, recheck
from countersign.cards import CardOnFile
from countersign.charges import Charge, ChargeError, format_money
from countersign.config import Tenant
from countersign.drafts import Drafts
from countersign.ledger import verify
from countersign.mandates import Mandate
from countersign.spend import SpendBook, SpendError
from countersign.statements import ChargeStatement
from countersign.stripe.client import StripeError
from countersign.stripe.payments import VISIT_KEY, Payment, charge_of
from countersign.verdicts import Refused

SIGNED = "signed"  # the owner signed this very charge
STANDING = "standing"  # it fits a standing permission the owner signed
NOBODY = "nobody"


class HistoryError(Exception):
    """The list cannot be made; an incomplete one would be misleading."""


class Payments(Protocol):
    def payments(self, card: CardOnFile, limit: int = 50) -> tuple[Payment, ...]: ...


@dataclass(frozen=True)
class Line:
    payment_id: str
    at: str
    total: str
    visit: str
    description: str
    items: tuple[str, ...]  # the lines of the bill; empty when it was not one the owner could be shown
    yes: str
    by: str  # the device that signed the charge or the permission

    def to_view(self) -> dict[str, Any]:
        return asdict(self)


def unsigned(lines: Sequence[Line]) -> tuple[Line, ...]:
    return tuple(line for line in lines if line.yes == NOBODY)


@dataclass(frozen=True)
class CardHistory:
    stripe: Payments
    drafts: Drafts
    evidence_log: Path
    book: SpendBook

    def lines(self, tenant: Tenant) -> tuple[Line, ...]:
        """What was charged on this customer's card, newest first."""
        try:
            card = self.drafts.card(tenant)
            charged = [p for p in self.stripe.payments(card) if p.paid or p.received_minor]
            checks = self._signatures(tenant)
            return tuple(self._line(payment, card, checks) for payment in charged)
        except (Refused, StripeError, AuditError, SpendError) as exc:
            raise HistoryError(str(exc)) from exc

    def _signatures(self, tenant: Tenant) -> tuple[SignatureCheck, ...]:
        """This customer's signatures that verify again, from the log alone."""
        if not self.evidence_log.exists():
            return ()
        chain = verify(self.evidence_log)
        if not chain.ok:
            raise AuditError(f"the evidence log is damaged: {chain.message}")
        checks = recheck(read_entries(self.evidence_log))
        return tuple(c for c in checks if c.tenant == tenant.name and c.outcome == VERIFIED)

    def _line(self, payment: Payment, card: CardOnFile, checks: Sequence[SignatureCheck]) -> Line:
        try:
            charge = charge_of(payment, card)
        except ChargeError:
            yes, by, items = NOBODY, "", ()
        else:
            yes, by = self._who(charge, checks)
            items = tuple(item.text for item in charge.items)
        return Line(
            payment_id=payment.payment_id,
            at=payment.created_at,
            total=format_money(payment.received_minor, payment.currency),
            visit=str(payment.metadata.get(VISIT_KEY, "")),
            description=payment.description,
            items=items,
            yes=yes,
            by=by,
        )

    def _who(self, charge: Charge, checks: Sequence[SignatureCheck]) -> tuple[str, str]:
        for check in checks:
            if isinstance(check.signed, ChargeStatement) and check.signed.charge == charge:
                return SIGNED, check.device
        ticket = self.book.ticket(charge.payment_id)
        if ticket is not None and ticket.charge == charge:
            for check in checks:
                if isinstance(check.signed, Mandate) and check.signed.mandate_id == ticket.mandate_id:
                    return STANDING, check.device
        return NOBODY, ""
