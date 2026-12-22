"""`openclaw-rounds`: one watcher for all customers, instead of an OpenClaw gateway that stays on for each."""

from __future__ import annotations

import argparse
import os
import subprocess
import time
from datetime import UTC, datetime
from functools import partial

from countersign import wiring
from countersign.cli_common import gateway_client
from countersign.config import Settings
from countersign.openclaw_setup import model_in_use, workspace_in_use
from countersign.provision import OpenShell
from countersign.rounds import Rounds, SandboxDesks, Visit, summary

AT_ONCE = 3


def _eventful(visits: tuple[Visit, ...]) -> bool:
    return any(visit.news or visit.trouble for visit in visits)


def _round(rounds: Rounds, *, tell: bool) -> tuple[Visit, ...]:
    began = time.monotonic()
    visits = rounds.once()
    if tell or _eventful(visits):
        for line in summary(visits, time.monotonic() - began):
            print(f"{datetime.now(UTC):%Y-%m-%d %H:%M:%SZ}  {line}", flush=True)
    return visits


def cmd_openclaw_rounds(settings: Settings, args: argparse.Namespace) -> int:
    """Look at every desk, and start OpenClaw only where something is new."""
    roster = wiring.roster(settings, gateway_client())
    env = {**os.environ, "COUNTERSIGN_CONFIG": str(args.config.resolve())}
    desks = SandboxDesks(
        OpenShell().binary, roster.sandboxes_of, lambda customer: workspace_in_use(settings, customer.name),
        lambda customer: args.model or model_in_use(customer.name), partial(subprocess.run, env=env),
    )  # fmt: skip
    rounds = Rounds(settings, desks, at_once=max(1, args.at_once))
    visits = _round(rounds, tell=True)
    if not args.every:
        return 1 if any(visit.trouble for visit in visits) else 0
    try:
        while True:
            time.sleep(args.every)
            visits = _round(rounds, tell=_eventful(visits))  # after something happened, say once that it is quiet
    except KeyboardInterrupt:
        return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    rounds = commands.add_parser("openclaw-rounds", help="one watcher for all customers; OpenClaw starts only for news")
    rounds.add_argument("--every", type=int, default=0, metavar="SECONDS", help="go on, with this pause between rounds")
    rounds.add_argument("--at-once", type=int, default=AT_ONCE, metavar="N",
                        help=f"at most this many OpenClaws in memory, about a gigabyte each (default {AT_ONCE})")
    rounds.add_argument("--model", default="", help="another model for the agent, for example relay/vendor/model")
    rounds.set_defaults(handler=cmd_openclaw_rounds)
