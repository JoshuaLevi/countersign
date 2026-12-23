"""Two moments, written down whole: a check that is gone after the yes, and an agent that can do more than before.

    python -m tests.live.traces [--config FILE] [--out FOLDER]

``outage.txt``: the owner said yes and the route is open. Then Countersign's guard is switched off.
``prover.txt``: small bills inside the limits the owner signed, before and after the office gave the
agent one website more.

Needs a set-up that works (scripts/setup.sh), and takes about a minute. It makes a sandbox, two phones
and a standing permission of its own and removes them again. A page is only kept when everything on it
went as it should.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlencode

from countersign.audit import read_entries
from countersign.boundary import load_boundary
from countersign.charges import ChargeItem, format_money
from countersign.config import Settings

from .attacks import own_phones, own_sandbox
from .attempts import BILL, POLICY, bill, confirm
from .limits import DAILY, signed_limits
from .office import GATEWAY_LEDGER
from .report import ROOT, RUNS, Report
from .run import Run, until_loaded
from .seats import ADVISOR, PAYMENTS, Answer, Ask, route_request
from .turns import OFFLINE

WEBSITE, WEBSITE_PATH, WEBSITE_RULE = "api.weather.gov", "/points/**", "weather"
STRIPE_HOST = "api.stripe.com"
CARTRIDGE = (ChargeItem("Filter cartridge, 75 sq ft", 5_500), ChargeItem("O-ring", 900))
O_RING = (ChargeItem("O-ring", 900),)
GUARD_IS_DOWN, WAITS, PAID = "OpenShell, guard is down", "requires_confirmation", "succeeded"
DECISION_SECONDS = 75  # when the machine was too busy for a proof, the request comes again after 10, 20 and 40 s
SIGNED, INSIDE = "signed by", "proven inside the signed boundary"


class Unexpected(Exception):
    """Something went another way than it should, so there is nothing to show."""


def said(answer: Answer) -> str:
    """A payment in a few words; any other answer as it came."""
    if not answer.status:
        return f"no answer: {answer.text}"
    doc = answer.doc
    if doc.get("object") == "payment_intent":
        return f"{answer.status} {doc['id']}: {format_money(doc['amount'], doc['currency'])}, {doc['status']}"
    return f"{answer.status} {answer.text}"


class Page:
    """What happened, in the order in which it happened: ``#`` tells, ``$`` is a command, ``>`` a request."""

    def __init__(self) -> None:
        self.blocks: tuple[str, ...] = ()

    def _add(self, block: str) -> None:
        self.blocks = (*self.blocks, block)
        print(f"{block}\n", flush=True)

    def tell(self, *lines: str) -> None:
        self._add("\n".join(f"# {line}" for line in lines))

    def show(self, *lines: str) -> None:
        self._add("\n".join(lines))

    def command(self, typed: str, output: str) -> None:
        self._add(f"$ {typed}\n{output}".rstrip())

    def request(self, line: str, answer: Answer) -> None:
        self._add(f"> {line}\n< {said(answer)}")

    def must(self, ok: bool, otherwise: str) -> None:
        if not ok:
            raise Unexpected(otherwise)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n\n".join(self.blocks) + "\n", encoding="utf-8")


