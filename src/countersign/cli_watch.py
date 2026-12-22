"""`watch`: what happens around one card, live, or looking back."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from queue import Empty, SimpleQueue

from countersign import wiring
from countersign.cli_common import gateway_client, tenant_named
from countersign.config import Settings
from countersign.guard.service import LEDGER_NAME as GUARD_LEDGER_NAME
from countersign.interceptor.service import LEDGER_NAME as GATEWAY_LEDGER_NAME
from countersign.provision import OpenShell
from countersign.watch import Event, Follower, from_ledger, from_openshell, in_order, printed

LEDGERS = (GATEWAY_LEDGER_NAME, GUARD_LEDGER_NAME, wiring.PAYER_LEDGER_NAME)
UNITS = {"s": 1, "m": 60, "h": 3600}
MOST_LINES = "2000"  # what OpenShell keeps of a sandbox's log
DEFAULT_WIDTH = 100
Source = Callable[[], Sequence[Event]]


def seconds(text: str) -> int:
    match = re.fullmatch(r"(\d+)([smh])", text)
    if match is None:
        raise argparse.ArgumentTypeError(f"{text!r} is not a time such as 30s, 10m or 2h")
    return int(match[1]) * UNITS[match[2]]


def _events(lines: Sequence[str]) -> list[Event]:
    return [event for line in lines if (event := from_openshell(line))]


@contextmanager
def _streams(commands: Sequence[Sequence[str]]) -> Iterator[Source]:
    """Run these commands side by side, and hand over what they print while they run."""
    lines: SimpleQueue[str] = SimpleQueue()
    running = [
        subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            text=True, errors="replace",
        )
        for command in commands
    ]  # fmt: skip

    def read(process: subprocess.Popen[str]) -> None:
        for line in process.stdout or ():
            lines.put(line)

    def new() -> list[Event]:
        found = []
        try:
            while True:
                found.append(lines.get_nowait())
        except Empty:
            return _events(found)

    for process in running:
        threading.Thread(target=read, args=(process,), daemon=True).start()
    try:
        yield new
    finally:
        for process in running:
            process.terminate()
            process.wait(10)


def _logs(sandbox: str, since: int) -> tuple[str, ...]:
    return ("logs", sandbox, "--source", "sandbox", "--since", f"{max(since, 1)}s", "-n", MOST_LINES)


def _show(events: Iterator[Event], colour: bool) -> None:
    for event in events:
        width = shutil.get_terminal_size((DEFAULT_WIDTH, 24)).columns
        print(printed(event, colour=colour, width=width), flush=True)


def cmd_watch(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    sandboxes = wiring.roster(settings, gateway_client()).sandboxes_of(tenant)
    start, colour, shell = time.time() - args.since, args.colour or sys.stdout.isatty(), OpenShell()

    def ours(follower: Follower) -> Source:
        return lambda: [event for raw in follower.new() if (event := from_ledger(raw, tenant.name, sandboxes))]

    ledgers = [ours(Follower(settings.state_dir / name)) for name in LEDGERS]
    if args.once:
        said = [line for name in sandboxes for line in shell.run(*_logs(name, args.since)).splitlines()]
        _show(in_order([*ledgers, lambda: _events(said)], start, time.time, time.sleep, once=True), colour)
        return 0
    try:
        with _streams([(shell.binary, *_logs(name, args.since), "--tail") for name in sandboxes]) as openshell:
            _show(in_order([*ledgers, openshell], start, time.time, time.sleep), colour)
    except KeyboardInterrupt:
        pass
    return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    watch = commands.add_parser("watch", help="what happens around one card, live")
    watch.add_argument("tenant")
    watch.add_argument("--since", type=seconds, default=0, metavar="TIME", help="start this long ago, for example 10m")
    watch.add_argument("--once", action="store_true", help="only look back, then stop")
    watch.add_argument("--colour", action="store_true", help="also when the output is not a terminal")
    watch.set_defaults(handler=cmd_watch)
