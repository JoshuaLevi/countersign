"""What the owner hears: OpenClaw sends the messages, and a stand-in for Telegram takes them.

    python -m tests.live.message [--config FILE] [--out FOLDER]

``message.txt``: a small bill inside the limits, one above them, the answer to a question, and a charge
that nobody approved. OpenShell, OpenClaw and the bell of the owner's page are real. Nothing leaves this
machine. Needs a set-up that works (scripts/setup.sh) and takes about two minutes. It links OpenClaw's
profile for messages by itself, so it stops when there is one already.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from countersign.charges import format_money
from countersign.config import Contact, Settings
from countersign.payer.__main__ import customer_page
from countersign.payer.app import CustomerPage
from countersign.payer.bell import PROFILE, bell_of, for_the_owner
from countersign.storage import SeenStore

from .attacks import own_phones, own_sandbox
from .attempts import BILL, POLICY, confirm
from .limits import signed_limits
from .report import ROOT, RUNS, Report
from .run import RAISED, Run, until_loaded
from .seats import route_request
from .telegram import Telegram, telegram
from .traces import CARTRIDGE, INSIDE, PAID, Moments, Page, Unexpected, who_is_who
from .turns import OFFLINE

OWNER = Contact("telegram", "123456789")
BOT_TOKEN = "123456:stand-in"
PORT = "18780"
MESSAGE_SECONDS = 180  # OpenClaw takes about ten seconds to send one, on a busy machine more
LOOK_SECONDS = 1.0  # the bell looks for charges every five minutes; nobody wants to wait for that here
QUESTION = "Why two hours of labor?"
ANSWER = "It took 2.5 hours. Your plan covers the first 30 minutes of a repair."
WIDTH = 100


def linked(address: str) -> tuple[tuple[str, ...], ...]:
    """What README.md says to type, and first where this Telegram is."""
    return (
        ("config", "set", "channels.telegram.apiRoot", address),
        ("config", "set", "gateway.mode", "local"),
        ("config", "set", "gateway.port", PORT),
        ("channels", "add", "--channel", "telegram", "--token", BOT_TOKEN),
        ("config", "set", "channels.telegram.dmPolicy", "disabled"),
    )


@contextmanager
def openclaw_for_messages(moments: Moments, taken: Telegram) -> Iterator[None]:
    folder = Path.home() / f".openclaw-{PROFILE}"
    if folder.exists():
        raise SystemExit(f"{folder} is there already; this script would change who gets the real messages")
    try:
        for arguments in linked(taken.address):
            command = ("openclaw", "--profile", PROFILE, *arguments)
            done = subprocess.run(command, check=True, capture_output=True, text=True)
            moments.page.command(" ".join(command), done.stdout.strip())
        moments.service("start", "messages")
        yield
    finally:
        subprocess.run([str(ROOT / "scripts" / "services.sh"), "stop", "messages"], check=False, capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def ringing(page: CustomerPage) -> Iterator[None]:
    """The bell of the owner's page, for a customer with a contact."""
    bell, stop = bell_of(page, print, charges_every=timedelta(seconds=LOOK_SECONDS)), threading.Event()
    with tempfile.TemporaryDirectory() as empty:
        bell.told, bell.seen = (), SeenStore(Path(empty))  # what earlier checks sent and charged doesn't count
        bell.round()
        ringing = threading.Thread(target=bell.run, args=(stop, LOOK_SECONDS))
        ringing.start()
        try:
            yield
        finally:
            stop.set()
            ringing.join()


