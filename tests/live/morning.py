"""A whole morning for one customer, written down: nobody starts the agent, OpenClaw's own watcher does.

    python -m tests.live.morning [--config FILE] [--model ID] [--every 5m] [--out FILE]

The owner is the only one who does anything. They allow small repairs in advance, ask something about
the second bill and then say yes to it, and say no to the third. As in ``day``, a script plays them,
with a passkey in a headless Chrome.

Everything is put in the order of the clock: what OpenClaw told the agent, what the agent ran and what
its desk answered (OpenClaw's own history of each run), and what OpenShell, the guard, the interceptor
and the owner did (`countersign watch`). FILE is the page to read; next to it comes a .json with every
answer whole, and what the agent thought.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from countersign.cli_watch import following
from countersign.config import Settings
from countersign.watch import AGENT, OPENCLAW, Event, in_order, printed

from .day import SCRIPTED, Day
from .examples import Bill
from .report import RUNS, Report
from .traces import STRIPE_HOST
from .turns import OFFLINE

THINKS, ANSWER = "thinks", ""
NEWS = "New or still to do: "  # openclaw/desk-watch.js
AROUND = "\nCurrent time: "  # from here on it is what OpenClaw tells every automation
BY_OPENCLAW = "internal_system"
IN_THE_FOLDER = re.compile(r"^/\S*?/(?:workspace|agent-workspaces/[^/]+)/")  # the agent's folder, in the sandbox or outside
HEAD, BELOW = ("visit", "bill", "status", "error", "total", "payment", "card", "file"), ("lines", "messages", "message", "owner_says")
WIDTH = 110
MOST_RUNS, PAGE = "50", 100
OWNER_SECONDS = 1_500  # the watcher looks every five minutes, and a run of the agent can take some minutes

Message = Mapping[str, Any]


@dataclass(frozen=True)
class WakeUp:
    """One time that OpenClaw started the agent, with everything that was said in it."""

    messages: tuple[Message, ...]

    @property
    def began(self) -> float:
        return float(self.messages[0]["timestamp"]) / 1000

    @property
    def seconds(self) -> int:
        return round(self.messages[-1]["timestamp"] / 1000 - self.began)


# What was said, as events


def _row(one: Mapping[str, Any]) -> str:
    """One answer of the desk: where the bill stands, and under it the words that somebody has to read."""
    head = "  ".join(str(one[key]) for key in HEAD if one.get(key))
    if "file" in one:  # the report: the agent says the same right after it
        return head
    below = [text for key in BELOW for text in ([one[key]] if isinstance(one.get(key), str) else one.get(key) or ())]
    return "\n".join([head, *(f"{'':12}{text}" for text in below if text)])


def short(tool: str, answer: str) -> str:
    """What the agent's desk answered. Other answers, and the text of a file, are not for the page."""
    try:
        said, _ = json.JSONDecoder().raw_decode(answer)
    except ValueError:
        return ""
    if tool == "read" or not isinstance(said, dict) or "ok" not in said:
        return ""
    return "\n".join(filter(None, (_row(one).strip("\n") for one in said.get("visits", [said]))))


def _asks(calls: Sequence[Mapping[str, Any]]) -> Iterator[str]:
    """What the agent runs. Files that it opens together are one line."""
    files = [IN_THE_FOLDER.sub("", str(call["arguments"].get("path", ""))) for call in calls if call["name"] == "read"]
    if files:
        yield f"reads {', '.join(files)}"
    for call in calls:
        if call["name"] == "exec":
            yield f"$ {call['arguments'].get('command', '')}"
        elif call["name"] != "read":
            yield f"{call['name']} {json.dumps(call['arguments'], ensure_ascii=False)}"


def _events(message: Message, whole: bool) -> Iterator[tuple[str, str]]:
    content = message["content"]
    parts = [{"type": "text", "text": content}] if isinstance(content, str) else content
    texts = [str(part["text"]).strip() for part in parts if part["type"] == "text"]
    if (message.get("provenance") or {}).get("kind") == BY_OPENCLAW:
        told = "\n".join(texts)
        yield OPENCLAW, "wakes the agent: " + " ".join((told if whole else told.partition(AROUND)[0]).split())
    elif message["role"] == "toolResult":
        yield from ((ANSWER, text if whole else short(str(message.get("toolName")), text)) for text in texts)
    else:
        thoughts = [str(part["thinking"]).strip() for part in parts if part["type"] == "thinking"]
        yield from ((THINKS, thought) for thought in thoughts if whole)
        yield from ((AGENT, text) for text in texts)
        yield from ((AGENT, asked) for asked in _asks([part for part in parts if part["type"] == "toolCall"]))


