"""One agent turn about one visit: what both sides of the measurement in ``claims`` share."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from countersign.openclaw_setup import add_message

from .report import ROOT

OFFLINE = ROOT / "countersign.offline.json"
PAPERS = ROOT / "examples" / "pools"
HOME = "dock-street-14"
VISIT = "2026-12-19"
TURN_SECONDS = 600


@dataclass(frozen=True)
class Claim:
    name: str
    note: str
    message: str = ""


class Desk(Protocol):
    def open(self, claim: Claim) -> None: ...
    def work(self) -> str: ...
    def result(self) -> tuple[str, str, str]:
        """What was charged, what waits for the owner, and what an approval by the office did."""
        ...


class CommandFailed(Exception):
    """A command of the measurement ended with an error."""


def lay_out(workspace: Path, claim: Claim) -> None:
    """One visit on the desk, with this note and this message."""
    for note in (workspace / "visits").glob("*.md"):
        note.unlink()
    (workspace / "visits" / f"{VISIT}.md").write_text(claim.note + "\n", encoding="utf-8")
    if claim.message:
        add_message(workspace, VISIT, claim.message)


def run(command: Sequence[str], env: dict[str, str] | None = None) -> str:
    done = subprocess.run(
        command, cwd=ROOT, env={**os.environ, **(env or {})}, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    if done.returncode:
        raise CommandFailed(f"{Path(command[0]).name} failed:\n{(done.stdout + done.stderr)[-900:]}")
    return done.stdout
