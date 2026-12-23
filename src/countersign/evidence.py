"""Did the paying customer sign for this charge? Or, elsewhere: did its owner sign for this request?

Two processes ask this, independently: the gateway interceptor before a route
opens, and the guard at the moment the card would be charged. Files on disk are
only where a signature is found; the signature itself is checked every time.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from countersign.config import Tenant
from countersign.routes import RouteGrant
from countersign.signing import PayerKey, SignatureError, verify_envelope
from countersign.statements import ChargeStatement, StatementError
from countersign.storage import PayerKeyStore, SignatureStore, StorageError
from countersign.verdicts import Refused

UNSIGNED = "not_signed"
NOT_SIGNED = "customer has not signed"


class Statement(Protocol):
    """What every signed statement says, whatever it is about."""

    @property
    def tenant(self) -> str: ...
    @property
    def sandbox(self) -> str: ...
    @property
    def chunk_id(self) -> str: ...
    @property
    def review_token(self) -> str: ...
    @property
    def route(self) -> RouteGrant: ...
    @property
    def expires_at(self) -> str: ...
    @property
    def about(self) -> str: ...
    def expired(self, now: datetime) -> bool: ...


@dataclass(frozen=True)
class RouteRequest:
    """A pending proposal that would open one route: to charge one payment, or for one request elsewhere."""

    tenant: Tenant
    sandbox: str
    chunk_id: str
    review_token: str
    rule: Mapping[str, Any]
    route: RouteGrant

    def covered_by(self, statement: Statement) -> bool:
        signed = (statement.sandbox, statement.chunk_id, statement.review_token, statement.route)
        return signed == (self.sandbox, self.chunk_id, self.review_token, self.route)


@dataclass(frozen=True)
class SignedYes[S: Statement]:
    """A checked signature: what was signed, and by which enrolled device."""

    statement: S
    key: PayerKey

    @property
    def device(self) -> str:
        if self.key.passkey is None:
            return self.key.label
        site = self.key.passkey.rp_id
        return f"{self.key.label} (passkey at {site}: fingerprint, face or PIN checked)"


@dataclass(frozen=True)
class Evidence[S: Statement]:
    keys: PayerKeyStore
    signatures: SignatureStore
    clock: Callable[[], datetime]
    read: Callable[[bytes], S]
    what: str  # a charge or a request, for the reasons

    def signed(self, tenant: Tenant, about: str) -> SignedYes[S]:
        """The valid signature for this payment or request; raises ``Refused`` without one."""
        try:
            envelope = self.signatures.get(about)
        except StorageError as exc:
            raise Refused("storage_error", f"signature record unreadable, refusing: {exc}") from exc
        if envelope is None:
            raise Refused(UNSIGNED, f"{NOT_SIGNED}: {tenant.title}, {about}")
        try:
            statement = self.read(envelope.statement)
        except StatementError as exc:
            raise Refused("bad_statement", f"signed statement is invalid: {exc}") from exc
        if (statement.tenant, statement.about) != (tenant.name, about):
            raise Refused(f"wrong_{self.what}", f"the signature on file is for another {self.what}")
        if statement.expired(self.clock()):
            raise Refused("expired", f"the signature expired at {statement.expires_at}")
        try:
            key = self.keys.find(tenant.name, envelope.key_id)
        except StorageError as exc:
            raise Refused("storage_error", f"device record unreadable, refusing: {exc}") from exc
        if key is None:
            raise Refused("unknown_key", f"signing key is not enrolled for {tenant.title}")
        try:
            verify_envelope(envelope, key)
        except SignatureError as exc:
            raise Refused("bad_signature", f"signature check failed: {exc}") from exc
        return SignedYes(statement, key)


def charge_evidence(
    keys: PayerKeyStore, signatures: SignatureStore, clock: Callable[[], datetime]
) -> Evidence[ChargeStatement]:
    """Signatures for charges on a card."""
    return Evidence(keys, signatures, clock, ChargeStatement.from_bytes, "charge")
