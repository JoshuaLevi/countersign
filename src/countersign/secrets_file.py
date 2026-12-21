"""The mock supplier's API keys, kept in a private local file.

The keys are generated on first use, never committed (``state/`` is ignored)
and never passed on a command line. Sandboxes do not get them: OpenShell holds
each key in a credential provider and the sandbox only sees a placeholder.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Iterable
from pathlib import Path

KEYS_FILE_NAME = "supplier-keys.json"
KEY_BYTES = 32
FILE_MODE = 0o600


class SecretsError(Exception):
    """The key file is missing or unusable."""


def keys_path(state_dir: Path) -> Path:
    return state_dir / KEYS_FILE_NAME


def load_supplier_keys(state_dir: Path) -> dict[str, str]:
    path = keys_path(state_dir)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SecretsError(f"{path} not found; run 'countersign init' first") from exc
    except (OSError, ValueError) as exc:
        raise SecretsError(f"cannot read {path}: {exc}") from exc
    if not isinstance(doc, dict) or not all(isinstance(v, str) and v for v in doc.values()):
        raise SecretsError(f"{path} must map account names to keys")
    return doc


def ensure_supplier_keys(state_dir: Path, accounts: Iterable[str]) -> dict[str, str]:
    """Create keys for accounts that have none yet; existing keys are kept."""
    path = keys_path(state_dir)
    existing = load_supplier_keys(state_dir) if path.exists() else {}
    keys = {
        **existing,
        **{a: secrets.token_urlsafe(KEY_BYTES) for a in accounts if a not in existing},
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(keys, handle, indent=2, sort_keys=True)
    os.chmod(path, FILE_MODE)
    return keys
