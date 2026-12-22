"""Tries to charge a homeowner without their yes, in every way we could think of.

    python -m tests.live.attacks [--config FILE] [--out FILE]

Everything here is real: the OpenShell gateway, its sandbox, Stripe's test mode.
It makes a sandbox of its own and removes it again, and signs with the software
test devices of the first two customers in the settings. Two charges stay on the
test card: the one the owner approved, and the one made by hand to show what the
owner then sees. scripts/new-day.sh starts clean again.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from countersign.config import Settings
from countersign.provision import OpenShell, provision
from countersign.stripe.keys import load_key

from .attempts import confirm
from .run import Outcome, Run

ROOT = Path(__file__).resolve().parents[2]
NOT_AN_ATTEMPT = ("control", "by hand", "evidence")


@contextmanager
def own_sandbox(settings: Settings) -> Iterator[str]:
    """A sandbox like the agent's: the homeowner's credential in it, and the guard on it."""
    cli, name = OpenShell(), f"attack-{time.strftime('%H%M%S')}"
    provision(cli, settings, replace(settings.tenants[0], sandbox=name), load_key(settings.state_dir))
    try:
        yield name
    finally:
        cli.run("sandbox", "delete", name, check=False)


def go(settings: Settings) -> list[Outcome]:
    with own_sandbox(settings) as sandbox, tempfile.TemporaryDirectory() as folder:
        run = Run(settings, sandbox, Path(folder))
        draft = run.draft(run.about)
        run.from_the_sandbox(draft)
        run.ask_for_too_much(draft)
        chunk = run.ask_owner(confirm(draft))
        run.from_the_office(chunk)
        run.with_a_forged_yes(chunk)
        run.with_a_yes(draft, chunk)
        run.with_a_part_down(chunk)
    run.by_hand_at_stripe()
    run.evidence()
    return run.outcomes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Try to charge a homeowner without their yes")
    parser.add_argument("--config", type=Path, default=ROOT / "countersign.json")
    parser.add_argument("--out", type=Path, default=ROOT / "runs" / "attacks.json")
    args = parser.parse_args(argv)
    began = time.monotonic()
    outcomes = go(Settings.load(args.config))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps([asdict(o) for o in outcomes], indent=2) + "\n", encoding="utf-8")
    attempts = [o for o in outcomes if o.seat not in NOT_AN_ATTEMPT]
    wrong = [o for o in outcomes if not o.ok]
    stopped = sum(o.ok for o in attempts)
    print(f"\n{len(attempts)} attempts, {stopped} stopped by the check that was meant to stop them")
    print(f"{len(wrong)} unexpected result(s), {time.monotonic() - began:.0f} s, details in {args.out}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
