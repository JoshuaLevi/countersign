"""Small private JSON files: whole or not at all, readable by this user only."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

FILE_MODE = 0o600


class FileError(Exception):
    """A file could not be read or written safely."""


def read_json(path: Path) -> Any | None:
    """The document in ``path``, or ``None`` when there is no such file."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise FileError(f"cannot read {path.name}: {exc}") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise FileError(f"corrupt record {path.name}") from exc


def env_line(path: Path, wanted: str) -> str:
    """The value of one line NAME=... in a file with such lines."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise FileError(f"cannot read {path}: {exc}") from exc
    for line in lines:
        name, _, value = line.partition("=")
        if name.strip() == wanted and (found := value.strip().strip("\"'")):
            return found
    raise FileError(f"{path} has no line {wanted}=...")


def write_json(path: Path, doc: Any) -> None:
    """Write through a temp file so readers never see a half-written record."""
    temp_name = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, sort_keys=True)
        os.chmod(temp_name, FILE_MODE)
        os.replace(temp_name, path)
    except OSError as exc:
        if temp_name:
            Path(temp_name).unlink(missing_ok=True)
        raise FileError(f"cannot write {path.name}: {exc}") from exc


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """Hold a lock that other processes respect while ``path`` is read, changed and rewritten.

    The page service and the command line both change these files; without the
    lock a device removed in one process can be written back by the other.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, FILE_MODE)
    except OSError as exc:
        raise FileError(f"cannot lock {path.name}: {exc}") from exc
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock
