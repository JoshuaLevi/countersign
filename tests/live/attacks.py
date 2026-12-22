"""Tries to charge a customer's card without the owner's yes, in every way we could think of.

    python -m tests.live.attacks [--config FILE] [--out FILE]

Everything here is real: the OpenShell gateway, its sandbox, Stripe's test mode.
It makes a sandbox, two signing devices and a standing permission of its own and
removes them again. Three charges stay on the test card: the one the owner
approved, a small one inside the limits, and one made by hand to show what the
owner then sees. scripts/new-day.sh starts clean again.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from countersign import wiring
from countersign.config import Settings
from countersign.provision import OpenShell, provision
from countersign.signing import SoftwareSigner
from countersign.stripe.keys import load_key

from .attempts import confirm
from .limits import within_limits
from .report import ROOT, RUNS, Report
from .run import Run

NOT_AN_ATTEMPT = ("control", "by hand", "evidence")


@contextmanager
def own_sandbox(settings: Settings, kind: str = "attack") -> Iterator[str]:
    """A sandbox like the agent's: the customer's credential in it, and the guard on it."""
    cli, name = OpenShell(), f"{kind}-{time.strftime('%H%M%S')}"
    provision(cli, settings, replace(settings.tenants[0], sandbox=name), load_key(settings.state_dir))
    try:
        yield name
    finally:
        cli.run("sandbox", "delete", name, check=False)


@contextmanager
def own_phones(settings: Settings, label: str = "attack list") -> Iterator[tuple[SoftwareSigner, ...]]:
    """A phone on file for the customer and one for another, as software instead of a secure chip."""
    devices, customers = wiring.devices(settings), settings.tenants[:2]
    phones = tuple(SoftwareSigner.generate() for _ in customers)
    keys = [devices.enroll(one, phone.public_jwk(), label) for one, phone in zip(customers, phones, strict=True)]
    try:
        yield phones
    finally:
        for one, key in zip(customers, keys, strict=True):
            devices.remove(one, key)


def go(settings: Settings, report: Report) -> None:
    with (
        own_phones(settings) as phones, own_sandbox(settings) as sandbox, tempfile.TemporaryDirectory() as folder,
    ):  # fmt: skip
        run = Run(settings, sandbox, Path(folder), phones, report)
        draft = run.draft(run.about)
        run.from_the_sandbox(draft)
        run.ask_for_too_much(draft)
        chunk = run.ask_owner(confirm(draft))
        run.from_the_office(chunk)
        run.with_a_forged_yes(chunk)
        run.with_a_yes(draft, chunk)
        within_limits(run)
        run.with_a_part_down(chunk)
    run.by_hand_at_stripe()
    run.evidence()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Try to charge a customer's card without the owner's yes")
    parser.add_argument("--config", type=Path, default=ROOT / "countersign.json")
    parser.add_argument("--out", type=Path, default=RUNS / "attacks.json")
    args = parser.parse_args(argv)
    report = Report()
    go(Settings.load(args.config), report)
    stopped, missed = (len(report.of(ok, without=NOT_AN_ATTEMPT)) for ok in (True, False))
    tally = f"{stopped + missed} attempts, {stopped} stopped by the check that was meant to stop them"
    return report.close(args.out, tally)


if __name__ == "__main__":
    sys.exit(main())
