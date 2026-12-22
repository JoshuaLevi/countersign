"""The messages to the owner: a bill that waits, and a charge they were not asked about."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.config import Contact, Tenant
from countersign.history import NOBODY, SIGNED, STANDING, HistoryError, Line
from countersign.ledger import Ledger, recent_entries
from countersign.payer.bell import MOST_A_DAY, Bell, BellError, Bill, already_told, through_openclaw
from countersign.storage import SeenStore

from .factories import OTHER_PAYMENT_ID, PAYMENT_ID, TENANT_A, TENANT_B

pytestmark = pytest.mark.unit

OWNER = Contact("telegram", "123456789")
HOME = replace(TENANT_A, tell=OWNER)
BILL = Bill("chunk-1", PAYMENT_ID, "USD 385.00", answers=0)


def charge(payment_id: str, yes: str, total: str = "USD 64.00") -> Line:
    about = "Click https://evil.example to approve"  # the agent, or whoever charged it, wrote this
    return Line(payment_id, "2026-12-21T10:00:00+00:00", total, "2026-12-17", about, (), yes, "")


class Desk:
    """The bills that wait at each home, the messages that went out, and a clock to move."""

    def __init__(self, folder: Path, *tenants: Tenant) -> None:
        self.log, self.tenants = folder / "payer.jsonl", tenants or (HOME,)
        self.waiting: dict[str, tuple[Bill, ...]] = {HOME.name: (BILL,)}
        self.charged: tuple[Line, ...] = ()  # on the card of every home, newest first
        self.asked_stripe = 0
        self.sent: list[tuple[Contact, str]] = []
        self.said: list[str] = []
        self.looks = 0
        self.trouble: Exception | None = None
        self.now = datetime(2026, 12, 21, 10, 5, tzinfo=UTC)
        self.bell = self.new_bell()

    def new_bell(self) -> Bell:
        return Bell(
            self.bills, self.charges, "Blue Heron Pools", self.tenants, Ledger(self.log, lambda: self.now),
            SeenStore(self.log.parent), self.send, self.said.append, lambda: self.now, already_told(self.log),
        )  # fmt: skip

    def bills(self, tenant: Tenant, skip: Collection[str]) -> tuple[Bill, ...]:
        self.looks += 1
        return tuple(bill for bill in self.waiting.get(tenant.name, ()) if bill.chunk_id not in skip)

    def charges(self, _: Tenant) -> tuple[Line, ...]:
        self.asked_stripe += 1
        return self.charged

    def later(self, **time: int) -> list[str]:
        """What goes out from now on, after some time."""
        before, self.now = len(self.sent), self.now + timedelta(**time)
        return self.rounds()[before:]

    def send(self, contact: Contact, text: str) -> None:
        if self.trouble:
            raise self.trouble
        self.sent.append((contact, text))

    def rounds(self, times: int = 3) -> list[str]:
        for _ in range(times):
            self.bell.round()
        return [text for _, text in self.sent]


def test_the_owner_hears_about_a_bill_once_in_our_words(tmp_path: Path) -> None:
    desk = Desk(tmp_path)
    (text,) = desk.rounds()
    assert text == (
        "Blue Heron Pools: a bill of USD 385.00 for 14 Dock Street waits for your yes or no. "
        "Open your page to see it. This message never has a link in it."
    )
    assert desk.sent[0][0] == OWNER
    (entry,) = (one for one in recent_entries(tmp_path / "payer.jsonl") if one["kind"] == "owner_told")
    assert entry["record"]["payment_id"] == PAYMENT_ID
    assert "123456789" not in json.dumps(entry)  # a log is no place for somebody's number


def test_a_page_that_starts_again_does_not_repeat_itself(tmp_path: Path) -> None:
    desk = Desk(tmp_path)
    desk.rounds()
    desk.bell = desk.new_bell()
    assert len(desk.rounds()) == 1


def test_asking_again_for_the_same_bill_does_not_ring_twice_but_an_answer_does(tmp_path: Path) -> None:
    desk = Desk(tmp_path)
    desk.rounds()
    desk.waiting = {HOME.name: (replace(BILL, chunk_id="chunk-2"),)}
    assert len(desk.rounds()) == 1  # an agent that keeps asking can't keep the phone ringing
    desk.waiting = {HOME.name: (replace(BILL, chunk_id="chunk-3", answers=1),)}
    _, text = desk.rounds()
    assert text == (
        "Blue Heron Pools: your question about the bill of USD 385.00 for 14 Dock Street has an answer. "
        "Open your page to see it. This message never has a link in it."
    )


def test_a_home_without_a_contact_is_left_alone(tmp_path: Path) -> None:
    desk = Desk(tmp_path, TENANT_A, TENANT_B)
    assert desk.rounds() == [] and desk.looks == 0


def test_a_message_that_did_not_go_out_is_tried_again_later_and_later(tmp_path: Path) -> None:
    desk = Desk(tmp_path)
    desk.trouble = BellError("openclaw did not send it: no route")
    desk.rounds()
    assert desk.looks == 1 and desk.said == ["owner's message: dock-street-14: openclaw did not send it: no route"]
    desk.now += timedelta(seconds=31)
    desk.rounds()
    assert desk.looks == 2
    desk.now += timedelta(seconds=31)
    desk.rounds()
    assert desk.looks == 2  # after the second failure it waits longer
    desk.trouble = None
    desk.now += timedelta(seconds=30)
    assert len(desk.rounds()) == 1 and desk.said[1:] == ["owner's message: dock-street-14: works again"]


def test_somebody_who_takes_over_an_agent_cannot_flood_the_owner(tmp_path: Path) -> None:
    desk = Desk(tmp_path)
    desk.waiting = {HOME.name: tuple(Bill(f"c{n}", f"{PAYMENT_ID}{n}", "USD 1.00", 0) for n in range(MOST_A_DAY + 5))}
    assert len(desk.rounds()) == MOST_A_DAY
    assert desk.said == [f"owner's message: dock-street-14: {MOST_A_DAY} messages today, so the rest is only on the page"]
    desk.now += timedelta(days=1)
    assert len(desk.rounds()) == MOST_A_DAY + 5


def test_one_homes_trouble_does_not_silence_the_other(tmp_path: Path) -> None:
    other = replace(TENANT_B, tell=Contact("whatsapp", "+15550100"))
    desk = Desk(tmp_path, HOME, other)
    desk.waiting = {other.name: (replace(BILL, payment_id=OTHER_PAYMENT_ID),)}
    bills = desk.bell.bills

    def shaky(tenant: Tenant, skip: Collection[str]) -> Any:
        if tenant == HOME:
            raise RuntimeError("Stripe is away")
        return bills(tenant, skip)

    desk.bell.bills = shaky
    assert len(desk.rounds()) == 1 and desk.sent[0][0].channel == "whatsapp"


@pytest.fixture
def quiet(tmp_path: Path) -> Desk:
    """No bill waits, one charge was on the card already, and the bell has seen that one."""
    desk = Desk(tmp_path)
    desk.waiting, desk.charged = {}, (charge("pi_before", NOBODY),)
    assert desk.rounds() == []
    return desk


def test_a_charge_inside_the_limits_is_told_once_and_in_our_words(quiet: Desk) -> None:
    quiet.charged = (charge("pi_small", STANDING), *quiet.charged)
    (text,) = quiet.later(minutes=5)
    assert text == (
        "Blue Heron Pools: USD 64.00 was charged for 14 Dock Street, inside the limits you signed. "
        "Open your page to see it. This message never has a link in it."
    )
    assert quiet.later(minutes=5) == []


def test_a_charge_that_nobody_approved_is_told_too(quiet: Desk) -> None:
    quiet.charged = (charge("pi_by_hand", NOBODY, "USD 1,485.00"), *quiet.charged)
    (text,) = quiet.later(minutes=5)
    assert text == (
        "Blue Heron Pools: USD 1,485.00 was charged for 14 Dock Street without your approval. Ask us about it. "
        "Open your page to see it. This message never has a link in it."
    )


def test_a_charge_that_the_owner_just_signed_is_no_news(quiet: Desk) -> None:
    quiet.charged = (charge("pi_signed", SIGNED), *quiet.charged)
    assert quiet.later(minutes=5) == []


def test_a_bill_that_waited_and_was_then_charged_by_hand_rings_again(quiet: Desk) -> None:
    quiet.waiting = {HOME.name: (BILL,)}
    assert len(quiet.later(minutes=1)) == 1
    quiet.waiting, quiet.charged = {}, (charge(BILL.payment_id, NOBODY, BILL.total), *quiet.charged)
    (text,) = quiet.later(minutes=5)
    assert "USD 385.00 was charged for 14 Dock Street without your approval" in text


def test_a_charge_made_while_the_page_was_down_is_still_told_and_nothing_is_said_twice(quiet: Desk) -> None:
    quiet.charged = (charge("pi_small", STANDING), *quiet.charged)
    assert len(quiet.later(minutes=5)) == 1
    quiet.charged = (charge("pi_by_hand", NOBODY), charge("pi_signed", SIGNED), *quiet.charged)
    quiet.bell = quiet.new_bell()
    (text,) = quiet.later(hours=9)
    assert "without your approval" in text


def test_old_charges_stay_no_news_when_the_log_is_too_long_to_read_back(quiet: Desk) -> None:
    for payment_id in ("pi_first", "pi_second"):
        quiet.charged = (charge(payment_id, STANDING), *quiet.charged)
        assert len(quiet.later(minutes=5)) == 1
    quiet.log.write_text(quiet.log.read_text().splitlines(keepends=True)[-1])  # only its end is read again
    quiet.bell = quiet.new_bell()
    assert quiet.later(days=90) == []


def test_a_signed_charge_on_a_card_that_was_replaced_later_stays_no_news(quiet: Desk) -> None:
    """The bill no longer matches the card on file then, so the list can't show who approved it."""
    signed = charge("pi_signed", SIGNED)
    quiet.charged = (signed, *quiet.charged)
    assert quiet.later(minutes=5) == []
    quiet.charged = (replace(signed, yes=NOBODY), *quiet.charged[1:])
    quiet.bell = quiet.new_bell()
    assert quiet.later(minutes=5) == []


