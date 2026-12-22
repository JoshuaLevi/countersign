"""All customers on one watcher, live: OpenClaw only runs while one has work.

    python -m tests.live.rounds [--customers N] [--config FILE] [--out FILE]

With --customers it first sets up a street of that many. Otherwise it takes the customers that are
set up now, on a clean day. The scripted model plays the agents, so it costs nothing.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from countersign import cli, wiring
from countersign.approvals import PendingCharge
from countersign.cli_common import device_path, gateway_client
from countersign.config import Settings, Tenant
from countersign.history import SIGNED

from . import footprint
from .report import ROOT, RUNS, Report
from .street import lay_out
from .turns import OFFLINE, CommandFailed, run

WORKED = ", the agent worked"


class Street:
    def __init__(self, config: Path, report: Report) -> None:
        self.config, self.settings, self.report = config, Settings.load(config), report
        self.customers = self.settings.tenants
        self.service = wiring.approvals(self.settings, gateway_client(), wiring.shown_payments(self.settings))
        self.history = wiring.card_history(self.settings)

    def script(self, name: str, *arguments: str) -> str:
        return run([str(ROOT / "scripts" / name), *arguments], {"COUNTERSIGN_CONFIG": str(self.config)})

    def countersign(self, *arguments: str) -> str:
        return run([sys.executable, "-m", cli.__name__, "--config", str(self.config), *arguments])

    def round(self) -> tuple[list[str], float]:
        """One round past every customer: whose agent worked, and how long it took."""
        began = time.monotonic()
        said = self.countersign("openclaw-rounds")
        woken = [line.split("Z  ", 1)[1].split(":", 1)[0] for line in said.splitlines() if line.endswith(WORKED)]
        return woken, time.monotonic() - began

    def running(self) -> list[str]:
        """Customers that hold an OpenClaw in memory at this moment."""
        commands = run(["ps", "-axo", "command="]).splitlines()
        return [one.title for one in self.customers if any(f"--profile {one.name} " in line for line in commands)]

    def waiting(self, tenant: Tenant) -> PendingCharge | None:
        payable, _ = self.service.pending(tenant)
        return payable[0] if len(payable) == 1 else None

    def check(self, what: str, result: str, ok: bool) -> None:
        self.report.note("rounds", what, result, ok)

    # what has to happen

    def a_morning(self) -> None:
        self.report.section(f"{len(self.customers)} customers, one watcher, and no OpenClaw that stays on")
        woken, seconds = self.round()
        everybody = [one.title for one in self.customers]
        self.check("the first round finds work at every customer", f"{len(woken)} agents worked, {seconds:.0f} s", woken == everybody)
        bills = [bill for one in self.customers if (bill := self.waiting(one))]
        totals = ", ".join(sorted({bill.to_view()["total"] for bill in bills}))
        self.check("each has one bill waiting for its own owner", f"{len(bills)} bills of {totals}", len(bills) == len(self.customers))
        self.check("nobody's OpenClaw stays in memory", f"{len(self.running())} running", not self.running())

    def a_quiet_round(self) -> None:
        woken, seconds = self.round()
        each = seconds / len(self.customers)
        self.check("the next round wakes nobody", f"{seconds:.0f} s, {each:.1f} s for every customer", not woken)

    def one_yes(self) -> None:
        last = self.customers[-1]
        if not device_path(self.settings, last).exists():
            self.countersign("enroll-test-device", last.name)
        self.countersign("sign", last.name)
        woken, _ = self.round()
        self.check("one owner says yes: only that agent wakes", ", ".join(woken), woken == [last.title])
        charged = [line for tenant in self.customers for line in self.history.lines(tenant)]
        said = ", ".join(f"{line.total} ({line.yes})" for line in charged) or "nothing charged"
        self.check("and charges that one bill", said, [line.yes for line in charged] == [SIGNED])

    def what_it_holds(self) -> None:
        self.script("services.sh", "start", "rounds")
        try:
            parts = footprint.look(self.settings)
        finally:
            self.script("services.sh", "stop", "rounds")
        shared, each = footprint.shared(parts), footprint.per_customer(parts)
        total = f"{shared + each * len(self.customers):.0f} MB"
        self.check("what it all holds while nothing happens", f"{total}: {shared:.0f} MB, and {each:.0f} MB a customer", True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="All customers on one watcher, live")
    parser.add_argument("--customers", type=int, default=0, help="set up a street with this many customers first")
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--out", type=Path, default=RUNS / "rounds.json")
    args = parser.parse_args(argv)
    report = Report()
    config = lay_out(ROOT / "run" / "street", args.customers) if args.customers else args.config.resolve()
    if args.customers:
        run([str(ROOT / "scripts" / "setup.sh"), "--offline", "--rounds", "--fresh", "--settings", str(config)])
    street = Street(config, report)
    before = "" if args.customers else street.script("services.sh", "status", "openclaw")
    street.script("services.sh", "stop", "openclaw", "rounds")
    if not args.customers:
        street.script("new-day.sh")
    for part in (street.a_morning, street.a_quiet_round, street.one_yes, street.what_it_holds):
        part()
        if report.of(ok=False):
            break
    if " running" in before:
        street.script("services.sh", "start", "openclaw")
    return report.close(args.out, f"{len(report.outcomes)} checks at {len(street.customers)} customers")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CommandFailed as failure:
        sys.exit(str(failure))