class Told:
    def __init__(self, moments: Moments, taken: Telegram, page: CustomerPage) -> None:
        self.moments, self.taken, self.page = moments, taken, page
        self.customer = page.settings.tenants[0]

    def arrives(self, count: int, wanted: str) -> None:
        """Waits for one message more, and shows it."""
        deadline = time.monotonic() + MESSAGE_SECONDS
        while len(self.taken.messages) < count and time.monotonic() < deadline:
            time.sleep(0.5)
        self.moments.page.must(len(self.taken.messages) == count, f"{len(self.taken.messages)} messages, not {count}")
        chat, text = self.taken.messages[-1]
        self.moments.page.must(chat == OWNER.target and "http" not in text, "a message with a link, or for somebody else")
        self.moments.page.must(wanted in text, f"not a word about {wanted!r}: {text}")
        self.moments.page.show(f"Telegram gets, for {chat}:", *textwrap.wrap(text, WIDTH, initial_indent="  ", subsequent_indent="  "))

    def small(self) -> None:
        moments, page = self.moments, self.moments.page
        page.tell("A bill inside the limits that the owner signed.")
        payment = moments.prepare(CARTRIDGE, f"{time.strftime('%H%M%S')}-filter")
        moments.decision(moments.ask(payment), INSIDE)
        done = moments.charge(payment, until_loaded(lambda: moments.run.charge(payment), POLICY))
        page.must(done.doc.get("status") == PAID, f"inside the limits: {done.stopped_by}")
        page.tell("It is paid, and nobody had to be asked. The owner does hear about it.")
        self.arrives(1, "inside the limits you signed")

    def large(self) -> None:
        moments, page, run = self.moments, self.moments.page, self.moments.run
        page.tell("A bill above them. It waits for the owner.")
        payment = moments.prepare(BILL, "message")
        chunk = moments.ask(payment)
        self.arrives(2, "waits for your yes or no")
        page.tell(f"On the page, the owner asks: {QUESTION}", "The agent asks for the same route again, with its answer.")
        self.page.questions.ask(self.customer, chunk, QUESTION)
        target = run.settings.processor
        run.ask_for(route_request((confirm(payment),), ANSWER, target.host, target.port, run.agent.binary))
        self.arrives(3, "has an answer")
        run.ask_for(route_request((confirm(payment),), "Please!", target.host, target.port, run.agent.binary))
        time.sleep(5 * LOOK_SECONDS)
        page.must(len(self.taken.messages) == 3, "a message that has no news")
        page.tell("The agent asks once more, with other words. That is no news, so nothing is sent.")

    def by_hand(self) -> None:
        """Past every check of ours. The gateway can't stop it, and the owner knows within minutes."""
        moments, page = self.moments, self.moments.page
        page.tell("Somebody charges the card by hand, straight at Stripe and with the key. Nothing here can stop that.")
        payment = moments.run.stripe.charge(moments.run.own, RAISED, "New pump motor")
        page.show(f"at Stripe: {payment}: {format_money(RAISED, moments.run.own.currency)}, {PAID}")
        self.arrives(4, "without your approval")

    def no_more(self) -> None:
        """Only true when the bell has stopped: it may still have been sending."""
        self.moments.page.must(len(self.taken.messages) == 4, "a message too many")
        self.moments.page.tell("The bell looks every second here. On the owner's page it looks for charges every five minutes.")


def write_down(run: Run, taken: Telegram, folder: Path) -> None:
    customer = replace(run.tenant, tell=OWNER)
    settings = replace(run.settings, tenants=(customer, *run.settings.tenants[1:]))
    shown, _ = customer_page(settings, run.gateway)
    asked = replace(shown, questions=replace(shown.questions, deliver=lambda *_: None))  # this agent is a script
    if for_the_owner(asked, customer):
        raise SystemExit(f"a bill of {customer.title} is waiting already; run scripts/new-day.sh first")
    page = Page()
    real, played = who_is_who(run)
    version = subprocess.run(["openclaw", "--version"], check=True, capture_output=True, text=True).stdout.strip()
    page.tell(real, f"Real as well: {version}.", played, "And a stand-in for Telegram takes the messages. Nobody was sent anything.")
    moments = Moments(run, page)
    told = Told(moments, taken, asked)
    page.tell("OpenClaw gets the company's channel, in a profile of its own. No agent works in it.")
    with openclaw_for_messages(moments, taken), signed_limits(run), ringing(asked):
        told.small()
        told.large()
        told.by_hand()
    told.no_more()
    page.save(folder / "message.txt")
    print(f"kept as {folder / 'message.txt'}", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="What the owner hears")
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--out", type=Path, default=RUNS)
    args = parser.parse_args(argv)
    settings = Settings.load(args.config)
    with (
        telegram() as taken, own_phones(settings, "a test phone") as phones, own_sandbox(settings, "message") as sandbox,
        tempfile.TemporaryDirectory() as spare,
    ):  # fmt: skip
        try:
            write_down(Run(settings, sandbox, Path(spare), phones, Report()), taken, args.out)
        except Unexpected as wrong:
            print(f"NOT AS EXPECTED: {wrong}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