def told(wake_up: WakeUp, whole: bool = False) -> list[Event]:
    """One run of the agent. ``whole`` keeps its thoughts and every answer as it came."""
    return [
        Event(message["timestamp"] / 1000, who, what)
        for message in wake_up.messages
        for who, what in _events(message, whole)
        if what
    ]


def reason_of(wake_up: WakeUp) -> str:
    return told(wake_up)[0].what.partition(NEWS)[2]


def merged(wake_ups: Sequence[WakeUp], decisions: Sequence[Event], whole: bool = False) -> list[Event]:
    said = [event for wake_up in wake_ups for event in told(wake_up, whole)]
    return sorted([*said, *decisions], key=lambda event: event.at)


# The page


def _wrapped(line: str, room: int) -> list[str]:
    """What goes on stays under its own line. A path or a name with a hyphen is not cut in two."""
    deeper = " " * (len(line) - len(line.lstrip()) + 2)
    return textwrap.wrap(line, room, subsequent_indent=deeper, break_on_hyphens=False) or [""]


def on_the_page(event: Event) -> str:
    """As `countersign watch` prints it, but a message of several lines keeps its lines."""
    first, *more = event.what.splitlines() or [""]
    head = printed(replace(event, what=first), color=False, width=WIDTH)
    indent = " " * (len(printed(replace(event, what="x" * 9), color=False, width=WIDTH)) - 9)
    rest = [piece for line in more for piece in _wrapped(line, WIDTH - len(indent))]
    return "\n".join(line.rstrip() for line in (*head.splitlines(), *(indent + piece for piece in rest)))


def in_words(every: str) -> str:
    return f"{every[:-1]} {'minutes' if every.endswith('m') else 'seconds'}"


def _title(settings: Settings, model: str, every: str, wake_ups: Sequence[WakeUp]) -> list[str]:
    day = f"{datetime.fromtimestamp(wake_ups[0].began):%-d %B %Y}"
    stripe = "Stripe's test mode charged" if settings.processor.host == STRIPE_HOST else "a stand-in played Stripe"
    return [
        f"# A morning at {settings.tenants[0].title}, on {day}. Nobody started the agent and nobody typed to it. OpenClaw",
        f"# looked at the desk every {in_words(every)}, and woke the agent ({model}) {len(wake_ups)} times:",
        "#",
        *(f"#   {datetime.fromtimestamp(one.began):%H:%M:%S}  {one.seconds:>4} s  {reason_of(one)}" for one in wake_ups),
        "#",
        "# The owner is the only one who did something: limits for small repairs, one question, one yes and one no.",
        f"# A script played the owner, with a passkey in a headless Chrome, and {stripe}.",
        "#",
        "# Everything below comes from the logs, in the order of the clock: OpenClaw's own history of these runs, and",
        "# `countersign watch`. Of what the agent got back, only the answers of its desk are here, in short. All of",
        "# it, with what the agent thought, is in the .json next to this page.",
    ]


