"""Did the paying customer sign for this charge?

Two processes ask this, independently: the gateway interceptor before a route
opens, and the guard at the moment the card would be charged. Files on disk are
only where a signature is found; the signature itself is checked every time.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from countersign.config import Tenant
from countersign.routes import RouteGrant
from countersign.signing import PayerKey, SignatureError, verify_envelope
from countersign.statements import ChargeStatement, StatementError
from countersign.storage import PayerKeyStore, SignatureStore, StorageError
from countersign.verdicts import Refused

UNSIGNED = "not_signed"
NOT_SIGNED = "customer has not signed"


@dataclass(frozen=True)
class ChargeRequest:
    """A pending proposal that would open the route to charge one payment."""

    tenant: Tenant
    sandbox: str
    chunk_id: str
    review_token: str
    rule: Mapping[str, Any]
    route: RouteGrant

    def covered_by(self, statement: ChargeStatement) -> bool:
        signed = (statement.sandbox, statement.chunk_id, statement.review_token, statement.route)
        return signed == (self.sandbox, self.chunk_id, self.review_token, self.route)


@dataclass(frozen=True)
class SignedYes:
    """A checked signature: what was signed, and by which enrolled device."""

    statement: ChargeStatement
    key: PayerKey

    @property
    def device(self) -> str:
        if self.key.passkey is None:
            return self.key.label
        site = self.key.passkey.rp_id
        return f"{self.key.label} (passkey at {site}: fingerprint, face or PIN checked)"


@dataclass(frozen=True)
class Evidence:
    keys: PayerKeyStore
    signatures: SignatureStore
    clock: Callable[[], datetime]

    def signed(self, tenant: Tenant, payment_id: str) -> SignedYes:
        """The customer's valid signature for this payment; raises ``Refused`` without one."""
        try:
            envelope = self.signatures.get(payment_id)
        except StorageError as exc:
            raise Refused("storage_error", f"signature record unreadable, refusing: {exc}") from exc
        if envelope is None:
            raise Refused(UNSIGNED, f"{NOT_SIGNED}: {tenant.title}, {payment_id}")
        try:
            statement = ChargeStatement.from_bytes(envelope.statement)
        except StatementError as exc:
            raise Refused("bad_statement", f"signed statement is invalid: {exc}") from exc
        if (statement.tenant, statement.charge.payment_id) != (tenant.name, payment_id):
            raise Refused("wrong_charge", "the signature on file is for another charge")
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
