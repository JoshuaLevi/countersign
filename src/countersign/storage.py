"""File-backed stores shared by the payer page (writes) and the two checks (read).

Plain JSON files keep the evidence easy to inspect. Nothing here is trusted on
its own: every envelope is verified cryptographically when it is used, and a
file that cannot be read or parsed fails closed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from countersign.canonical import sha256_hex
from countersign.files import FILE_MODE, FileError, exclusive, read_json, write_json
from countersign.mandates import Mandate, MandateError
from countersign.signing import Envelope, PayerKey, SignatureError

SAFE_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")
# One error for every record that cannot be read or written safely.
StorageError = FileError


def _file_for(directory: Path, name: str) -> Path:
    # Names become file names, so they must not be able to leave the directory.
    if not isinstance(name, str) or not SAFE_NAME.match(name) or ".." in name:
        raise StorageError(f"unsafe record name {name!r}")
    return directory / f"{name}.json"


class PayerKeyStore:
    """Enrolled payer public keys, one file per tenant."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def keys(self, tenant: str) -> tuple[PayerKey, ...]:
        doc = read_json(_file_for(self._directory, tenant))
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
            write_json(_file_for(self._directory, tenant), doc)

    def remove(self, tenant: str, key_id: str) -> None:
        """Take a device off file; its signatures stop counting from now on."""
        with exclusive(_file_for(self._directory, tenant)):
            existing = self.keys(tenant)
            kept = [item for item in existing if item.key_id != key_id]
            if len(kept) == len(existing):
                raise StorageError("this key is not enrolled")
            doc = {"tenant": tenant, "keys": [item.to_dict() for item in kept]}
            write_json(_file_for(self._directory, tenant), doc)


class SignatureStore:
    """Signed envelopes, one file per payment."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def get(self, payment_id: str) -> Envelope | None:
        doc = read_json(_file_for(self._directory, payment_id))
        if doc is None:
            return None
        try:
            return Envelope.from_dict(doc)
        except SignatureError as exc:
            raise StorageError(f"corrupt signature file for {payment_id}") from exc

    def put(self, payment_id: str, envelope: Envelope) -> None:
        write_json(_file_for(self._directory, payment_id), envelope.to_dict())


class UsedStore:
    """Which signed statements let their request out, one empty file each. A yes works once."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _file(self, statement: bytes) -> Path:
        return self._directory / sha256_hex(statement)

    def used(self, statement: bytes) -> bool:
        try:
            return self._file(statement).exists()
        except OSError as exc:
            raise StorageError(f"cannot see which signatures were used: {exc}") from exc

    def use(self, statement: bytes) -> bool:
        """True for the first who asks and never again, also when two ask at the same moment."""
        problem = "cannot write down that a signature was used"
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(f"{problem}: {exc}") from exc
        try:
            os.close(os.open(self._file(statement), os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE))
        except FileExistsError:
            return False
        except OSError as exc:
            raise StorageError(f"{problem}: {exc}") from exc
        return True


@dataclass(frozen=True)
class Question:
    """What the owner asked about one bill, and what the agent had written on it by then."""

    chunk_id: str
    note: str
    text: str
    asked_at: str


class QuestionStore:
    """What owners asked, one file per payment, oldest first."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def questions(self, payment_id: str) -> tuple[Question, ...]:
        doc = read_json(_file_for(self._directory, payment_id))
        if doc is None:
            return ()
        try:
            return tuple(Question(**item) for item in doc["questions"])
        except (KeyError, TypeError) as exc:
            raise StorageError(f"corrupt questions about {payment_id}") from exc

    def add(self, payment_id: str, question: Question) -> None:
        file = _file_for(self._directory, payment_id)
        with exclusive(file):
            asked = [*self.questions(payment_id), question]
            write_json(file, {"questions": [asdict(item) for item in asked]})


@dataclass(frozen=True)
class Refusal:
    """A bill the owner said no to.

    ``customer`` (at Stripe) and ``visit`` are empty when Stripe could not be read at that moment.
    """

    payment_id: str
    customer: str
    visit: str
    at: str


class RefusalStore:
    """What owners said no to, one file per customer, oldest first."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def of(self, tenant: str) -> tuple[Refusal, ...]:
        doc = read_json(_file_for(self._directory, tenant))
        if doc is None:
            return ()
        try:
            return tuple(Refusal(**item) for item in doc["refusals"])
        except (KeyError, TypeError) as exc:
            raise StorageError(f"corrupt refusals of {tenant}") from exc

    def add(self, tenant: str, refusal: Refusal) -> None:
        """Remember a no. Saying it again never loses what was known the first time."""
        file = _file_for(self._directory, tenant)
        with exclusive(file):
            before = self.of(tenant)
            known = next((no for no in before if no.payment_id == refusal.payment_id), refusal)
            others = [no for no in before if no.payment_id != refusal.payment_id]
            latest = replace(refusal, customer=refusal.customer or known.customer, visit=refusal.visit or known.visit)
            write_json(file, {"refusals": [asdict(no) for no in (*others, latest)]})


class SeenStore:
    """The charges that are no news to the owner, one file per customer."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def of(self, tenant: str) -> frozenset[str] | None:
        """``None`` as long as nobody looked at this customer's card."""
        doc = read_json(_file_for(self._directory, tenant))
        if doc is None:
            return None
        try:
            return frozenset(str(payment_id) for payment_id in doc["payment_ids"])
        except (KeyError, TypeError) as exc:
            raise StorageError(f"corrupt list of charges seen for {tenant}") from exc

    def add(self, tenant: str, payment_ids: Iterable[str]) -> None:
        file = _file_for(self._directory, tenant)
        with exclusive(file):
            write_json(file, {"payment_ids": sorted((self.of(tenant) or frozenset()).union(payment_ids))})


@dataclass(frozen=True)
class SignedMandate:
    mandate: Mandate
    envelope: Envelope


class MandateStore:
    """Per customer: a mandate drafted for them to read, and the signed one in force."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _doc(self, tenant: str) -> dict[str, Any]:
        doc = read_json(_file_for(self._directory, tenant))
        if doc is None:
            return {"tenant": tenant, "draft": None, "signed": None, "withdrawn": []}
        if not isinstance(doc, dict) or doc.get("tenant") != tenant:
            raise StorageError(f"corrupt mandate file for {tenant}")
        return doc

    def _save(self, tenant: str, **changes: Any) -> None:
        """One change at a time: the page and the command line both write this file."""
        file = _file_for(self._directory, tenant)
        with exclusive(file):
            write_json(file, {**self._doc(tenant), **changes})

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
        file = _file_for(self._directory, tenant)
        with exclusive(file):
            current = self.signed(tenant)
            if current is None:
                return None
            doc = self._doc(tenant)
            withdrawn = [*doc.get("withdrawn", []), current.mandate.mandate_id]
            write_json(file, {**doc, "signed": None, "withdrawn": withdrawn})
        return current.mandate.mandate_id
