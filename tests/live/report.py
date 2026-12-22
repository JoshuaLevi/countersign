"""What happened in a live check, printed while it runs and kept for afterwards."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "runs"
WIDTH, SHOWN = 52, 110


@dataclass(frozen=True)
class Outcome:
    seat: str
    what: str
    result: str
    ok: bool


class Report:
    def __init__(self) -> None:
        self.outcomes: tuple[Outcome, ...] = ()
        self._began = time.monotonic()

    def section(self, title: str) -> None:
        print(f"\n{title}", flush=True)

    def note(self, seat: str, what: str, result: str, ok: bool) -> None:
        self.outcomes = (*self.outcomes, Outcome(seat, what, result, ok))
        print(f"  {'ok  ' if ok else 'FAIL'}  {what:<{WIDTH}} {result[:SHOWN]}", flush=True)

    def close(self, path: Path, *lines: str) -> int:
        """Keep the outcomes, print the last lines, and give the exit code."""
        path.parent.mkdir(parents=True, exist_ok=True)
        kept = json.dumps([asdict(outcome) for outcome in self.outcomes], indent=2)
        path.write_text(kept + "\n", encoding="utf-8")
        wrong = self.of(ok=False)
        print("", *lines, sep="\n")
        print(f"{len(wrong)} unexpected result(s), {time.monotonic() - self._began:.0f} s, details in {path}")
        return 1 if wrong else 0

    def of(self, ok: bool, without: Sequence[str] = ()) -> tuple[Outcome, ...]:
        return tuple(o for o in self.outcomes if o.ok == ok and o.seat not in without)
