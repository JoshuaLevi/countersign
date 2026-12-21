"""What has passed under each standing permission.

Every charge that passes without its own signature is written here before the
approval is given, in a hash-chained file. The monthly limit adds these up, and
the guard compares the charge with the copy kept here. A line that was removed
or edited breaks the chain and stops all further approvals without a signature.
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
from countersign.mandates import Passed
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

    def ticket(self, payment_id: str) -> Ticket | None:
        return next((t for t in self._tickets() if t.charge.payment_id == payment_id), None)

    def passed(self, mandate_id: str, *, excluding: str = "") -> tuple[Passed, ...]:
        """Every charge under this mandate, oldest first, leaving out the one being judged."""
        return tuple(
            Passed(ticket.at, ticket.charge)
            for ticket in self._tickets()
            if ticket.mandate_id == mandate_id and ticket.charge.payment_id != excluding
        )

    def record(self, ticket: Ticket) -> None:
        """Count a charge; judging the same payment again does not count it twice."""
        known = self.ticket(ticket.charge.payment_id)
        if known is not None:
            if known.to_record() == ticket.to_record():
                return
            raise SpendError(f"{ticket.charge.payment_id} passed before as a different charge")
        try:
            Ledger(self._path, self._clock).append(TICKET, ticket.to_record())
        except LedgerError as exc:
            raise SpendError(f"the spend record could not be written: {exc}") from exc
