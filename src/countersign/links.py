"""Capability links for the payer page.

Each customer gets one secret page link, handed over by the shop in person or
by message. Setting up a signing device additionally needs a one-time invite
code, so a link that leaks later cannot enroll a new device.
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
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

LINKS_FILE_NAME = "links.json"
TOKEN_BYTES = 32
INVITE_BYTES = 18
FILE_MODE = 0o600


class LinkError(Exception):
    """The link file is unreadable; callers must refuse rather than guess."""


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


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
        """One writer at a time, also across processes: the shop's command line and the page."""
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

    def new_invite(self, tenant: str) -> str:
        """Create a one-time code that allows enrolling one signing device."""
        code = secrets.token_urlsafe(INVITE_BYTES)
        self.page_token(tenant)
        with self._changing():
            doc = self._read()
            entry = doc[tenant]
            invites = [*entry.get("invites", []), _digest(code)]
            self._write({**doc, tenant: {**entry, "invites": invites}})
        return code

    def consume_invite(self, tenant: str, code: str) -> bool:
        """Use up an invite code; False if it is unknown or already used."""
        wanted = _digest(code)
        with self._changing():
            doc = self._read()
            entry = doc.get(tenant) or {}
            invites = list(entry.get("invites", []))
            matches = [item for item in invites if hmac.compare_digest(item, wanted)]
            if not matches:
                return False
            remaining = [item for item in invites if item != matches[0]]
            self._write({**doc, tenant: {**entry, "invites": remaining}})
            return True