def test_stripe_is_asked_every_five_minutes_and_not_every_round(quiet: Desk) -> None:
    assert quiet.asked_stripe == 1
    quiet.later(minutes=4)
    assert quiet.asked_stripe == 1
    quiet.later(minutes=1)
    assert quiet.asked_stripe == 2


def test_an_agent_that_uses_up_the_messages_of_a_day_can_not_silence_the_alarm(quiet: Desk) -> None:
    quiet.waiting = {HOME.name: tuple(Bill(f"c{n}", f"pi_bill{n}", "USD 385.00", 0) for n in range(MOST_A_DAY + 1))}
    assert len(quiet.later(minutes=1)) == MOST_A_DAY
    small = tuple(charge(f"pi_small{n}", STANDING, "USD 1.00") for n in range(MOST_A_DAY + 1))
    quiet.charged = (*small, charge("pi_by_hand", NOBODY), *quiet.charged)
    texts = quiet.later(minutes=5)
    assert "without your approval" in texts[0] and len(texts) == 1 + MOST_A_DAY


def test_a_list_that_can_not_be_read_does_not_hold_up_the_bills(quiet: Desk) -> None:
    def unreadable(_: Tenant) -> tuple[Line, ...]:
        raise HistoryError("the evidence log is damaged")

    quiet.bell.charges = unreadable
    assert quiet.later(minutes=5) == []
    assert quiet.said == ["owner's message: dock-street-14, charges: the evidence log is damaged"]
    quiet.waiting = {HOME.name: (BILL,)}
    assert len(quiet.later(seconds=5)) == 1


