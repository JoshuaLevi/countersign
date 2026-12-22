"""Append-only evidence log.

Every decision the interceptor takes and every signature the payer gives is
written as one JSON line. Each line carries the hash of the previous one, so a
removed or edited line breaks the chain and ``verify`` reports where.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from countersign.canonical import digest_of
from countersign.files import FILE_MODE

GENESIS_HASH = "0" * 64
TAIL_BYTES = 64 * 1024
_CHAINED_FIELDS = ("seq", "ts", "kind", "record", "prev")


class LedgerError(Exception):
    """The ledger file could not be written."""


def ledger_safe(value: Any) -> Any:
    """Make a value canonical-JSON safe (protobuf Struct numbers are floats)."""
    if isinstance(value, float):
        return int(value) if value.is_integer() else str(value)
    if isinstance(value, Mapping):
        return {str(key): ledger_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [ledger_safe(item) for item in value]
    if value is None or isinstance(value, (bool, int, str)):
        return value
    return str(value)


def _entry_hash(entry: Mapping[str, Any]) -> str:
    return digest_of({name: entry[name] for name in _CHAINED_FIELDS})


@dataclass(frozen=True)
class LedgerCheck:
    ok: bool
    entries: int
    message: str


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _private(path: str, flags: int) -> int:
    """Opens a file that only this user can read, also when it does not exist yet."""
    descriptor = os.open(path, flags, FILE_MODE)
    os.fchmod(descriptor, FILE_MODE)
    return descriptor


def _last_entry(handle: BinaryIO) -> tuple[int, str]:
    """Sequence number and hash of the last line in an open ledger file."""
    size = handle.seek(0, os.SEEK_END)
    offset = max(0, size - TAIL_BYTES)
    handle.seek(offset)
    lines = handle.read().splitlines()
    if offset > 0:
        # The first line of a partial read may be cut off; never trust it.
        lines = lines[1:]
        if not any(line.strip() for line in lines):
            handle.seek(0)
            lines = handle.read().splitlines()
    for line in reversed(lines):
        if line.strip():
            try:
                last = json.loads(line)
                return int(last["seq"]), str(last["hash"])
            except (ValueError, KeyError, TypeError) as exc:
                raise LedgerError("ledger ends in a corrupt line") from exc
    return 0, GENESIS_HASH


def recent_entries(path: Path, most_bytes: int = TAIL_BYTES) -> tuple[dict[str, Any], ...]:
    """The end of a ledger that another process writes, oldest entry first.

    For keeping an eye on it, not for proof: nothing is verified, and lines that are cut off are skipped.
    """
    try:
        with path.open("rb") as handle:
            offset = max(0, handle.seek(0, os.SEEK_END) - most_bytes)
            handle.seek(offset)
            lines = handle.read().splitlines()[1 if offset else 0 :]
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise LedgerError(f"cannot read ledger {path}: {exc}") from exc
    return tuple(entry for line in lines if (entry := _entry(line)) is not None)


def _entry(line: bytes) -> dict[str, Any] | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) and isinstance(entry.get("record"), dict) else None


class Ledger:
    """One hash-chained JSONL file.

    Several processes write the same ledger (the payer page and the command
    line both record signatures), so nothing about the chain is remembered in
    memory: each append takes an exclusive file lock, reads the last line and
    continues from there.
    """

    def __init__(self, path: Path, clock: Callable[[], datetime] = _utc_now) -> None:
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._check_readable()

    def _check_readable(self) -> None:
        """Fail at start-up, not at the first decision, when the ledger is damaged."""
        try:
            with self._path.open("rb") as handle:
                _last_entry(handle)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise LedgerError(f"cannot read ledger {self._path}: {exc}") from exc

    def append(self, kind: str, record: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._path, "ab+", opener=_private) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        return self._append_locked(handle, kind, record)
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                raise LedgerError(f"cannot write ledger {self._path}: {exc}") from exc

    def _append_locked(self, handle: BinaryIO, kind: str, record: Mapping[str, Any]) -> dict[str, Any]:
        seq, last_hash = _last_entry(handle)
        entry: dict[str, Any] = {
            "seq": seq + 1,
            "ts": self._clock().astimezone(UTC).isoformat(timespec="milliseconds"),
            "kind": kind,
            "record": ledger_safe(record),
            "prev": last_hash,
        }
        entry["hash"] = _entry_hash(entry)
        handle.write((json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
        handle.flush()
        return entry


def _hash_if_intact(line: str, number: int, previous: str) -> str | None:
    """Return the entry's hash when the line continues the chain, else ``None``."""
    try:
        entry = json.loads(line)
        fits = entry["seq"] == number and entry["prev"] == previous
        return entry["hash"] if fits and entry["hash"] == _entry_hash(entry) else None
    except (ValueError, KeyError, TypeError):
        return None


def verify(path: Path) -> LedgerCheck:
    """Recompute the chain; report the first line that does not fit."""
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as exc:
        return LedgerCheck(False, 0, f"cannot read ledger: {exc}")
    previous = GENESIS_HASH
    for number, line in enumerate(lines, start=1):
        current = _hash_if_intact(line, number, previous)
        if current is None:
            return LedgerCheck(False, number - 1, f"chain broken at line {number}")
        previous = current
    return LedgerCheck(True, len(lines), "chain intact")
