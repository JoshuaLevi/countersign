"""What has been approved under each mandate.

Every order approved inside a mandate is written here before the approval is
given, in a hash-chained file. The budget check adds these up, so a line that
was removed or edited to make room breaks the chain and stops all further
approvals without a signature.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from countersign.ledger import Ledger, LedgerError, verify

TICKET = "ticket"
SPEND_LEDGER_NAME = "ledger-mandate.jsonl"


class SpendError(Exception):
    """The spend record cannot be trusted or written; callers must refuse."""


class SpendBook:
    def __init__(self, path: Path) -> None:
        self._path = path

    def entries(self, mandate_id: str) -> list[dict[str, Any]]:
        """Every order approved under this mandate, oldest first: when, which, how much."""
        if not self._path.exists():
            return []
        check = verify(self._path)
        if not check.ok:
            raise SpendError(f"the spend record is damaged ({check.message})")
        found: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            record = entry.get("record", {})
            if entry.get("kind") == TICKET and record.get("mandate_id") == mandate_id:
                found.append(
                    {
                        "at": str(entry.get("ts", "")),
                        "order_digest": str(record["order_digest"]),
                        "total_minor": int(record["total_minor"]),
                    }
                )
        return found

    def tickets(self, mandate_id: str) -> dict[str, int]:
        """Order digest -> amount, for every order approved under this mandate."""
        return {item["order_digest"]: item["total_minor"] for item in self.entries(mandate_id)}

    def spent(self, mandate_id: str, *, excluding: str = "") -> int:
        """Total approved under the mandate, leaving out one order (the one being judged)."""
        return sum(amount for digest, amount in self.tickets(mandate_id).items() if digest != excluding)

    def record(
        self, *, mandate_id: str, tenant: str, chunk_id: str, order_digest: str, total_minor: int
    ) -> None:
        """Count an order against the mandate; an order is only ever counted once."""
        if order_digest in self.tickets(mandate_id):
            return
        ticket = {
            "mandate_id": mandate_id,
            "tenant": tenant,
            "chunk_id": chunk_id,
            "order_digest": order_digest,
            "total_minor": total_minor,
        }
        try:
            Ledger(self._path).append(TICKET, ticket)
        except LedgerError as exc:
            raise SpendError(f"the spend record could not be written: {exc}") from exc
