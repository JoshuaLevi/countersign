"""Re-check every customer signature using only what the evidence log holds.

The log records a device's public key when it is enrolled and the signed bytes
with each signature, so anyone given the file can repeat the check the gateway
made, without the shop's key store and without trusting the shop's word.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.mandates import Mandate, MandateError
from countersign.passkeys import binding_for_origin
from countersign.signing import (
    SCHEME_P256,
    Envelope,
    PayerKey,
    SignatureError,
    payer_key_from_jwk,
    verify_envelope,
)
from countersign.statements import OrderStatement, StatementError

VERIFIED = "verified"
UNKNOWN_KEY = "unknown_key"
FAILED = "failed"

ENROLLMENT = "enrollment"
DEVICE_REMOVED = "device_removed"
ORDER_SIGNATURE = "signature"
MANDATE_SIGNATURE = "mandate_signed"
KIND_PASSKEY = "passkey"

FROM_LOG = "public key from the log"
ON_FILE = "key on file"
ON_FILE_UNLOGGED = "key on file, enrolment not in this log"

Device = tuple[str, str]  # (customer, key id)


class AuditError(Exception):
    """The evidence log cannot be read."""


@dataclass(frozen=True)
class SignatureCheck:
    """What re-checking one logged signature found."""

    seq: int
    kind: str
    tenant: str
    subject: str  # the order's fingerprint, or the standing permission's id
    outcome: str
    detail: str


def read_entries(path: Path) -> tuple[dict[str, Any], ...]:
    """The entries of one ledger file, in the order they were written."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        entries = tuple(json.loads(line) for line in lines if line.strip())
    except (OSError, ValueError) as exc:
        raise AuditError(f"cannot read {path.name}: {exc}") from exc
    if not all(isinstance(entry, dict) for entry in entries):
        raise AuditError(f"{path.name} has a line that is not an entry")
    return entries


def _logged_key(record: Mapping[str, Any]) -> PayerKey | None:
    """The key an enrolment entry introduces, if it carries one that matches its id."""
    public = record.get("public_key")
    if not isinstance(public, Mapping):
        return None  # enrolled before public keys were logged
    try:
        binding = None
        if record.get("kind") == KIND_PASSKEY:
            binding = binding_for_origin(record.get("origin"), credential_id=record.get("credential_id"))
        key = payer_key_from_jwk(public, label=str(record.get("label", "")), enrolled_at="", passkey=binding)
    except (SignatureError, ValueError):
        return None
    return key if key.key_id == record.get("key_id") else None


def _device(record: Mapping[str, Any]) -> Device:
    return str(record.get("tenant", "")), str(record.get("key_id", ""))


def _subject(kind: str, record: Mapping[str, Any]) -> str:
    field = "order_digest" if kind == ORDER_SIGNATURE else "mandate_id"
    return str(record.get(field, ""))


def _matches_record(kind: str, record: Mapping[str, Any], statement: bytes) -> str | None:
    """Why the signed bytes are not what the entry says they are, if so."""
    tenant = record.get("tenant")
    if kind == ORDER_SIGNATURE:
        order = OrderStatement.from_bytes(statement)
        if order.tenant != tenant:
            return "the signed statement belongs to another customer"
        if order.route.order_digest != record.get("order_digest") or order.chunk_id != record.get("chunk_id"):
            return "the signed statement is for another order than this entry names"
        return None
    mandate = Mandate.from_bytes(statement)
    if mandate.tenant != tenant:
        return "the signed statement belongs to another customer"
    if mandate.mandate_id != record.get("mandate_id"):
        return "the signed statement is another standing permission than this entry names"
    return None


def _verdict(kind: str, record: Mapping[str, Any], key: PayerKey) -> str | None:
    """Why this logged signature does not hold up, or None when it does."""
    try:
        # Entries written before passkeys existed name no scheme; there was only one.
        envelope = Envelope.from_dict({"scheme": SCHEME_P256, **record})
        verify_envelope(envelope, key)
        return _matches_record(kind, record, envelope.statement)
    except (SignatureError, StatementError, MandateError, ValueError, KeyError, TypeError) as exc:
        return str(exc) or type(exc).__name__


@dataclass(frozen=True)
class _Known:
    """What the log has said about devices up to one entry."""

    enrolled: Mapping[Device, PayerKey | None]  # None: enrolled before public keys were logged
    removed: frozenset[Device]
    ever_enrolled: frozenset[Device]  # anywhere in the log, also later
    on_file: Mapping[str, tuple[PayerKey, ...]]

    def key_for(self, device: Device) -> tuple[PayerKey | None, str]:
        """The key to check this device's signature with, and where it came from."""
        logged = self.enrolled.get(device)
        if logged is not None:
            return logged, FROM_LOG
        tenant, key_id = device
        held = next((key for key in self.on_file.get(tenant, ()) if key.key_id == key_id), None)
        return held, ON_FILE if device in self.enrolled else ON_FILE_UNLOGGED


def _check(entry: Mapping[str, Any], known: _Known) -> SignatureCheck:
    kind, record = str(entry["kind"]), entry["record"]
    device = _device(record)
    tenant = device[0]

    def found(outcome: str, detail: str) -> SignatureCheck:
        return SignatureCheck(int(entry.get("seq", 0)), kind, tenant, _subject(kind, record), outcome, detail)

    if device in known.removed:
        return found(FAILED, "signed after this device was removed")
    if device not in known.enrolled and device in known.ever_enrolled:
        return found(FAILED, "signed before this device was enrolled")
    key, source = known.key_for(device)
    if key is None:
        return found(UNKNOWN_KEY, "no public key for this device in the log or on file")
    problem = _verdict(kind, record, key)
    return found(FAILED, problem) if problem else found(VERIFIED, source)


def recheck(
    entries: Iterable[Mapping[str, Any]],
    on_file: Mapping[str, tuple[PayerKey, ...]] | None = None,
) -> tuple[SignatureCheck, ...]:
    """Verify each logged signature against the key its customer had enrolled at that point.

    ``on_file`` (customer -> keys the shop holds now) is a fallback for devices
    whose enrolment entry carries no public key, or is not in this log at all.
    """
    log = tuple(entry for entry in entries if isinstance(entry.get("record"), Mapping))
    ever_enrolled = frozenset(_device(entry["record"]) for entry in log if entry.get("kind") == ENROLLMENT)
    enrolled: dict[Device, PayerKey | None] = {}
    removed: frozenset[Device] = frozenset()
    checks: list[SignatureCheck] = []
    for entry in log:
        kind, record = entry.get("kind"), entry["record"]
        device = _device(record)
        if kind == ENROLLMENT:
            removed = removed - {device}
            enrolled = {**enrolled, device: _logged_key(record)}
        elif kind == DEVICE_REMOVED:
            removed = removed | {device}
            enrolled = {known: key for known, key in enrolled.items() if known != device}
        elif kind in (ORDER_SIGNATURE, MANDATE_SIGNATURE):
            checks.append(_check(entry, _Known(enrolled, removed, ever_enrolled, on_file or {})))
    return tuple(checks)
