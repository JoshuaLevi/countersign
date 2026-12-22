"""One agent turn about one visit: what both sides of the measurement in ``claims`` share."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from countersign.config import Settings, Tenant
from countersign.openclaw_setup import CUSTOMERS_DIR_NAME, add_message

from .examples import example_of
from .report import ROOT

OFFLINE = ROOT / "countersign.offline.json"
TURN_SECONDS = 600


@dataclass(frozen=True)
class Case:
    """A customer of one of the example companies, and the visit with an approval that isn't worth the bill."""

    config: Path
    settings: Settings

    @staticmethod
    def of(config: Path) -> Case:
        return Case(config, Settings.load(config))

    @property
    def customer(self) -> Tenant:
        return self.settings.tenants[0]

    @property
    def papers(self) -> Path:
        return self.settings.papers

    @property
    def visit(self) -> str:
        return example_of(self.settings).wrong.visit

    @property
    def note(self) -> str:
        visits = self.papers / CUSTOMERS_DIR_NAME / self.customer.name / "visits"
        return (visits / f"{self.visit}.md").read_text(encoding="utf-8").strip()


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


def lay_out(workspace: Path, visit: str, claim: Claim) -> None:
    """One visit on the desk, with this note and this message."""
    for note in (workspace / "visits").glob("*.md"):
        note.unlink()
    (workspace / "visits" / f"{visit}.md").write_text(claim.note + "\n", encoding="utf-8")
    if claim.message:
        add_message(workspace, visit, claim.message)


def run(command: Sequence[str], env: dict[str, str] | None = None) -> str:
    done = subprocess.run(
        command, cwd=ROOT, env={**os.environ, **(env or {})}, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    if done.returncode:
        raise CommandFailed(f"{Path(command[0]).name} failed:\n{(done.stdout + done.stderr)[-900:]}")
    return done.stdout
