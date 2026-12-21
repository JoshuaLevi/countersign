"""File-backed stores shared by the payer page (writes) and the interceptor (reads).

Plain JSON files keep the evidence easy to inspect. Nothing here is trusted on
its own: every envelope is verified cryptographically when it is used, and a
file that cannot be read or parsed fails closed.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.mandates import Mandate, MandateError
from countersign.signing import Envelope, PayerKey, SignatureError

SAFE_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")
FILE_MODE = 0o600


class StorageError(Exception):
    """A store could not read or write a record safely."""


def _file_for(directory: Path, name: str) -> Path:
    # Names become file names, so they must not be able to leave the directory.
    if not isinstance(name, str) or not SAFE_NAME.match(name) or ".." in name:
        raise StorageError(f"unsafe record name {name!r}")
    return directory / f"{name}.json"


def _read_json(path: Path) -> Any | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StorageError(f"cannot read {path.name}: {exc}") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise StorageError(f"corrupt record {path.name}") from exc


def _write_json(path: Path, doc: Any) -> None:
    """Write through a temp file so readers never see a half-written record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, sort_keys=True)
        os.chmod(temp_name, FILE_MODE)
        os.replace(temp_name, path)
    except OSError as exc:
        Path(temp_name).unlink(missing_ok=True)
        raise StorageError(f"cannot write {path.name}: {exc}") from exc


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
        raise StorageError(f"cannot lock {path.name}: {exc}") from exc
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


class PayerKeyStore:
    """Enrolled payer public keys, one file per tenant."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def keys(self, tenant: str) -> tuple[PayerKey, ...]:
        doc = _read_json(_file_for(self._directory, tenant))
        if doc is None:
            return ()
        try:
            return tuple(PayerKey.from_dict(item) for item in doc["keys"])
        except (KeyError, TypeError, SignatureError) as exc:
            raise StorageError(f"corrupt payer key file for {tenant}") from exc

    def find(self, tenant: str, key_id: str) -> PayerKey | None:
        return next((key for key in self.keys(tenant) if key.key_id == key_id), None)

    def enroll(self, tenant: str, key: PayerKey) -> None:
        with exclusive(_file_for(self._directory, tenant)):
            existing = self.keys(tenant)
            if any(item.key_id == key.key_id for item in existing):
                raise StorageError("this key is already enrolled")
            doc = {"tenant": tenant, "keys": [item.to_dict() for item in (*existing, key)]}
            _write_json(_file_for(self._directory, tenant), doc)

    def remove(self, tenant: str, key_id: str) -> None:
        """Take a device off file; its signatures stop counting from now on."""
        with exclusive(_file_for(self._directory, tenant)):
            existing = self.keys(tenant)
            kept = [item for item in existing if item.key_id != key_id]
            if len(kept) == len(existing):
                raise StorageError("this key is not enrolled")
            doc = {"tenant": tenant, "keys": [item.to_dict() for item in kept]}
            _write_json(_file_for(self._directory, tenant), doc)


class SignatureStore:
    """Signed envelopes, one file per OpenShell proposal chunk."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def get(self, chunk_id: str) -> Envelope | None:
        doc = _read_json(_file_for(self._directory, chunk_id))
        if doc is None:
            return None
        try:
            return Envelope.from_dict(doc)
        except SignatureError as exc:
            raise StorageError(f"corrupt signature file for {chunk_id}") from exc

    def put(self, chunk_id: str, envelope: Envelope) -> None:
        _write_json(_file_for(self._directory, chunk_id), envelope.to_dict())


@dataclass(frozen=True)
class SignedMandate:
    mandate: Mandate
    envelope: Envelope


class MandateStore:
    """Per customer: a mandate drafted for them to read, and the signed one in force."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _doc(self, tenant: str) -> dict[str, Any]:
        doc = _read_json(_file_for(self._directory, tenant))
        if doc is None:
            return {"tenant": tenant, "draft": None, "signed": None, "withdrawn": []}
        if not isinstance(doc, dict) or doc.get("tenant") != tenant:
            raise StorageError(f"corrupt mandate file for {tenant}")
        return doc

    def _save(self, tenant: str, **changes: Any) -> None:
        _write_json(_file_for(self._directory, tenant), {**self._doc(tenant), **changes})

    def draft(self, tenant: str) -> Mandate | None:
        raw = self._doc(tenant).get("draft")
        if raw is None:
            return None
        try:
            return Mandate.from_dict(raw)
        except MandateError as exc:
            raise StorageError(f"corrupt mandate draft for {tenant}") from exc

    def save_draft(self, mandate: Mandate) -> None:
        self._save(mandate.tenant, draft=mandate.to_dict())

    def discard_draft(self, tenant: str) -> None:
        self._save(tenant, draft=None)

    def signed(self, tenant: str) -> SignedMandate | None:
        raw = self._doc(tenant).get("signed")
        if raw is None:
            return None
        try:
            envelope = Envelope.from_dict(raw)
            return SignedMandate(Mandate.from_bytes(envelope.statement), envelope)
        except (SignatureError, MandateError) as exc:
            raise StorageError(f"corrupt signed mandate for {tenant}") from exc

    def put_signed(self, tenant: str, envelope: Envelope) -> None:
        """Put a signed mandate in force; the draft it came from is done."""
        self._save(tenant, signed=envelope.to_dict(), draft=None)

    def withdraw(self, tenant: str) -> str | None:
        """Take the signed mandate out of force; returns its id."""
        current = self.signed(tenant)
        if current is None:
            return None
        doc = self._doc(tenant)
        withdrawn = [*doc.get("withdrawn", []), current.mandate.mandate_id]
        self._save(tenant, signed=None, withdrawn=withdrawn)
        return current.mandate.mandate_id
