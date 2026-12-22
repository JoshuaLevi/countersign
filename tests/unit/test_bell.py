"""The message that tells the owner a bill waits for them."""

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
from countersign.ledger import Ledger, recent_entries
from countersign.payer.bell import MOST_A_DAY, Bell, BellError, Bill, already_told, through_openclaw

from .factories import OTHER_PAYMENT_ID, PAYMENT_ID, TENANT_A, TENANT_B

pytestmark = pytest.mark.unit

OWNER = Contact("telegram", "123456789")
HOME = replace(TENANT_A, tell=OWNER)
BILL = Bill("chunk-1", PAYMENT_ID, "USD 385.00", answers=0)


class Desk:
    """The bills that wait at each home, the messages that went out, and a clock to move."""

    def __init__(self, folder: Path, *tenants: Tenant) -> None:
        self.folder, self.tenants = folder, tenants or (HOME,)
        self.waiting: dict[str, tuple[Bill, ...]] = {HOME.name: (BILL,)}
        self.sent: list[tuple[Contact, str]] = []
        self.said: list[str] = []
        self.looks = 0
        self.trouble: Exception | None = None
        self.now = datetime(2026, 12, 21, 10, 5, tzinfo=UTC)
        self.bell = self.new_bell()

    def new_bell(self) -> Bell:
        path = self.folder / "payer.jsonl"
        return Bell(
            self.bills, "Blue Heron Pools", self.tenants, Ledger(path, lambda: self.now), self.send,
            self.said.append, lambda: self.now, already_told(path),
        )  # fmt: skip

    def bills(self, tenant: Tenant, skip: Collection[str]) -> tuple[Bill, ...]:
        self.looks += 1
        return tuple(bill for bill in self.waiting.get(tenant.name, ()) if bill.chunk_id not in skip)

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
    (entry,) = recent_entries(tmp_path / "payer.jsonl")
    assert entry["kind"] == "owner_told" and entry["record"]["payment_id"] == PAYMENT_ID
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
