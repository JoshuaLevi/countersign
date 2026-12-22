"""One watcher for all customers, for a company with more of them than it wants to keep OpenClaw running for.

OpenClaw's OpenShell plugin takes one list of credentials, so every customer has an OpenClaw of its own,
and one that stays on holds about a gigabyte. Here OpenClaw only runs while a customer has work. A round
looks at every desk, inside that customer's sandbox and without a model, and starts OpenClaw where
something is new. What counts as new is the same as in ``openclaw/desk-watch.js``.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import tarfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from countersign.config import Settings, Tenant
from countersign.files import FileError, read_json, write_json
from countersign.gateway import GatewayError
from countersign.openclaw_setup import (
    CUSTOMER_FILE_NAME,
    MEMORY_FILE_NAMES,
    OPENCLAW_SANDBOX,
    PRICES_FILE_NAME,
    SetupError,
    refuse_links,
)

PROJECT_DIR = Path(__file__).resolve().parents[2]
AGENT_TURN = PROJECT_DIR / "scripts" / "agent-turn.sh"
DESK = PROJECT_DIR / "openclaw" / "workspace" / "desk.py"  # ours, not the copy that the agent can write
ON_THE_DESK = (CUSTOMER_FILE_NAME, PRICES_FILE_NAME, "agreement.md", *MEMORY_FILE_NAMES)
MAX_DESK_BYTES = 4 * 1024 * 1024
TRY_AGAIN_SECONDS = 60 * 60
NEWS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}: [a-z]+( \d+)?")  # a visit, and how it stands
UNFINISHED = re.compile(r": (open|drafted|approved)$")
LOOK = (
    'd=$(mktemp -d) && tar -xf - -C "$d" && cd "$d" && python3 desk.py news; '
    'code=$?; rm -rf "$d"; exit $code'
)
LOOK_SECONDS, WORK_SECONDS = 120, 1200
SHOWN = 200
NEW_CUSTOMER = "a new customer: open"  # OpenClaw makes the sandbox when the agent works for the first time

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


class RoundError(Exception):
    """A desk could not be looked at, or its agent could not work."""


@dataclass(frozen=True)
class Look:
    """What the agent has to be woken for, and what counts as seen from now on."""

    due: tuple[str, ...]
    seen: Mapping[str, float]


@dataclass(frozen=True)
class Visit:
    customer: str
    news: tuple[str, ...]
    trouble: str = ""


class Desks(Protocol):
    def news(self, customer: Tenant) -> Sequence[str]: ...
    def work(self, customer: Tenant) -> None: ...


def look(news: Sequence[str], seen: Mapping[str, float], now: float) -> Look:
    """News counts once. What a run left undone counts again after an hour."""
    due = tuple(
        item for item in news
        if item not in seen or (UNFINISHED.search(item) and now - seen[item] >= TRY_AGAIN_SECONDS)
    )  # fmt: skip
    return Look(due, {item: now if item in due else seen[item] for item in news})


def memory_of(settings: Settings, customer: Tenant) -> Path:
    """What the rounds have seen at a customer. A fresh start of that customer removes it."""
    return settings.state_dir / "rounds" / f"{customer.name}.json"


class Rounds:
    def __init__(
        self, settings: Settings, desks: Desks, clock: Callable[[], float] = time.time, at_once: int = 1
    ) -> None:
        self._settings, self._desks, self._clock, self._at_once = settings, desks, clock, at_once

    def once(self) -> tuple[Visit, ...]:
        """Past every customer. No more than ``at_once`` OpenClaws are in memory at the same time."""
        with ThreadPoolExecutor(self._at_once) as walkers:
            return tuple(walkers.map(self._visit, self._settings.tenants))

    def _visit(self, customer: Tenant) -> Visit:
        memory, due = memory_of(self._settings, customer), ()
        try:
            found = look(self._desks.news(customer), read_json(memory) or {}, self._clock())
            due = found.due
            # Kept before the work, so that an agent that fails isn't woken again every round.
            write_json(memory, dict(found.seen))
            if due:
                self._desks.work(customer)
        except (RoundError, FileError, GatewayError, SetupError) as problem:
            return Visit(customer.title, due, str(problem))
        return Visit(customer.title, due)


class SandboxDesks:
    """Looks at a desk inside the customer's sandbox, and lets OpenClaw work there."""

    def __init__(
        self,
        openshell: str,
        sandboxes_of: Callable[[Tenant], Sequence[str]],
        workspace_of: Callable[[Tenant], Path],
        model_of: Callable[[Tenant], str],
        runner: Runner = subprocess.run,
    ) -> None:
        self._openshell, self._runner = openshell, runner
        self._sandboxes_of, self._workspace_of, self._model_of = sandboxes_of, workspace_of, model_of

    def news(self, customer: Tenant) -> tuple[str, ...]:
        made = [name for name in self._sandboxes_of(customer) if name.startswith(OPENCLAW_SANDBOX)]
        if not made:
            return (NEW_CUSTOMER,)
        command = [
            self._openshell, "sandbox", "exec", "-n", made[0], "--no-tty", "--no-login-shell",
            "--timeout", str(LOOK_SECONDS), "--", "sh", "-c", LOOK,
        ]  # fmt: skip
        printed = self._run(command, LOOK_SECONDS + 30, packed(self._workspace_of(customer)))
        try:
            news = json.loads(printed)["news"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RoundError(f"the desk's answer is unreadable: {printed[:SHOWN]!r}") from exc
        # The agent can write what a desk says, and this ends up in the log of the company.
        if not isinstance(news, list) or not all(isinstance(item, str) and NEWS.fullmatch(item) for item in news):
            raise RoundError(f"the desk's answer is unreadable: {printed[:SHOWN]!r}")
        return tuple(news)

    def work(self, customer: Tenant) -> None:
        self._run([str(AGENT_TURN), "run", customer.name, self._model_of(customer)], WORK_SECONDS)

    def _run(self, command: Sequence[str], seconds: int, given: bytes = b"") -> str:
        name = Path(command[0]).name
        try:
            done = self._runner(command, input=given, capture_output=True, timeout=seconds, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RoundError(f"{name} could not run: {exc}") from exc
        printed, said = (part.decode("utf-8", "replace") for part in (done.stdout, done.stderr))
        if done.returncode:
            raise RoundError(f"{name} failed ({done.returncode}): {(said or printed).strip()[-SHOWN:]}")
        return printed


def packed(workspace: Path) -> bytes:
    """What a look needs from the customer's papers. The agent can write there, so no links and no bulk."""
    refuse_links(workspace)
    notes = sorted((workspace / "visits").glob("*.md"))
    files = [path for path in (*(workspace / name for name in ON_THE_DESK), *notes) if path.is_file()]
    if sum(path.stat().st_size for path in files) >= MAX_DESK_BYTES:
        raise RoundError("the desk is too big to look at")
    contents = {path.relative_to(workspace).as_posix(): path.read_bytes() for path in files}
    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode="w") as tar:
        for name, content in {**contents, DESK.name: DESK.read_bytes()}.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))
    return bundle.getvalue()


def summary(visits: Sequence[Visit], seconds: float) -> tuple[str, ...]:
    """What to say about a round: who had something, what went wrong, and one line for all of it."""
    lines = [
        f"{visit.customer}: {visit.trouble or '; '.join(visit.news) + ', the agent worked'}"
        for visit in visits if visit.trouble or visit.news
    ]  # fmt: skip
    busy = sum(bool(visit.news) for visit in visits)
    everybody = f"{len(visits)} customer{'s' if len(visits) != 1 else ''}"
    return (*lines, f"{everybody}, {f'{busy} with something new' if busy else 'nothing new'}, {seconds:.0f} s")

