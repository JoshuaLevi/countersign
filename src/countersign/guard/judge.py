"""The guard's answer to one request.

The gateway opened the route; this is the last look before the key is added and
the card is charged. It trusts nothing that was decided earlier: the signature
is checked again, and the payment is read from Stripe again.
"""

from __future__ import annotations

from dataclasses import dataclass

from countersign.charges import Charge
from countersign.config import Tenant
from countersign.drafts import Drafts
from countersign.evidence import UNSIGNED, Evidence
from countersign.guard.requests import (
    CHARGE,
    DRAFT,
    LIST,
    READ,
    Asked,
    Forward,
    check_headers,
    draft_body,
    draft_key,
    kind_of,
    list_query,
    no_query,
    read_headers,
    write_headers,
)
from countersign.standing import Standing
from countersign.verdicts import Refused

# The customer is not at the screen when the card is charged; Stripe wants to know that.
CHARGE_BODY = b"off_session=true"


@dataclass(frozen=True)
class ChargeGuard:
    drafts: Drafts
    evidence: Evidence
    standing: Standing

    def judge(self, tenant: Tenant, sandbox: str, asked: Asked) -> Forward:
        """What goes to Stripe instead of this request; raises ``Refused`` when nothing does."""
        kind, payment_id = kind_of(asked)
        check_headers(asked)
        if kind == DRAFT:
            return self._draft(tenant, asked)
        if kind == CHARGE:
            no_query(asked)
            if asked.body not in (b"", CHARGE_BODY):
                raise Refused("body_not_allowed", "a charge has no details of its own; they are in what was signed")
            return self._charge(tenant, sandbox, payment_id)
        if asked.body:
            raise Refused("body_not_allowed", "a read has no body")
        if kind == LIST:
            list_query(asked, self.drafts.card(tenant))
            return Forward(LIST, read_headers(), f"payments of {tenant.title}")
        no_query(asked)
        self.drafts.own(tenant, payment_id)
        return Forward(READ, read_headers(), f"payment of {tenant.title}", payment_id)

    def _draft(self, tenant: Tenant, asked: Asked) -> Forward:
        body = draft_body(asked, self.drafts.card(tenant))
        return Forward(DRAFT, write_headers(draft_key(body)), f"draft for {tenant.title}", body=body)

    def _charge(self, tenant: Tenant, sandbox: str, payment_id: str) -> Forward:
        charge = self.drafts.waiting(tenant, payment_id)
        said = f"{self._yes(tenant, sandbox, charge)}: {charge.summary()}"
        return Forward(CHARGE, write_headers(f"confirm-{payment_id}"), said, payment_id, CHARGE_BODY)

    def _yes(self, tenant: Tenant, sandbox: str, charge: Charge) -> str:
        """Who said yes to exactly this charge. Without a yes this raises ``Refused``."""
        try:
            signed = self.evidence.signed(tenant, charge.payment_id)
        except Refused as refused:
            if refused.code != UNSIGNED:
                raise
            mandate = self.standing.confirmed(tenant, sandbox, charge)
            return f"inside the standing permission {mandate.mandate_id} of {tenant.title}"
        if signed.statement.sandbox != sandbox:
            raise Refused("other_sandbox", "the signature is for a charge from another sandbox")
        if signed.statement.charge != charge:
            raise Refused("charge_changed", "the charge at Stripe is not the one the customer signed")
        return f"signed by {signed.device} for {tenant.title}"
