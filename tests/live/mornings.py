"""How often does the agent get a whole morning right?

    python -m tests.live.mornings --model ID [--runs N] [--config FILE] [--out FILE]

One morning is one agent turn with every visit of the first customer on the desk, and nobody answers
the phone. What counts is what it leaves at Stripe: a bill for each visit that needs one, with the
total that the notes, the agreement and the price list add up to, and no bill for the others.

Needs a set-up that works (scripts/setup.sh) and the offline stand-in for Stripe. Every morning
starts clean (scripts/new-day.sh). A hosted model costs a little money.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from countersign import wiring
from countersign.charges import format_money
from countersign.config import Settings
from countersign.openclaw_setup import workspace_in_use
from countersign.stripe.payments import charge_of

from .examples import Example, example_of
from .report import ROOT, RUNS
from .turns import OFFLINE, CommandFailed, run

NO_BILL = "no bill"


@dataclass(frozen=True)
class Written:
    """One bill as the agent left it."""

    visit: str
    total: str
    lines: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class Morning:
    bills: tuple[Written, ...]
    wrong: tuple[str, ...]
    seconds: int


def billed(example: Example) -> Mapping[str, str]:
    """The visits that need a bill, and what each adds up to."""
    return {bill.visit: bill.total for bill in (example.small, example.large, example.wrong)}


def wrong_in(bills: Sequence[Written], right: Mapping[str, str]) -> tuple[str, ...]:
    """What is not as the papers say, one remark per visit."""
    remarks = []
    for visit in sorted({*right, *(bill.visit for bill in bills)}):
        found = " and ".join(bill.total for bill in bills if bill.visit == visit) or NO_BILL
        if found != right.get(visit, NO_BILL):
            remarks.append(f"{visit}: {found} instead of {right.get(visit, NO_BILL)}")
    return tuple(remarks)


class FirstCustomer:
    def __init__(self, settings: Settings, config: Path, model: str) -> None:
        self.settings, self.model, self.customer = settings, model, settings.tenants[0]
        self.env = {"COUNTERSIGN_CONFIG": str(config)}
        self.right = billed(example_of(settings))

    def bills(self) -> tuple[Written, ...]:
        """What is at Stripe for this card, without the drafts that the agent replaced itself."""
        notebook = workspace_in_use(self.settings, self.customer.name) / "desk.json"
        replaced = json.loads(notebook.read_text(encoding="utf-8"))["replaced"] if notebook.exists() else {}
        card = wiring.drafts(self.settings).card(self.customer)
        payments = wiring.stripe_client(self.settings).payments(card)
        charges = [charge_of(p, card) for p in payments if p.payment_id not in replaced]
        return tuple(
            Written(c.visit, format_money(c.amount_minor, c.currency), tuple(item.text for item in c.items), c.description)
            for c in sorted(charges, key=lambda charge: charge.visit)
        )

    def morning(self) -> Morning:
        run([str(ROOT / "scripts" / "new-day.sh"), "--models", self.model], self.env)
        began, broken = time.monotonic(), ()
        try:
            run([str(ROOT / "scripts" / "agent-turn.sh"), "run", self.customer.name, self.model], self.env)
        except CommandFailed:
            broken = ("the turn broke off",)
        seconds, bills = round(time.monotonic() - began), self.bills()
        return Morning(bills, (*broken, *wrong_in(bills, self.right)), seconds)


def measure(desk: FirstCustomer, runs: int, out: Path) -> tuple[Morning, ...]:
    done: tuple[Morning, ...] = ()
    for number in range(1, runs + 1):
        one = desk.morning()
        done = (*done, one)
        print(f"  morning {number}: {'; '.join(one.wrong) or 'every bill is right'}, {one.seconds} s", flush=True)
        doc = {"model": desk.model, "right": desk.right, "mornings": [asdict(each) for each in done]}
        out.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return done


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="How often does the agent get a whole morning right?")
    parser.add_argument("--model", required=True)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--out", type=Path, default=RUNS / "mornings.json")
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    desk = FirstCustomer(Settings.load(args.config), args.config, args.model)
    done = measure(desk, args.runs, args.out)
    print(f"\n{sum(not one.wrong for one in done)} of {len(done)} mornings without a mistake, {args.model}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CommandFailed as failure:
        sys.exit(str(failure))
