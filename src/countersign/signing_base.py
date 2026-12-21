"""The error and the encoding shared by every kind of payer signature."""

from __future__ import annotations

import base64
import binascii
from typing import Any


class SignatureError(Exception):
    """A key or signature is malformed, unknown or does not verify."""


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: Any) -> bytes:
    if not isinstance(text, str):
        raise SignatureError("expected a base64url string")
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError("invalid base64url") from exc
