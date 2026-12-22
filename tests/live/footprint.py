"""What does it take to keep the customers' agents running?

    python -m tests.live.footprint [--config FILE] [--out FILE]

Reads how much memory every part of a running set-up holds: OpenShell's gateway and Countersign's
three services, which all customers share, and for each its sandbox and its OpenClaw gateway. Or,
with `services.sh start rounds`, the one watcher that all customers share instead of those. The
stand-ins for Stripe and for the model are left out, because a company would not run those. A
process counts with everything it holds, also what it shares with another process, so the real
numbers are a little lower.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from countersign import wiring
from countersign.cli_common import gateway_client
from countersign.config import Settings

from .report import ROOT, RUNS
from .turns import OFFLINE, CommandFailed, run

SERVICES = {"interceptor": "check on the rules", "guard": "check on the requests", "payer": "the owner's page"}
WATCHER = "the watcher of all customers"
GATEWAY = "openshell-gateway"
IN_MB = {"KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0, "B": 1 / 1024**2}


@dataclass(frozen=True)
class Process:
    parent: int
    kb: int


@dataclass(frozen=True)
class Part:
    """One part of the set-up. Without a customer it is shared by all."""

    what: str
    mb: float
    customer: str = ""


def processes_in(listed: str) -> Mapping[int, Process]:
    """From ``ps -axo pid=,ppid=,rss=``."""
    rows = (line.split() for line in listed.splitlines() if line.strip())
    return {int(pid): Process(int(parent), int(kb)) for pid, parent, kb in rows}


def tree_mb(processes: Mapping[int, Process], root: int) -> float:
    """What a process holds, with everything that it started."""
    if root not in processes:
        raise LookupError(f"process {root} does not run")
    family, found = {root}, {root}
    while found:
        found = {pid for pid, process in processes.items() if process.parent in found} - family
        family = family | found
    return sum(processes[pid].kb for pid in family) / 1024


def container_mb(stats: str, sandboxes: Sequence[str]) -> float:
    """What these sandboxes hold, each with OpenShell's supervisor next to it."""
    total = 0.0
    for sandbox in sandboxes:
        rows = [line.split("\t")[1].split()[0] for line in stats.splitlines() if f"-{sandbox}-" in line]
        if not rows:
            raise LookupError(f"sandbox {sandbox} does not run")
        total += sum(_mb(row) for row in rows)
    return total


def _mb(shown: str) -> float:
    unit = next(unit for unit in IN_MB if shown.endswith(unit))
    return float(shown.removesuffix(unit)) * IN_MB[unit]


def shared(parts: Sequence[Part]) -> float:
    return sum(part.mb for part in parts if not part.customer)


def per_customer(parts: Sequence[Part]) -> float:
    customers = {part.customer for part in parts if part.customer}
    return (sum(part.mb for part in parts) - shared(parts)) / len(customers)


def table(parts: Sequence[Part]) -> str:
    named = [(f"  {part.what}{', ' if part.customer else ''}{part.customer}", part.mb) for part in parts]
    rows = (*named, ("shared by all customers", shared(parts)), ("for every customer", per_customer(parts)))
    return "\n".join(f"{name:<40}{round(mb):>5} MB" for name, mb in rows)


def recorded(name: str, folder: Path = ROOT / "run") -> int:
    """The process that ``services.sh`` started under this name; 0 when there is none."""
    try:
        return int((folder / f"{name}.pid").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0


def look(settings: Settings) -> tuple[Part, ...]:
    processes = processes_in(run(["ps", "-axo", "pid=,ppid=,rss="]))
    stats = run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"])
    gateway = int(run(["pgrep", "-o", "-f", f"{GATEWAY}( |$)"]).split()[0])
    roster = wiring.roster(settings, gateway_client())
    common = [Part("OpenShell's gateway", tree_mb(processes, gateway))]
    common += [Part(what, tree_mb(processes, recorded(name))) for name, what in SERVICES.items()]
    if watcher := recorded("rounds"):
        common += [Part(WATCHER, tree_mb(processes, watcher))]
    customers = []
    for tenant in settings.tenants:
        if not watcher:
            openclaw = recorded(f"openclaw-{tenant.name}")
            customers += [Part("OpenClaw", tree_mb(processes, openclaw), tenant.title)]
        customers += [Part("sandbox", container_mb(stats, roster.sandboxes_of(tenant)), tenant.title)]
    return (*common, *customers)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="What does it take to keep the customers' agents running?")
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--out", type=Path, default=RUNS / "footprint.json")
    args = parser.parse_args(argv)
    parts = look(Settings.load(args.config))
    machine = f"{platform.system()} {platform.machine()}, {os.cpu_count()} processors"
    print(f"{machine}\n{table(parts)}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    doc = {"machine": machine, "parts": [asdict(part) for part in parts]}
    args.out.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (CommandFailed, LookupError) as failure:
        sys.exit(str(failure))
