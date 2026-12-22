"""Standing permissions that hold, and what has passed under them.

The gateway interceptor asks this before it lets a charge through without its
own signature. The guard asks again at the moment the card would be charged.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from countersign.charges import Charge
from countersign.config import Tenant
from countersign.evidence import NOT_SIGNED, UNSIGNED
from countersign.mandates import Mandate, breaches
from countersign.signing import SignatureError, verify_envelope
from countersign.spend import SpendBook, SpendError, Ticket
from countersign.storage import MandateStore, PayerKeyStore, Refusal, RefusalStore, StorageError
from countersign.verdicts import Refused


@dataclass(frozen=True)
class Standing:
    keys: PayerKeyStore
    store: MandateStore
    book: SpendBook
    refusals: RefusalStore
    clock: Callable[[], datetime]

    def in_force(self, tenant: Tenant) -> Mandate | None:
        """The customer's validly signed permission. One that does not check out is refused."""
        try:
            signed = self.store.signed(tenant.name)
            if signed is None:
                return None
            key = self.keys.find(tenant.name, signed.envelope.key_id)
        except StorageError as exc:
            raise _invalid(f"is unreadable: {exc}") from exc
        if signed.mandate.tenant != tenant.name:
            raise _invalid("belongs to another customer")
        if key is None:
            raise _invalid("does not count: the device it was signed with is not on file")
        try:
            verify_envelope(signed.envelope, key)
        except SignatureError as exc:
            raise _invalid(f"has a signature that does not check out: {exc}") from exc
        return signed.mandate

    def outside(self, mandate: Mandate, charge: Charge) -> tuple[str, ...]:
        """Every reason this charge does not fit; empty means it fits."""
        try:
            passed = self.book.passed(mandate, excluding=charge.payment_id)
            refusals = self.refusals.of(mandate.tenant)
        except SpendError as exc:
            raise Refused("spend_record", str(exc)) from exc
        except StorageError as exc:
            raise Refused("storage_error", f"the record of refused bills is unreadable: {exc}") from exc
        return (*_said_no(refusals, charge), *breaches(mandate, charge, passed, self.clock()))

    def ticket(self, payment_id: str) -> Ticket | None:
        try:
            return self.book.ticket(payment_id)
        except SpendError as exc:
            raise Refused("spend_record", str(exc)) from exc

    def confirmed(self, tenant: Tenant, sandbox: str, charge: Charge) -> Mandate:
        """This very charge passed the gateway, under a permission that still holds."""
        mandate, ticket = self.in_force(tenant), self.ticket(charge.payment_id)
        if mandate is None or ticket is None:
            raise Refused(UNSIGNED, f"{NOT_SIGNED}: {tenant.title}, {charge.summary()}")
        if (ticket.mandate_id, ticket.tenant, ticket.sandbox) != (mandate.mandate_id, tenant.name, sandbox):
            raise Refused("wrong_ticket", "this charge passed under another permission or in another sandbox")
        if ticket.charge != charge:
            raise Refused("charge_changed", "the charge changed after it passed the gateway")
        if not ticket.given_on(self.clock()):
            # Otherwise approvals could be saved up and spent together, past the limits of that day.
            raise Refused("old_approval", "this charge passed on an earlier day and has to be asked for again")
        problems = self.outside(mandate, charge)
        if problems:
            raise Refused("outside_mandate", "; ".join(problems))
        return mandate


def _said_no(refusals: Sequence[Refusal], charge: Charge) -> tuple[str, ...]:
    """A no is about the work, so a smaller bill for the same visit is a question again.

    Only as long as the same card is on file: another card needs a new permission anyway.
    """
    if any(no.payment_id == charge.payment_id for no in refusals):
        return ("this bill was refused before",)
    if any((no.customer, no.visit) == (charge.customer, charge.visit) for no in refusals):
        return (f"an earlier bill for visit {charge.visit} was refused",)
    return ()


def _invalid(what: str) -> Refused:
    return Refused("mandate_invalid", f"the standing permission on file {what}")
