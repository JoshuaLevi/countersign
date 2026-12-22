"""Tells the owner what they would want to know at once, with a message from OpenClaw: a bill waits for
them, their question has an answer, or their card was charged without asking them.

The message is one fixed sentence with the customer and the amount. Nothing that the agent wrote is in it, and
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
from countersign.history import NOBODY, STANDING, Line
from countersign.ledger import Ledger, recent_entries
from countersign.moments import now_utc
from countersign.payer.background import Report, Troubles
from countersign.storage import SeenStore
from countersign.wiring import PAYER_LEDGER_NAME

if TYPE_CHECKING:
    from countersign.payer.app import CustomerPage

PROFILE = "owner-messages"
TOLD = "owner_told"
BILL = "bill"  # what a message was about. For a charge that is who said yes to it, in the words of the history
LOOK_SECONDS = 5.0
CHARGES_EVERY = timedelta(minutes=5)
SEND_SECONDS = 120
MOST_A_DAY = 10  # of one kind, for one customer: whoever takes over an agent can't keep a phone ringing
PATIENCE_SECONDS = (30, 60, 120, 300, 600)  # after the first, the second, … failure in a row
REMEMBERED_BYTES = 1_000_000  # of the log, when the page starts again
MOST_REASON = 200
# A charge that the owner signed a moment ago is no news to them. These two are.
NOT_ASKED = {NOBODY: " without your approval. Ask us about it", STANDING: ", inside the limits you signed"}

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
    about: str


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


def about_bill(tenant: Tenant, bill: Bill) -> str:
    if bill.answers:
        return f"your question about the bill of {bill.total} for {tenant.title} has an answer"
    return f"a bill of {bill.total} for {tenant.title} waits for your yes or no"


def about_charge(tenant: Tenant, charge: Line) -> str:
    """Only for a charge the owner was not asked about."""
    return f"{charge.total} was charged for {tenant.title}{NOT_ASKED[charge.yes]}"


def words(company: str, news: str) -> str:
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
            str(entry["record"].get("about", BILL)),
        )
        for entry in recent_entries(ledger_path, REMEMBERED_BYTES)
        if entry.get("kind") == TOLD
    )


@dataclass
class Bell:
    """Rings for a bill that waits, for every answer about it, and for a charge the owner was not asked about."""

    bills: Callable[[Tenant, Collection[str]], Iterable[Bill]]
    charges: Callable[[Tenant], Iterable[Line]]
    company: str
    tenants: Sequence[Tenant]
    ledger: Ledger
    seen: SeenStore
    send: Send
    report: Report
    clock: Callable[[], datetime] = now_utc
    told: tuple[Told, ...] = ()
    charges_every: timedelta = CHARGES_EVERY
    _settled: frozenset[str] = frozenset()  # requests that need no message (any more)
    _failures: dict[str, int] = field(default_factory=dict)
    _quiet_until: dict[str, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._troubles = Troubles(self.report, "owner's message")

    def _ring(self, tenant: Tenant, contact: Contact, about: str, payment_id: str, news: str) -> None:
        today = self.clock().astimezone(UTC).date()
        if sum(1 for one in self.told if (one.day, one.tenant, one.about) == (today, tenant.name, about)) >= MOST_A_DAY:
            raise BellError(f"{MOST_A_DAY} messages today, so the rest is only on the page")
        text = words(self.company, news)
        self.send(contact, text)
        self.told = (*self.told, Told(today, tenant.name, payment_id, about))
        record = {"tenant": tenant.name, "payment_id": payment_id, "about": about, "channel": contact.channel, "message": text}
        self.ledger.append(TOLD, record)

    def _tell_bills(self, tenant: Tenant, contact: Contact) -> None:
        for bill in self.bills(tenant, self._settled):
            before = sum(1 for one in self.told if (one.payment_id, one.about) == (bill.payment_id, BILL))
            if before <= bill.answers:
                self._ring(tenant, contact, BILL, bill.payment_id, about_bill(tenant, bill))
            self._settled |= {bill.chunk_id}

    def _tell_charges(self, tenant: Tenant, contact: Contact) -> None:
        """What was on the card at the very first look is no news."""
        charges, seen = tuple(self.charges(tenant)), self.seen.of(tenant.name)
        if seen is None:
            self.seen.add(tenant.name, (charge.payment_id for charge in charges))
            return
        for charge in sorted(charges, key=lambda charge: charge.yes != NOBODY):  # what is wrong goes first
            if charge.payment_id in seen:
                continue
            if charge.yes in NOT_ASKED:
                self._ring(tenant, contact, charge.yes, charge.payment_id, about_charge(tenant, charge))
            self.seen.add(tenant.name, (charge.payment_id,))

    def _turn(self, name: str, tell: Callable[[], None], rest: timedelta) -> None:
        """Trouble with one thing must not silence the others. It is tried again later, and then later still."""
        now, until = self.clock(), self._quiet_until.get(name)
        if until is not None and now < until:
            return
        trouble, failures = "", 0
        try:
            tell()
        except Exception as exc:  # noqa: BLE001 - whatever it is, the bell keeps working
            trouble, failures = str(exc), self._failures.get(name, 0) + 1
            rest = timedelta(seconds=PATIENCE_SECONDS[min(failures, len(PATIENCE_SECONDS)) - 1])
        self._quiet_until[name], self._failures[name] = now + rest, failures
        self._troubles.note(name, trouble)

    def round(self) -> None:
        for tenant in self.tenants:
            if tenant.tell is not None:
                bills, charges = (partial(tell, tenant, tenant.tell) for tell in (self._tell_bills, self._tell_charges))
                self._turn(tenant.name, bills, timedelta())
                self._turn(f"{tenant.name}, charges", charges, self.charges_every)

    def run(self, stop: threading.Event, seconds: float = LOOK_SECONDS) -> None:
        while not stop.wait(seconds):
            self.round()


def bell_of(
    page: CustomerPage, report: Report, send: Send = through_openclaw, charges_every: timedelta = CHARGES_EVERY
) -> Bell:
    settings, path = page.settings, page.settings.state_dir / PAYER_LEDGER_NAME
    return Bell(
        partial(for_the_owner, page), page.history.lines, settings.company, settings.tenants, Ledger(path),
        SeenStore(settings.state_dir / "seen"), send, report, told=already_told(path), charges_every=charges_every,
    )  # fmt: skip
