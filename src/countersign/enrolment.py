"""The devices a customer signs with.

A device is put on file once, in the same step as the card. Only its public key
is stored; the private key stays on the device.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from countersign.config import Tenant
from countersign.ledger import Ledger
from countersign.moments import format_time
from countersign.passkeys import PasskeyBinding
from countersign.signing import PayerKey, SignatureError, payer_key_from_jwk
from countersign.storage import PayerKeyStore, StorageError

KIND_PASSKEY = "passkey"
KIND_BROWSER_KEY = "browser key"


class EnrolmentError(Exception):
    """The device cannot be put on file; the message is safe to show to its owner."""


def device_kind(key: PayerKey) -> dict[str, str]:
    """How a device signs, in the words used on the page and in the evidence."""
    if key.passkey is None:
        return {"kind": KIND_BROWSER_KEY}
    return {
        "kind": KIND_PASSKEY,
        "origin": key.passkey.origin,
        "credential_id": key.passkey.credential_id,
    }


@dataclass(frozen=True)
class Devices:
    keys: PayerKeyStore
    ledger: Ledger
    clock: Callable[[], datetime]

    def check(
        self, tenant: Tenant, jwk: Mapping[str, Any], passkey: PasskeyBinding | None = None
    ) -> None:
        """Raise unless this key could be enrolled now; called before an invite is used up."""
        try:
            key = payer_key_from_jwk(jwk, label="", enrolled_at="", passkey=passkey)
            known = self.keys.find(tenant.name, key.key_id)
        except (SignatureError, StorageError) as exc:
            raise EnrolmentError(f"this device cannot be set up: {exc}") from exc
        if known is not None:
            raise EnrolmentError("this device is already set up")

    def enroll(
        self,
        tenant: Tenant,
        jwk: Mapping[str, Any],
        label: str,
        passkey: PasskeyBinding | None = None,
    ) -> PayerKey:
        """Put a device's public key on file for one customer."""
        try:
            key = payer_key_from_jwk(
                jwk, label=label, enrolled_at=format_time(self.clock()), passkey=passkey
            )
            self.keys.enroll(tenant.name, key)
        except (SignatureError, StorageError) as exc:
            raise EnrolmentError(f"this device cannot be set up: {exc}") from exc
        # The public key goes in the log so signatures can be re-checked from the log alone.
        public = {"kty": "EC", "crv": "P-256", "x": key.x, "y": key.y}
        record = {"tenant": tenant.name, "key_id": key.key_id, "label": key.label}
        self.ledger.append("enrollment", {**record, **device_kind(key), "public_key": public})
        return key

    def remove(self, tenant: Tenant, key: PayerKey) -> None:
        """From now on nothing this device signed counts, a standing permission included."""
        self.keys.remove(tenant.name, key.key_id)
        record = {"tenant": tenant.name, "key_id": key.key_id, "label": key.label}
        self.ledger.append("device_removed", {**record, **device_kind(key)})
