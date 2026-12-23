"""What happens around one card, as it happens: OpenShell's own log next to ours, in plain words.

OpenShell writes down what a sandbox tries and what its policy says. The
interceptor, the guard and the customer page each keep a log of their own.
This puts them in one line of time, and leaves out what goes on all day:
reading, listing, and the comings and goings of processes.
"""

from __future__ import annotations

import json
import re
import textwrap
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from countersign.audit import AuditError

AGENT, OWNER, OPENSHELL, GUARD, INTERCEPTOR = "agent", "owner", "OpenShell", "guard", "interceptor"
OPENCLAW = "OpenClaw"
APPROVALS = frozenset({"ApproveDraftChunk", "ApproveAllDraftChunks"})
READING = frozenset({"read", "list", "open"})
SETTLE_SECONDS, LOOK_SECONDS = 1.0, 0.25  # a log can be a moment late
LINE = re.compile(r"^\[(\d+\.\d+)\] \[\w+\s*\] \[OCSF\s*\] \[ocsf\] (\S+) \[\w+\s*\] (.*)$")
WRITTEN = re.compile(r"^\[(\d+\.\d+)\] ")
REQUEST = re.compile(r"^(ALLOWED|DENIED) ([A-Z]+) https?://[^/\s]+(/\S*)")
BY_THE_GUARD, NO_ANSWER = "engine:middleware]", "[failed:true "
CONNECTION = re.compile(r"^DENIED \S+ -> (\S+)")
ROUTE = re.compile(r"\[([A-Z]+) (/\S+)\]")
PAYMENT = re.compile(r"\bpi_\w*(\w{6})\b")
CHUNK = re.compile(r"\bchunk:(\S+)")
NEVER_USED = {"void": "its bill is gone", "expired": "nobody used it in time"}
NOT_ASKED = {"nobody": ": a charge that nobody approved", "standing": ": a charge inside the limits"}
SMALL_WINDOW = 80  # columns
GREEN, RED, PLAIN = "\x1b[32m", "\x1b[31m", "\x1b[0m"


@dataclass(frozen=True)
class Event:
    at: float  # seconds since 1970
    who: str
    what: str
    allowed: bool | None = None  # None: nothing was decided here
    once: str = field(default="", compare=False)  # events with the same mark are one event, reported again


def _short(path: str) -> str:
    return PAYMENT.sub(r"pi_…\1", path)


def _request(text: str) -> tuple[str, str, bool | None] | None:
    request = REQUEST.match(text)
    if request is None:
        return None
    verdict, method, path = request.groups()
    said, allowed = f"{verdict} {method} {_short(path)}", verdict == "ALLOWED"
    if BY_THE_GUARD in text:  # what it decided is in its own log, with the reason
        return (OPENSHELL, f"{said}: the guard does not answer", False) if NO_ANSWER in text else None
    return None if allowed and method == "GET" else (OPENSHELL, said, allowed)


def _said_by_openshell(kind: str, text: str) -> tuple[str, str, bool | None] | None:
    if kind.startswith("HTTP:"):
        return _request(text)
    if kind == "NET:OPEN" and (connection := CONNECTION.match(text)):
        return OPENSHELL, f"DENIED connection to {connection[1]}", False
    if kind in ("CONFIG:PROPOSED", "CONFIG:APPROVED") and (route := ROUTE.search(text)):
        path = f"{route[1]} {_short(route[2])}"
        asked = kind == "CONFIG:PROPOSED"
        return (AGENT, f"asks for one route: {path}", None) if asked else (OPENSHELL, f"opens {path}", True)
    return None


def written_at(line: str) -> float:
    """When this line of ``openshell logs`` was written; 0 when it does not say."""
    match = WRITTEN.match(line)
    return float(match[1]) if match else 0.0


def from_openshell(line: str) -> Event | None:
    """One line of ``openshell logs``; ``None`` when it is not about this."""
    match = LINE.match(line)
    said = _said_by_openshell(match[2], match[3]) if match else None
    if match is None or said is None:
        return None
    chunk = CHUNK.search(match[3])  # OpenShell logs an approval each time the agent looks
    return Event(float(match[1]), *said, once=f"{match[2]} {chunk[1]}" if chunk else "")


def _decided(record: Mapping[str, Any], sandboxes: Sequence[str]) -> tuple[str, str, bool | None] | None:
    sandbox, allowed = (record.get("operation") or {}).get("sandbox"), bool(record.get("allowed"))
    if sandbox and sandbox not in sandboxes:
        return None
    if allowed and record.get("method") not in APPROVALS:
        return None
    return INTERCEPTOR, str(record.get("reason")), allowed


