"""The Stripe key of this host, in one private file. Test keys only.

The key is never printed and never put on a command line. Sandboxes do not get
it: OpenShell holds it in a credential provider and the sandbox sees a
placeholder.
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path

from countersign.files import FileError, read_json, write_json

KEY_FILE_NAME = "stripe-key.json"
ENV_NAME = "STRIPE_TEST_KEY"
OFFLINE_PREFIX = "sk_test_offline"
TEST_KEY = re.compile(r"^(?:sk|rk|rkcs)_test_[A-Za-z0-9_]{6,300}$")


class KeyFileError(Exception):
    """There is no usable Stripe test key."""


def checked(key: str) -> str:
    if not TEST_KEY.fullmatch(key):
        raise KeyFileError("only a Stripe test key is accepted; this demo never touches a live account")
    return key


def read_key_file(path: Path) -> str:
    """A key from an environment-style file: ``STRIPE_TEST_KEY=...``."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise KeyFileError(f"cannot read {path}: {exc}") from exc
    for line in lines:
        name, separator, value = line.partition("=")
        if separator and name.strip() == ENV_NAME:
            return checked(value.strip().strip("\"'"))
    raise KeyFileError(f"{path} has no line {ENV_NAME}=...")


def new_offline_key() -> str:
    """A key for the offline stand-in; worthless at Stripe."""
    return f"{OFFLINE_PREFIX}{secrets.token_hex(16)}"


def save_key(state_dir: Path, key: str) -> None:
    try:
        write_json(state_dir / KEY_FILE_NAME, {"key": checked(key)})
    except FileError as exc:
        raise KeyFileError(str(exc)) from exc


def load_key(state_dir: Path) -> str:
    try:
        doc = read_json(state_dir / KEY_FILE_NAME)
    except FileError as exc:
        raise KeyFileError(str(exc)) from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("key"), str):
        raise KeyFileError("no Stripe test key on file; run 'countersign stripe-setup' first")
    return checked(doc["key"])