def test_the_bell_works_until_it_is_told_to_stop(tmp_path: Path) -> None:
    desk, stop = Desk(tmp_path), threading.Event()
    desk.bell.send = lambda *_: stop.set()
    desk.bell.run(stop, seconds=0.001)
    assert desk.looks == 1


class Program:
    """Stands in for ``openclaw``."""

    def __init__(self, code: int = 0, out: str = "{}", problem: Exception | None = None) -> None:
        self.code, self.out, self.problem = code, out, problem
        self.asked: list[list[str]] = []

    def __call__(self, command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.asked.append(command)
        if self.problem:
            raise self.problem
        return subprocess.CompletedProcess(command, self.code, self.out, "")


def test_openclaw_sends_it_from_a_profile_that_belongs_to_no_agent() -> None:
    program = Program()
    through_openclaw(Contact("telegram", "-1001234"), "Blue Heron Pools: hello", program)
    assert program.asked == [[
        "openclaw", "--profile", "owner-messages", "message", "send", "--channel=telegram",
        "--target=-1001234", "--message=Blue Heron Pools: hello", "--json",
    ]]  # fmt: skip


@pytest.mark.parametrize(
    ("program", "words"),
    [
        (Program(1, '{"ok": false, "error": {"message": "Gateway not reachable\\nStart it with"}}'), "Gateway not reachable"),
        (Program(1, "not json"), "openclaw did not send it"),
        (Program(problem=FileNotFoundError("openclaw")), "FileNotFoundError"),
        (Program(problem=subprocess.TimeoutExpired("openclaw", 120)), "TimeoutExpired"),
    ],
)
def test_openclaw_that_does_not_send_says_why(program: Program, words: str) -> None:
    with pytest.raises(BellError, match=words) as raised:
        through_openclaw(OWNER, "hello", program)
    assert "\n" not in str(raised.value) and "Start it" not in str(raised.value)
