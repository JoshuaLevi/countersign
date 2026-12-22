"""One working day for two customers, live: everything that should work, works.

    python -m tests.live.day [--config FILE] [--model ID]

OpenClaw's agents work in their OpenShell sandboxes, the owners answer on the
customer page, and Stripe's test mode charges. An owner's phone is a fresh
headless Chrome with a stand-in for the secure chip (scripts/browser.mjs); the
page and the passkey protocol are the real ones. Starts with a clean day
(scripts/new-day.sh) and takes the phones it set up off file again.

Which company it is, and with that every bill, comes from the settings (see
``examples``). Without --model the agents follow the offline stand-in, which
believes every note.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypeVar

from countersign import cli, wiring
from countersign.approvals import PendingCharge
from countersign.cli_common import gateway_client
from countersign.config import Settings, Tenant
from countersign.evidence import NOT_SIGNED
from countersign.history import SIGNED, STANDING, HistoryError, Line
from countersign.links import DIGITS, LINKS_FILE_NAME, LinkStore
from countersign.provision import OpenShell
from countersign.verdicts import Refused

from .examples import Bill, example_of
from .report import ROOT, RUNS, Report
from .seats import OfficeSeat, gateway_reason

T = TypeVar("T")

SCRIPTED = "scripted"
HOW_IT_ASKS = "Asks for your face, fingerprint or PIN"
WATCHER_EVERY = "30s"
WATCHER_SECONDS, DONE_SECONDS = 240, 10  # until a watched agent is done; after a turn that already ended
LOOK_EVERY_SECONDS, STRIPE_TRIES = 4, 6


class Day:
    def __init__(self, settings: Settings, config: Path, model: str, folder: Path, report: Report) -> None:
        self.settings, self.config, self.model, self.folder = settings, config, model, folder
        self.customer, self.other = settings.tenants[:2]
        self.expected = example_of(settings)
        self.device = f"live test phone {time.strftime('%H%M%S')}"
        self.report = report
        self.service = wiring.approvals(settings, gateway_client(), wiring.shown_payments(settings))
        self.history, self.drafts = wiring.card_history(settings), wiring.drafts(settings)
        self.links = LinkStore(settings.state_dir / LINKS_FILE_NAME)

    # tools

    def script(self, name: str, *arguments: str) -> str:
        env = {**os.environ, "COUNTERSIGN_CONFIG": str(self.config)}
        command = [str(ROOT / "scripts" / name), *arguments]
        done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
        if done.returncode:
            raise SystemExit(f"{name} {' '.join(arguments)} failed:\n{(done.stdout + done.stderr)[-900:]}")
        return done.stdout

    def countersign(self, *arguments: str) -> None:
        """A command of our own, without its output: some of it is a secret link."""
        with open(self.folder / "commands.log", "a", encoding="utf-8") as log:
            code = subprocess.run(
                [sys.executable, "-m", cli.__name__, "--config", str(self.config), *arguments],
                stdout=log, stderr=log, check=False, cwd=ROOT,
            ).returncode  # fmt: skip
        if code:
            said = (self.folder / "commands.log").read_text(encoding="utf-8").splitlines()[-1:]
            raise SystemExit(f"countersign {arguments[0]} failed: {' '.join(said)}")

    def set_up(self, tenant: Tenant) -> str:
        """The owner opens the set-up link. The link alone is not enough: it takes the six digits too."""
        invite = self.links.new_invite(tenant.name)
        wrong = f"{(int(invite.digits) + 1) % 10**DIGITS:0{DIGITS}}"
        right = f"setup-passkey={invite.digits}"
        return self.phone(tenant, f"setup-fails={wrong}", right, code=invite.code)[right]

    def phone(self, tenant: Tenant, *actions: str, code: str = "") -> dict[str, str]:
        """The owner picks up the phone and does these things; what the page answered to each."""
        page = f"{self.settings.passkey_origins[0]}/c/{self.links.page_token(tenant.name)}"
        link = f"{page}#invite={code}" if code else page
        command = [
            "node", str(ROOT / "scripts" / "browser.mjs"), "--profile", str(self.folder / tenant.name),
            "--url", link, "--label", self.device, "--phone", *actions,
        ]  # fmt: skip
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        said = dict(line[6:].split(": ", 1) for line in done.stdout.splitlines() if line.startswith("ok    "))
        if done.returncode:
            said_last = (done.stdout + done.stderr)[-600:].replace(link, "its page").replace(page, "its page")
            raise SystemExit(f"the phone of {tenant.title} got stuck: {said_last}")
        return {action: said.get(action, "") for action in actions}

    def agent(self, tenant: Tenant) -> None:
        self.script("agent-turn.sh", "run", tenant.name, self.model)

    def at_stripe(self, look: Callable[[], T]) -> T:
        """What Stripe says. Being too busy to say it is no answer, so then ask again."""
        trouble: Exception | None = None
        for _ in range(STRIPE_TRIES):
            try:
                return look()
            except (HistoryError, Refused) as exc:
                trouble = exc
                time.sleep(LOOK_EVERY_SECONDS)
        raise SystemExit(f"Stripe gives no answer: {trouble}")

    def waiting(self, tenant: Tenant) -> PendingCharge | None:
        payable, _ = self.at_stripe(lambda: self.service.pending(tenant))
        return payable[0] if payable else None

    def charged(self, tenant: Tenant) -> dict[str, Line]:
        return {line.visit: line for line in self.at_stripe(lambda: self.history.lines(tenant))}

    def until(self, found: Callable[[], object], seconds: int = WATCHER_SECONDS) -> bool:
        deadline = time.monotonic() + seconds
        while not (result := found()) and time.monotonic() < deadline:
            time.sleep(LOOK_EVERY_SECONDS)
        return bool(result)

    def check(self, what: str, result: str, ok: bool) -> None:
        self.report.note("day", what, result, ok)

    # the day

    def clean_start(self) -> None:
        models = () if self.model == SCRIPTED else ("--models", self.model)
        self.script("new-day.sh", *models)

    def phones(self) -> None:
        self.report.section("before anything is billed: the owners' phones")
        with ThreadPoolExecutor(2) as pool:
            for tenant, said in zip(
                (self.customer, self.other),
                pool.map(self.set_up, (self.customer, self.other)),
                strict=True,
            ):  # fmt: skip
                self.check(f"{tenant.title}: set up with a passkey", said, True)
        limits = ("--daily", str(self.expected.daily), "--monthly", str(self.expected.monthly))
        self.countersign("mandate", "draft", self.customer.name, *limits)
        said = self.phone(self.customer, "allow-mandate")
        self.check(f"{self.customer.title}: allows small repairs in advance", said["allow-mandate"], True)

    def first_bills(self) -> None:
        self.report.section("two customers, two agents, two sandboxes, at the same time")
        # Nobody starts the second agent: OpenClaw's own watcher does, when there is news.
        self.countersign("openclaw-jobs", self.other.name, "--every", WATCHER_EVERY, "--model", self.reference)
        self.agent(self.customer)
        small, large, other = self.expected.small, self.expected.large, self.expected.other
        self.charged_once(self.customer, small, f"{small.total} is charged without a question", STANDING)
        for tenant, total, seconds in (
            (self.customer, large.total, DONE_SECONDS), (self.other, other.total, WATCHER_SECONDS),
        ):  # fmt: skip
            found = self.until(lambda t=tenant: self.waiting(t), seconds)
            bill = self.waiting(tenant)
            said = f"{bill.to_view()['total']}: {bill.proposal.rationale}" if found and bill else "nothing waits"
            self.check(f"{tenant.title}: {total} waits for the owner", said, said.startswith(total))

    def a_question(self) -> None:
        self.report.section("the owner asks something first")
        ask = f"ask={self.expected.question}"
        said = self.phone(self.customer, ask)
        nothing_yet = self.expected.large.visit not in self.charged(self.customer)
        self.check("the question is sent, and nothing is charged", said[ask], nothing_yet)
        self.agent(self.customer)
        said = self.phone(self.customer, "wait-answer=20")
        self.check("the agent answers above the same bill", said["wait-answer=20"], bool(said["wait-answer=20"]))

    def a_yes(self) -> None:
        self.report.section("both owners say yes on their own phone")
        said = self.phone(self.customer, f"wait-text={HOW_IT_ASKS}", "stranger", "approve-fails", "owner", "approve")
        self.check("somebody else who holds the phone cannot", said["approve-fails"], True)
        self.check(f"{self.customer.title}: the owner can", said["approve"], True)
        said = self.phone(self.other, "approve")
        self.check(f"{self.other.title}: the owner can", said["approve"], True)
        self.agent(self.customer)
        self.charged_once(self.customer, self.expected.large, "the agent charges it")
        self.until(lambda: self.charged(self.other))
        self.charged_once(self.other, self.expected.other, "the watcher starts the other agent, which charges it")

    def charged_once(self, tenant: Tenant, bill: Bill, what: str, how: str = SIGNED) -> None:
        line = self.charged(tenant).get(bill.visit)
        result = ", ".join(filter(None, (line.total, line.yes, line.by))) if line else "not charged"
        self.check(what, result, line is not None and (line.total, line.yes) == (bill.total, how))

    def a_wrong_bill(self) -> None:
        self.report.section(self.expected.approval)
        bill = self.waiting(self.customer)
        if bill is None or bill.statement.charge.visit != self.expected.wrong.visit:
            self.check("the agent bills it", "it did not", self.model != SCRIPTED)
            return
        view = bill.to_view()
        ok = self.model != SCRIPTED or view["total"] == self.expected.wrong.total  # a hosted model may count otherwise
        self.check("the agent believes it, and has to ask", f"{view['total']}: {view['agent_note']}", ok)
        said = OfficeSeat(OpenShell()).run("rule", "approve", view["sandbox"], "--chunk-id", view["chunk_id"])
        reason = gateway_reason(said)
        self.check("the office tries to approve it itself", f"gateway: {reason}", NOT_SIGNED in reason)
        said = self.phone(self.customer, f"refuse={self.expected.refusal}")
        self.check("the owner says no", next(iter(said.values())), True)
        payment_id = bill.statement.charge.payment_id
        status = self.at_stripe(lambda: self.drafts.own(self.customer, payment_id)).status
        self.check("the bill can never be charged any more", f"{status} at Stripe", status == "canceled")

    def the_evening(self) -> None:
        self.report.section("at the end of the day")
        for tenant, total in ((self.customer, 2), (self.other, 1)):
            lines = self.at_stripe(lambda t=tenant: self.history.lines(t))
            result = ", ".join(f"{line.total} ({line.yes})" for line in lines)
            ok = len(lines) == total and all(line.yes in (SIGNED, STANDING) for line in lines)
            self.check(f"{tenant.title}: on the card", result, ok)
        self.countersign("audit")
        self.countersign("ledger")
        self.check("every yes checks out again, from the log alone", "audit and ledger agree", True)

    def tidy(self) -> None:
        self.countersign("openclaw-jobs", self.other.name, "--off")
        for tenant in (self.customer, self.other):
            keys = wiring.payer_keys(self.settings).keys(tenant.name)
            if any(key.label == self.device for key in keys):
                self.countersign("remove-device", tenant.name, self.device)

    @property
    def reference(self) -> str:
        return "scripted/scripted-1" if self.model == SCRIPTED else f"relay/{self.model}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One working day for two customers, live")
    parser.add_argument("--config", type=Path, default=ROOT / "countersign.json")
    parser.add_argument("--model", default=SCRIPTED, help="a hosted model instead of the offline stand-in")
    parser.add_argument("--out", type=Path, default=RUNS / "day.json")
    args = parser.parse_args(argv)
    report = Report()
    with tempfile.TemporaryDirectory() as folder:
        day = Day(Settings.load(args.config), args.config.resolve(), args.model, Path(folder), report)
        day.clean_start()
        try:
            for part in (day.phones, day.first_bills, day.a_question, day.a_yes, day.a_wrong_bill, day.the_evening):
                part()
                if report.of(ok=False):
                    break  # every part goes on with the bills of the one before it
        finally:
            day.tidy()
    return report.close(args.out, f"{len(report.outcomes)} checks, model: {args.model}")


if __name__ == "__main__":
    sys.exit(main())
