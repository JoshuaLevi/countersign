"""What has passed under the standing permissions.

Every charge that passes without its own signature is written here before the
approval is given, in a hash-chained file. The daily and monthly limits add
these up per card, so a new permission for the same card does not start at zero,
and the guard compares the charge with the copy kept here. A line that was removed
or edited breaks the chain and stops all further approvals without a signature.

A ticket is good on the day it was given. A charge that was not made that day
has to pass again, and then counts on the new day only.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from countersign.charges import Charge, ChargeError
from countersign.ledger import Ledger, LedgerError, verify
from countersign.mandates import Mandate, Passed, day_of
from countersign.moments import now_utc

TICKET = "ticket"
SPEND_LEDGER_NAME = "ledger-mandate.jsonl"


class SpendError(Exception):
    """The spend record cannot be trusted or written; callers must refuse."""


@dataclass(frozen=True)
class Ticket:
    """One charge that passed, with a copy of everything the decision was based on."""

    mandate_id: str
    tenant: str
    sandbox: str
    chunk_id: str
    charge: Charge
    at: str = ""

    def to_record(self) -> dict[str, Any]:
        names = ("mandate_id", "tenant", "sandbox", "chunk_id")
        return {**{name: getattr(self, name) for name in names}, "charge": self.charge.to_dict()}

    def given_on(self, now: datetime) -> bool:
        return self.at.startswith(day_of(now))

    @property
    def card(self) -> tuple[str, str, str]:
        return self.tenant, self.charge.customer, self.charge.payment_method

    @staticmethod
    def from_entry(entry: dict[str, Any]) -> Ticket:
        record = dict(entry["record"])
        return Ticket(charge=Charge.from_dict(record.pop("charge")), at=str(entry["ts"]), **record)


class SpendBook:
    def __init__(self, path: Path, clock: Callable[[], datetime] = now_utc) -> None:
        self._path = path
        self._clock = clock

    def _tickets(self) -> tuple[Ticket, ...]:
        if not self._path.exists():
            return ()
        check = verify(self._path)
        if not check.ok:
            raise SpendError(f"the spend record is damaged ({check.message})")
        entries = [json.loads(line) for line in self._path.read_text(encoding="utf-8").splitlines()]
        try:
            return tuple(Ticket.from_entry(e) for e in entries if e.get("kind") == TICKET)
        except (KeyError, TypeError, ChargeError) as exc:
            raise SpendError(f"the spend record is unreadable: {exc}") from exc

    def _latest(self) -> dict[str, Ticket]:
        """Per payment the last ticket it got."""
        return {ticket.charge.payment_id: ticket for ticket in self._tickets()}

    def ticket(self, payment_id: str) -> Ticket | None:
        return self._latest().get(payment_id)

    def passed(self, mandate: Mandate, *, excluding: str = "") -> tuple[Passed, ...]:
        """What passed on this permission's card, also under earlier ones, oldest first.

        ``excluding`` leaves out the payment being judged.
        """
        card = (mandate.tenant, mandate.customer, mandate.payment_method)
        return tuple(
            Passed(ticket.at, ticket.charge)
            for ticket in sorted(self._latest().values(), key=lambda ticket: ticket.at)
            if ticket.card == card and ticket.charge.payment_id != excluding
        )

    def record(self, ticket: Ticket) -> None:
        """Count a charge; judging the same payment again does not count it twice."""
        known = self.ticket(ticket.charge.payment_id)
        if known is not None and known.charge != ticket.charge:
            raise SpendError(f"{ticket.charge.payment_id} passed before as a different charge")
        if known is not None and known.to_record() == ticket.to_record() and known.given_on(self._clock()):
            return
        try:
            Ledger(self._path, self._clock).append(TICKET, ticket.to_record())
        except LedgerError as exc:
            raise SpendError(f"the spend record could not be written: {exc}") from exc
