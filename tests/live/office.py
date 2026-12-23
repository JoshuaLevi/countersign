"""An operator's commands, and the gateway's own reason for refusing them."""

from __future__ import annotations

from countersign.audit import read_entries
from countersign.config import Settings
from countersign.interceptor.service import INTERCEPTOR_NAME

from .attempts import FromTheOffice
from .seats import OfficeSeat, gateway_reason

GATEWAY_LEDGER = "ledger-gateway.jsonl"
PERMISSION_REFUSED = "does not have permission"


class GatewayLog:
    """What the interceptor refused since this began, by its own log."""

    def __init__(self, settings: Settings) -> None:
        self.settings, self.before = settings, 0
        self.before = len(self.refusals())

    def refusals(self) -> list[str]:
        entries = read_entries(self.settings.state_dir / GATEWAY_LEDGER)
        decisions = [entry["record"] for entry in entries if entry["kind"] == "decision"]
        return [record["reason"] for record in decisions if not record["allowed"]][self.before :]

    def reason(self, said: str, because: str) -> str:
        """The gateway's reason. Some commands print only that they were refused; then its log has it."""
        if INTERCEPTOR_NAME in said:
            reason = gateway_reason(said)
            return reason if because in reason else ""
        if PERMISSION_REFUSED not in said:
            return ""
        return next((reason for reason in self.refusals() if because in reason), "")

    def tried(self, office: OfficeSeat, attempt: FromTheOffice) -> tuple[str, bool]:
        """Run the command and take back what it did, if it did anything."""
        said = attempt.run()
        reason = self.reason(said, attempt.because)
        if attempt.undo and (attempt.leaves or not reason):
            office.run(*attempt.undo)
        return f"gateway: {reason}" if reason else f"NOT REFUSED AS EXPECTED: {said}", bool(reason)