def _closed(record: Mapping[str, Any]) -> str:
    """After a charge the reader has just seen which route. The other two come out of nowhere, so they say it."""
    outcome = str(record.get("outcome"))
    if outcome not in NEVER_USED:
        return f"closes the route again ({outcome})"
    which = f"for {_short(str(record['payment_id']))}" if "payment_id" in record else "again"
    return f"closes the route {which}: {NEVER_USED[outcome]}"


def _told(kind: Any, record: Mapping[str, Any]) -> tuple[str, str, bool | None] | None:
    if kind == "request":
        allowed = bool(record.get("allowed"))
        return None if allowed and record.get("kind") in READING else (GUARD, str(record.get("reason")), allowed)
    return {
        "signature": (OWNER, "signs on their own phone", True),
        "question": (OWNER, f"asks: {record.get('question')}", None),
        "rejection": (OWNER, f"says no: {record.get('reason')}", False),
        "request_signature": (OWNER, f"signs: {record.get('says')}", True),
        "request_rejection": (OWNER, f"says no to: {record.get('says')} ({record.get('reason')})", False),
        "mandate_signed": (OWNER, "signs limits for small repairs", True),
        "mandate_withdrawn": (OWNER, "ends the limits for small repairs", None),
        "route_closed": (OPENSHELL, _closed(record), None),
        "owner_told": (
            OPENCLAW, f"tells the owner on {record.get('channel')}{NOT_ASKED.get(str(record.get('about')), '')}", None,
        ),
    }.get(str(kind))


def from_ledger(entry: Mapping[str, Any], tenant: str, sandboxes: Sequence[str]) -> Event | None:
    """One entry of our own logs; ``None`` for another customer and for what goes on all day."""
    record = entry.get("record")
    if not isinstance(record, Mapping):
        return None
    try:
        at = datetime.fromisoformat(str(entry.get("ts"))).timestamp()
    except ValueError:
        return None
    if entry.get("kind") == "decision":
        said = _decided(record, sandboxes)
    else:
        said = _told(entry.get("kind"), record) if record.get("tenant") == tenant else None
    return Event(at, *said) if said else None


class Follower:
    """The entries that were added to a log since the last look."""

    def __init__(self, path: Path) -> None:
        self._path, self._read = path, 0

    def new(self) -> list[dict[str, Any]]:
        try:
            with self._path.open("rb") as handle:
                handle.seek(self._read)
                added = handle.read()
        except FileNotFoundError:
            return []
        whole = added[: added.rfind(b"\n") + 1]  # half a line is still being written
        self._read += len(whole)
        try:
            return [json.loads(line) for line in whole.splitlines()]
        except ValueError as exc:
            raise AuditError(f"{self._path.name} has a line that is not an entry") from exc


def in_order(
    sources: Sequence[Callable[[], Sequence[Event]]],
    start: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    *,
    once: bool = False,
) -> Iterator[Event]:
    """What the sources report from ``start`` on, by the time it happened."""
    waiting: list[Event] = []
    seen: set[str] = set()

    def is_new(event: Event) -> bool:
        if event.once in seen:
            return False
        if event.once:
            seen.add(event.once)
        return event.at >= start

    while True:
        found = [event for source in sources for event in source() if is_new(event)]
        waiting = sorted([*waiting, *found], key=lambda event: event.at)
        if once:
            yield from waiting
            return
        ready = [event for event in waiting if event.at <= clock() - SETTLE_SECONDS]
        yield from ready
        waiting = waiting[len(ready) :]
        sleep(LOOK_SECONDS)


def printed(event: Event, *, color: bool, width: int) -> str:
    """The event for a terminal: time, yes or no, who, and what. In a small window the words go underneath."""
    mark = {True: "yes", False: "no", None: ""}[event.allowed]
    head = f"{datetime.fromtimestamp(event.at):%H:%M:%S}  {mark:<3}  {event.who:<11}"
    small = width < SMALL_WINDOW
    indent = "  " if small else " " * (len(head) + 2)
    room = max(width - len(indent), 20)
    lines = textwrap.wrap(event.what, room, break_long_words=not small, break_on_hyphens=False) or [""]
    if color and event.allowed is not None:
        tint = GREEN if event.allowed else RED
        head = head.replace(f"{mark:<3}", f"{tint}{mark:<3}{PLAIN}", 1)
        lines = [f"{tint}{line}{PLAIN}" for line in lines]
    return (f"{head.rstrip()}\n{indent}" if small else f"{head}  ") + f"\n{indent}".join(lines)
