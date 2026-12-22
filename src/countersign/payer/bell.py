"""Tells the owner that a bill waits for them, with a message from OpenClaw.

The message is one fixed sentence with the home and the amount. Nothing that the agent wrote is in it, and
there is never a link, so a message with a link is not from the company. The agent can't send one either: its
tools all run in its sandbox, and the OpenClaw that sends these has the company's channel and no agent.
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from countersign.charges import format_money
from countersign.config import Contact, Tenant
from countersign.ledger import Ledger, recent_entries
from countersign.moments import now_utc
from countersign.payer.background import Report, Troubles
from countersign.wiring import PAYER_LEDGER_NAME

if TYPE_CHECKING:
    from countersign.payer.app import CustomerPage

PROFILE = "owner-messages"
TOLD = "owner_told"
LOOK_SECONDS = 5.0
SEND_SECONDS = 120
MOST_A_DAY = 10  # for one home: whoever takes over an agent can't keep a phone ringing
PATIENCE_SECONDS = (30, 60, 120, 300, 600)  # after the first, the second, … failure in a row
REMEMBERED_BYTES = 1_000_000  # of the log, when the page starts again
MOST_REASON = 200

Send = Callable[[Contact, str], None]
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class BellError(Exception):
    """The message did not go out."""


@dataclass(frozen=True)
class Bill:
    """What the owner has to decide about now."""

    chunk_id: str
    payment_id: str
    total: str
    answers: int  # of the agent, to questions that the owner asked about this bill


@dataclass(frozen=True)
class Told:
    day: date
    tenant: str
    payment_id: str


def for_the_owner(page: CustomerPage, tenant: Tenant, skip: Collection[str] = ()) -> tuple[Bill, ...]:
    """The bills that wait for a yes. One that fits the signed limits goes through without the owner."""
    found = []
    for item in page.approvals.pending(tenant, skip)[0]:
        about = page.office.about(tenant, item)
        if about is None or not about["by_itself"]:
            charge = item.statement.charge
            answers = sum(1 for one in page.questions.talk(item)["questions"] if one["answer"])
            total = format_money(charge.amount_minor, charge.currency)
            found.append(Bill(item.proposal.chunk_id, charge.payment_id, total, answers))
    return tuple(found)


def words(company: str, tenant: Tenant, bill: Bill) -> str:
    news = (
        f"your question about the bill of {bill.total} for {tenant.title} has an answer"
        if bill.answers
        else f"a bill of {bill.total} for {tenant.title} waits for your yes or no"
    )
    return f"{company}: {news}. Open your page to see it. This message never has a link in it."


def _reason(printed: str) -> str:
    """The first line of what OpenClaw says went wrong; the rest is advice for whoever set it up."""
    try:
        said = str(json.loads(printed)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        said = "no reason given"
    return (said.splitlines() or [""])[0][:MOST_REASON]


def through_openclaw(contact: Contact, text: str, run: Runner = subprocess.run) -> None:
    command = [
        "openclaw", "--profile", PROFILE, "message", "send", f"--channel={contact.channel}",
        f"--target={contact.target}", f"--message={text}", "--json",
    ]  # fmt: skip
    how: dict[str, Any] = {"capture_output": True, "text": True, "check": False, "stdin": subprocess.DEVNULL}
    try:
        done = run(command, timeout=SEND_SECONDS, **how)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BellError(f"openclaw could not be asked: {type(exc).__name__}") from exc
    if done.returncode:
        raise BellError(f"openclaw did not send it: {_reason(done.stdout)}")


def already_told(ledger_path: Path) -> tuple[Told, ...]:
    """What earlier runs of the page said, so that a restart does not say it again."""
    return tuple(
        Told(
            datetime.fromisoformat(entry["ts"]).astimezone(UTC).date(),
            str(entry["record"].get("tenant")),
            str(entry["record"].get("payment_id")),
        )
        for entry in recent_entries(ledger_path, REMEMBERED_BYTES)
        if entry.get("kind") == TOLD
    )


@dataclass
class Bell:
    """Rings once for a bill, and once more for every answer to a question of the owner about it."""

    bills: Callable[[Tenant, Collection[str]], Iterable[Bill]]
    company: str
    tenants: Sequence[Tenant]
    ledger: Ledger
    send: Send
    report: Report
    clock: Callable[[], datetime] = now_utc
    told: tuple[Told, ...] = ()
    _settled: frozenset[str] = frozenset()  # requests that need no message (any more)
    _failures: dict[str, int] = field(default_factory=dict)
    _quiet_until: dict[str, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._troubles = Troubles(self.report, "owner's message")

    def _ring(self, tenant: Tenant, contact: Contact, bill: Bill) -> None:
        today = self.clock().astimezone(UTC).date()
        if sum(1 for one in self.told if (one.day, one.tenant) == (today, tenant.name)) >= MOST_A_DAY:
            raise BellError(f"{MOST_A_DAY} messages today, so the rest is only on the page")
        text = words(self.company, tenant, bill)
        self.send(contact, text)
        self.told = (*self.told, Told(today, tenant.name, bill.payment_id))
        record = {"tenant": tenant.name, "payment_id": bill.payment_id, "channel": contact.channel, "message": text}
        self.ledger.append(TOLD, record)

    def _look(self, tenant: Tenant, contact: Contact) -> None:
        for bill in self.bills(tenant, self._settled):
            if sum(1 for one in self.told if one.payment_id == bill.payment_id) <= bill.answers:
                self._ring(tenant, contact, bill)
            self._settled |= {bill.chunk_id}

    def round(self) -> None:
        for tenant in self.tenants:
            now, until = self.clock(), self._quiet_until.get(tenant.name)
            if tenant.tell is None or (until is not None and now < until):
                continue
            trouble, failures = "", 0
            try:
                self._look(tenant, tenant.tell)
            except Exception as exc:  # noqa: BLE001 - one home's trouble must not silence the others
                trouble, failures = str(exc), self._failures.get(tenant.name, 0) + 1
                wait = PATIENCE_SECONDS[min(failures, len(PATIENCE_SECONDS)) - 1]
                self._quiet_until[tenant.name] = now + timedelta(seconds=wait)
            self._failures[tenant.name] = failures
            self._troubles.note(tenant.name, trouble)

    def run(self, stop: threading.Event, seconds: float = LOOK_SECONDS) -> None:
        while not stop.wait(seconds):
            self.round()


def bell_of(page: CustomerPage, report: Report, send: Send = through_openclaw) -> Bell:
    settings, path = page.settings, page.settings.state_dir / PAYER_LEDGER_NAME
    look = partial(for_the_owner, page)
    return Bell(look, settings.company, settings.tenants, Ledger(path), send, report, told=already_told(path))
