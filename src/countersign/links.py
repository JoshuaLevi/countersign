"""Capability links for the payer page.

Each customer gets one secret page link, handed over in person or by message.
Setting up a signing device takes a one-time invite as well, in two halves: a code
that is part of the set-up link, and six digits that the owner hears from whoever
runs the gateway. So a link that leaks later cannot set up a device, and neither
can the person who passes the set-up link on.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LINKS_FILE_NAME = "links.json"
TOKEN_BYTES = 32
INVITE_BYTES = 18
DIGITS, MOST_MISSES = 6, 5
FILE_MODE = 0o600


class LinkError(Exception):
    """The link file is unreadable; callers must refuse rather than guess."""


class InviteRefused(Exception):
    """This device is not set up. The message is safe to show to whoever holds it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Invite:
    """One device may be set up. The code goes in the link; the digits reach the owner another way."""

    code: str
    digits: str


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _with_digits(code: str, digits: str) -> str:
    """The digits are only kept mixed with the code, or the file would give them away in a million guesses."""
    return _digest(f"{code}:{''.join(digits.split())}")


def _is(found: Any, wanted: str) -> bool:
    return hmac.compare_digest(str(found), wanted)


class LinkStore:
    """Page tokens and unused invite codes (stored as hashes), in one private file."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise LinkError(f"cannot read {self._path}: {exc}") from exc
        if not isinstance(doc, dict):
            raise LinkError(f"{self._path} is not a JSON object")
        return doc

    def _write(self, doc: dict[str, dict[str, Any]]) -> None:
        try:
            descriptor, temporary = tempfile.mkstemp(dir=self._path.parent, prefix=".links-", suffix=".tmp")
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:  # mkstemp creates it private
                json.dump(doc, handle, indent=2, sort_keys=True)
            os.replace(temporary, self._path)
        except OSError as exc:
            raise LinkError(f"cannot write {self._path}: {exc}") from exc

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """One writer at a time, also across processes: the command line and the page."""
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                lock = self._path.with_name(self._path.name + ".lock")
                descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, FILE_MODE)
            except OSError as exc:
                raise LinkError(f"cannot lock {self._path}: {exc}") from exc
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                os.close(descriptor)  # closing releases the lock

    def page_token(self, tenant: str) -> str:
        """The customer's page token, created on first use."""
        with self._changing():
            doc = self._read()
            entry = doc.get(tenant) or {}
            if not entry.get("page_token"):
                entry = {**entry, "page_token": secrets.token_urlsafe(TOKEN_BYTES), "invites": []}
                self._write({**doc, tenant: entry})
            return str(entry["page_token"])

    def tenant_for(self, token: str) -> str | None:
        """Which customer a page token belongs to; compared in constant time."""
        found = None
        for tenant, entry in self._read().items():
            known = str(entry.get("page_token") or "")
            if known and hmac.compare_digest(known.encode(), token.encode()):
                found = tenant
        return found

    def new_invite(self, tenant: str) -> Invite:
        """Allow setting up one signing device, once."""
        invite = Invite(secrets.token_urlsafe(INVITE_BYTES), f"{secrets.randbelow(10**DIGITS):0{DIGITS}}")
        kept = {"code": _digest(invite.code), "digits": _with_digits(invite.code, invite.digits), "misses": 0}
        self.page_token(tenant)
        with self._changing():
            doc = self._read()
            self._write({**doc, tenant: {**doc[tenant], "invites": [*doc[tenant].get("invites", []), kept]}})
        return invite

    def consume_invite(self, tenant: str, code: str, digits: str) -> None:
        """Use up an invite, or raise ``InviteRefused``. Wrong digits count, and too many of them end it."""
        with self._changing():
            doc = self._read()
            entry = doc.get(tenant) or {}
            invites = [item for item in entry.get("invites", []) if isinstance(item, Mapping)]
            mine = next((item for item in invites if _is(item.get("code"), _digest(code))), None)
            if mine is None:
                raise InviteRefused("invite_required", "this set-up link was already used or is not valid")
            right = _is(mine.get("digits"), _with_digits(code, digits))
            misses = mine["misses"] + 1 if isinstance(mine.get("misses"), int) else MOST_MISSES
            still_open = [{**mine, "misses": misses}] if not right and misses < MOST_MISSES else []
            others = [item for item in invites if item is not mine]
            self._write({**doc, tenant: {**entry, "invites": [*others, *still_open]}})
        if right:
            return
        if not still_open:
            raise InviteRefused("invite_spent", "too many wrong digits, so this set-up link no longer works; ask for a new one")
        left = MOST_MISSES - misses
        raise InviteRefused("wrong_digits", f"those are not the six digits; {left} {'tries' if left > 1 else 'try'} left")