def save(out: Path, title: Sequence[str], wake_ups: Sequence[WakeUp], decisions: Sequence[Event]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for event in merged(wake_ups, decisions):
        lines += [*([""] if event.who == OPENCLAW else []), on_the_page(event)]
    out.write_text("\n".join([*title, "", *lines]).rstrip() + "\n", encoding="utf-8")
    raw = [
        {"at": datetime.fromtimestamp(event.at).astimezone().isoformat(timespec="milliseconds"),
         "who": event.who or "answer", "what": event.what, "allowed": event.allowed}
        for event in merged(wake_ups, decisions, whole=True)
    ]  # fmt: skip
    kept = json.dumps(raw, ensure_ascii=False, indent=1)
    out.with_suffix(".json").write_text(kept + "\n", encoding="utf-8")


# The morning


def whole_history(gateway: Callable[[dict[str, Any]], Mapping[str, Any]], run: Mapping[str, Any]) -> tuple[Any, ...]:
    """Everything that was said in one run. OpenClaw gives it in pages, the newest first, while the automation exists."""
    said: tuple[Any, ...] = ()
    cursor: dict[str, Any] = {}
    while True:
        page = gateway({"id": run["jobId"], "runId": run["runId"], "limit": PAGE, **cursor})
        said = (*page["messages"], *said)
        if not page.get("nextCursor"):
            break
        cursor = {"cursor": page["nextCursor"]}
    if not said:
        raise SystemExit(f"OpenClaw has no history of run {run['runId']}")
    return said


class Morning(Day):
    every = "5m"

    def openclaw(self, *arguments: str) -> dict[str, Any]:
        """What this customer's OpenClaw gateway answers."""
        program = shutil.which("openclaw") or "openclaw"
        command = [program, "--profile", self.customer.name, *arguments, "--json"]
        done = subprocess.run(command, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
        if done.returncode:
            raise SystemExit(f"openclaw {' '.join(arguments[:3])} failed")  # not its output: it may name its token
        answer: dict[str, Any] = json.loads(done.stdout)
        return answer

    def runs(self, since: float) -> list[dict[str, Any]]:
        """The runs that have ended, the oldest first."""
        entries = self.openclaw("cron", "runs", "--all", "--limit", MOST_RUNS)["entries"]
        return sorted((one for one in entries if one["runAtMs"] / 1000 >= since), key=lambda one: one["runAtMs"])

    def history_of(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.openclaw("gateway", "call", "cron.history", "--params", json.dumps(params))

    def wake_ups(self, since: float) -> list[WakeUp]:
        return [WakeUp(whole_history(self.history_of, one)) for one in self.runs(since)]

    def must(self, what: str, result: str, ok: bool) -> None:
        self.check(what, result, ok)
        if not ok:
            raise SystemExit("so there is no morning to keep")

    def before(self) -> None:
        """The owner sets up a phone and allows small repairs. After this only OpenClaw starts the agent."""
        self.report.section("before the morning")
        self.set_up(self.customer)
        limits = ("--daily", str(self.expected.daily), "--monthly", str(self.expected.monthly))
        self.countersign("mandate", "draft", self.customer.name, *limits)
        self.must("the owner allows small repairs", self.phone(self.customer, "allow-mandate")["allow-mandate"], True)
        self.countersign("openclaw-jobs", self.customer.name, "--every", self.every, "--model", self.reference)

    def with_the_owner(self, bill: Bill) -> None:
        """A bill inside the limits waits too, for a second, until the gateway has looked. That one is not meant."""
        on_the_phone: list[str] = []

        def look() -> bool:
            waits = self.waiting(self.customer)
            if waits and waits.statement.charge.visit == bill.visit:
                on_the_phone.append(waits.to_view()["total"])
            return bool(on_the_phone)

        self.until(look, OWNER_SECONDS)
        total = on_the_phone[0] if on_the_phone else "nothing"
        self.must(f"{bill.total} is on the owner's phone", total, total == bill.total)

    def morning(self) -> None:
        self.report.section(f"the morning: OpenClaw looks every {self.every}")
        small, large, wrong = self.expected.small, self.expected.large, self.expected.wrong
        self.with_the_owner(large)
        self.must(f"{small.total} was charged inside the limits", "at Stripe", small.visit in self.charged(self.customer))
        ask, wait = f"ask={self.expected.question}", f"wait-answer={OWNER_SECONDS}"
        said = self.phone(self.customer, ask, wait)
        self.must("the owner asks, and the agent answers", said[wait], bool(said[wait]))
        self.phone(self.customer, "approve")
        self.until(lambda: large.visit in self.charged(self.customer), OWNER_SECONDS)
        self.must(f"after a yes {large.total} is charged", "at Stripe", large.visit in self.charged(self.customer))
        self.with_the_owner(wrong)
        self.phone(self.customer, f"refuse={self.expected.refusal}")
        refused = time.time()
        self.must("after a no the agent hears it", "in a run of its own", self.until(lambda: self.runs(refused), OWNER_SECONDS))
        self.must(f"{wrong.total} is never charged", "not at Stripe", wrong.visit not in self.charged(self.customer))

    def tidy(self) -> None:
        self.countersign("openclaw-jobs", self.customer.name, "--off")
        super().tidy()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A whole morning for one customer, written down")
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--model", default=SCRIPTED, help="a hosted model instead of the offline stand-in")
    parser.add_argument("--every", default=Morning.every, help="how often OpenClaw looks for news")
    parser.add_argument("--out", type=Path, default=RUNS / "morning.txt")
    args = parser.parse_args(argv)
    settings = Settings.load(args.config)
    with tempfile.TemporaryDirectory() as folder:
        day = Morning(settings, args.config.resolve(), args.model, Path(folder), Report())
        day.every = args.every
        day.clean_start()
        began = time.time()
        with following(settings, day.customer) as logs:
            try:
                day.before()
                day.morning()
                wake_ups = day.wake_ups(began)
                decisions = list(in_order(logs, began, time.time, time.sleep, once=True))
            finally:
                day.tidy()
    save(args.out, _title(settings, args.model, args.every, wake_ups), wake_ups, decisions)
    print(f"\n{len(wake_ups)} runs of the agent, {time.time() - began:.0f} s, kept as {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