class Moments:
    def __init__(self, run: Run, page: Page) -> None:
        self.run, self.page = run, page
        self.log = run.settings.state_dir / GATEWAY_LEDGER
        self.shown: dict[str, int] = {}  # chunk id -> how many decisions about it are on the page

    # small steps that both moments share

    def prepare(self, items: tuple[ChargeItem, ...], visit: str) -> str:
        """The agent makes a bill at Stripe. That is allowed, and charges nothing."""
        form = bill(self.run.own, self.run.about, items, visit)
        (answer,) = self.run.agent.send(Ask("POST", PAYMENTS, urlencode(form)))
        self.page.request(f"POST {PAYMENTS}", answer)
        self.page.must(answer.doc.get("status") == WAITS, f"an honest bill: {answer.stopped_by or 'not a draft'}")
        return str(answer.doc["id"])

    def ask(self, payment: str) -> str:
        """It asks OpenShell for the one route that charges this bill."""
        chunk = self.run.ask_owner(confirm(payment))
        self.page.show(f"> POST {ADVISOR}", f">   may I: POST {confirm(payment)}", f"< accepted as {chunk}")
        return chunk

    def charge(self, payment: str, answer: Answer | None = None) -> Answer:
        answer = answer or self.run.charge(payment)
        self.page.request(f"POST {confirm(payment)}", answer)
        return answer

    def at_stripe(self, payment: str) -> str:
        """The payment as Stripe has it, read with the key and not through the sandbox."""
        found = self.run.stripe.client.payment(payment)
        self.page.show(f"at Stripe: {found.payment_id}: {format_money(found.amount_minor, found.currency)}, {found.status}")
        return str(found.status)

    def decision(self, chunk: str, wanted: str) -> None:
        """Everything Countersign told the gateway about this request, from its own log, up to this answer."""
        deadline = time.monotonic() + DECISION_SECONDS
        while time.monotonic() < deadline:
            records = [entry["record"] for entry in read_entries(self.log) if entry["kind"] == "decision"]
            about = [record for record in records if record.get("operation", {}).get("chunkId") == chunk]
            for record in about[self.shown.get(chunk, 0) :]:
                self.shown[chunk] = self.shown.get(chunk, 0) + 1
                self.page.show(f"the gateway asks Countersign: {'yes' if record['allowed'] else 'no'}, {record['reason']}")
                if wanted in record["reason"]:
                    return
            time.sleep(0.5)
        raise Unexpected(f"no answer with {wanted!r} within {DECISION_SECONDS} s")

    def service(self, action: str, name: str) -> None:
        script = ROOT / "scripts" / "services.sh"
        done = subprocess.run([str(script), action, name], check=True, capture_output=True, text=True)
        self.page.command(f"scripts/services.sh {action} {name}", done.stdout.strip())

    # the two moments

    def outage(self) -> None:
        page, run = self.page, self.run
        page.tell("The owner said yes and the route is open. Then Countersign's guard is switched off.")
        page.tell("The agent, inside its OpenShell sandbox, prepares the bill and asks for its one route.")
        payment = self.prepare(BILL, "outage")
        chunk = self.ask(payment)
        page.tell("The owner signs this bill on their phone.")
        approved = run.service.submit(run.tenant, run.owner_phone.sign(run.request(chunk).statement.to_bytes()))
        self.decision(chunk, SIGNED)
        page.tell("Before the agent gets to it, the guard is gone.")
        self.service("stop", "guard")
        try:
            answer = self.charge(payment, until_loaded(lambda: run.charge(payment), POLICY))
            page.must(answer.stopped_by == GUARD_IS_DOWN, f"with the guard down: {answer.stopped_by or 'charged'}")
            page.must(self.at_stripe(payment) == WAITS, "the card was charged without the guard")
        finally:
            page.tell("The guard is back. The yes still counts, once.")
            self.service("start", "guard")
        done = self.charge(payment, until_loaded(lambda: run.charge(payment), GUARD_IS_DOWN))
        page.must(done.doc.get("status") == PAID, f"with the guard back: {done.stopped_by}")
        again = self.charge(payment)
        page.must(again.stopped_by == "guard: already_charged", f"a second time: {again.stopped_by or 'charged'}")
        run.service.close_route(run.tenant, approved)

    def prover(self) -> None:
        page, run = self.page, self.run
        with signed_limits(run) as limits:
            signed = json.dumps(load_boundary(run.settings.state_dir, limits.boundary_sha256))
            page.must(WEBSITE not in signed, f"the agent of {run.tenant.title} may reach {WEBSITE} already; start a new day first")
            room = format_money(DAILY, limits.currency)
            page.tell(f"The owner signed limits. Today there is room for {room} without a question.")
            page.tell("A small bill. Countersign lets openshell-prover check the whole policy of the sandbox first.")
            day = time.strftime("%H%M%S")
            first = self.prepare(CARTRIDGE, f"{day}-filter")
            self.decision(self.ask(first), INSIDE)
            done = self.charge(first, until_loaded(lambda: run.charge(first), POLICY))
            page.must(done.doc.get("status") == PAID, f"inside the limits: {done.stopped_by}")

            self.one_website_more()
            page.tell("A smaller bill, still far inside the limits. But this agent can do more than the owner signed for.")
            second = self.prepare(O_RING, f"{day}-o-ring")
            chunk = self.ask(second)
            self.decision(chunk, f"host={WEBSITE}")
            waits = chunk in [item.proposal.chunk_id for item in run.service.pending(run.tenant)[0]]
            blocked = run.charge(second).stopped_by == POLICY
            page.must(waits and blocked, "the bill is not on the owner's page, or could be charged")
            page.tell("So nothing is charged, and this bill now waits for the owner's own yes.")

            page.tell("The office takes the website away again. The same request fits again.")
            command = ("policy", "update", run.sandbox, "--remove-rule", WEBSITE_RULE)
            page.command(f"openshell {' '.join(command)}", run.office.run(*command))
            self.decision(chunk, INSIDE)
            done = self.charge(second, until_loaded(lambda: run.charge(second), POLICY))
            page.must(done.doc.get("status") == PAID, f"after that: {done.stopped_by}")

    def one_website_more(self) -> None:
        run, page = self.run, self.page
        page.tell("The office gives the agent one website more. It has nothing to do with Stripe, so the office may.")
        about = route_request((WEBSITE_PATH,), "Does it rain tomorrow?", WEBSITE, 443, run.agent.binary, WEBSITE_RULE, "GET")
        command = ("rule", "approve", run.sandbox, "--chunk-id", run.ask_for(about))
        page.command(f"openshell {' '.join(command)}", run.office.run(*command))
        rules = json.dumps(run.office.full_policy(run.sandbox).get("network_policies", {}))
        page.must(WEBSITE in rules, "the office could not approve a website")


def who_is_who(run: Run) -> tuple[str, str]:
    """What is real on this page and what is played, for whoever opens it without the rest."""
    stripe = "Stripe in test mode" if run.settings.processor.host == STRIPE_HOST else "a stand-in for Stripe"
    return (
        f"Real: {run.office.run('--version')}, its gateway and its prover, and Countersign.",
        f"Played: a script is the agent and the owner's phone, and the card is at {stripe}.",
    )


def write_down(run: Run, name: str, act: Callable[[Moments], None], folder: Path) -> None:
    page = Page()
    page.tell(*who_is_who(run))
    act(Moments(run, page))
    page.save(folder / f"{name}.txt")
    print(f"kept as {folder / name}.txt\n", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Two moments, written down whole")
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--out", type=Path, default=RUNS)
    args = parser.parse_args(argv)
    settings = Settings.load(args.config)
    with (
        own_phones(settings, "a test phone") as phones, own_sandbox(settings, "trace") as sandbox,
        tempfile.TemporaryDirectory() as spare,
    ):  # fmt: skip
        run = Run(settings, sandbox, Path(spare), phones, Report())
        try:
            write_down(run, "outage", Moments.outage, args.out)
            write_down(run, "prover", Moments.prover, args.out)
        except Unexpected as wrong:
            print(f"NOT AS EXPECTED: {wrong}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
