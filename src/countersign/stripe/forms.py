"""Form bodies with one meaning.

Stripe takes parameters as a URL-encoded form and is forgiving: a repeated key
or a percent-encoded key name counts. ``confirm=false&c%6Fnfirm=true`` looks
like a draft and charges the card. So this reader refuses everything that two
readers could understand differently, and the guard never forwards a body it was
sent: it writes a new one with ``encode_form``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import quote_plus

FORM_TYPE = "application/x-www-form-urlencoded"
MAX_FIELDS = 40
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_PLAIN = re.compile(r"[A-Za-z0-9%+=&\[\]!'()*,./:@_~$?-]*")


class FormError(ValueError):
    """The form is malformed or could be read in more than one way."""


def _decode(text: str) -> str:
    if _BAD_ESCAPE.search(text):
        raise FormError("bad percent escape")
    raw = bytearray()
    position = 0
    while position < len(text):
        if text[position] == "%":
            raw.append(int(text[position + 1 : position + 3], 16))
            position += 3
            continue
        raw.append(0x20 if text[position] == "+" else ord(text[position]))
        position += 1
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FormError("not UTF-8 after decoding") from exc


def parse_form(body: bytes) -> dict[str, str]:
    """Read ``key=value&key=value``; every key at most once."""
    if not body:
        return {}
    try:
        text = body.decode("ascii")
    except UnicodeDecodeError as exc:
        raise FormError("a form body is plain ASCII") from exc
    if not _PLAIN.fullmatch(text):
        raise FormError("unencoded separator or control character")
    pairs = text.split("&")
    if len(pairs) > MAX_FIELDS:
        raise FormError("too many fields")
    fields: dict[str, str] = {}
    for pair in pairs:
        if pair.count("=") != 1:
            raise FormError("every field must be key=value")
        raw_key, raw_value = pair.split("=")
        key = _decode(raw_key)
        if not key:
            raise FormError("empty name")
        if key in fields:
            raise FormError(f"{key!r} appears twice")
        fields = {**fields, key: _decode(raw_value)}
    return fields


def encode_form(fields: Mapping[str, str]) -> bytes:
    """Write a form in one fixed spelling: keys sorted, everything unusual escaped."""
    return "&".join(
        f"{quote_plus(key)}={quote_plus(fields[key])}" for key in sorted(fields)
    ).encode("ascii")
