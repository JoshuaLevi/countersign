"""Canonical JSON bytes and SHA-256 digests.

Every digest and every signature in this project is computed over the bytes
produced here, so the supplier, the payer page and the gateway interceptor all
agree on what "the same order" means.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

JsonValue = None | bool | int | str | list["JsonValue"] | dict[str, "JsonValue"]


class NonCanonicalError(ValueError):
    """The value or byte string is not in canonical form."""


def _check(value: Any, path: str) -> None:
    """Reject anything that has more than one byte representation."""
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        raise NonCanonicalError(f"float at {path or '$'}: use integer minor units")
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise NonCanonicalError(f"non-string key {key!r} at {path or '$'}")
            _check(item, f"{path}.{key}")
        return
    raise NonCanonicalError(f"unsupported type {type(value).__name__} at {path or '$'}")


def canonical_json(value: Any) -> bytes:
    """Serialize to sorted-key, whitespace-free UTF-8 JSON."""
    _check(value, "")
    text = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return text.encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(value: Any) -> str:
    """SHA-256 hex digest of the canonical encoding of ``value``."""
    return sha256_hex(canonical_json(value))


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise NonCanonicalError(f"duplicate key {key!r}")
        result[key] = item
    return result


def parse_canonical(data: bytes) -> Any:
    """Parse bytes and require that they are exactly the canonical encoding.

    A signature covers bytes; this guarantees that what was signed has one
    meaning only (no duplicate keys, no alternative spellings).
    """
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        raise NonCanonicalError(f"not canonical JSON: {exc}") from exc
    if canonical_json(value) != data:
        raise NonCanonicalError("bytes differ from their canonical encoding")
    return value
