"""Local key file for the mock supplier."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from countersign.secrets_file import (
    SecretsError,
    ensure_supplier_keys,
    keys_path,
    load_supplier_keys,
)

pytestmark = pytest.mark.unit


def test_keys_are_created_private_and_kept(tmp_path: Path) -> None:
    first = ensure_supplier_keys(tmp_path, ["acct-a"])
    assert len(first["acct-a"]) >= 32
    assert stat.S_IMODE(keys_path(tmp_path).stat().st_mode) == 0o600
    second = ensure_supplier_keys(tmp_path, ["acct-a", "acct-b"])
    assert second["acct-a"] == first["acct-a"]
    assert second["acct-b"] != first["acct-a"]
    assert load_supplier_keys(tmp_path) == second


def test_missing_or_broken_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(SecretsError, match="countersign init"):
        load_supplier_keys(tmp_path)
    keys_path(tmp_path).write_text("not json")
    with pytest.raises(SecretsError):
        load_supplier_keys(tmp_path)
    keys_path(tmp_path).write_text('{"acct-a": ""}')
    with pytest.raises(SecretsError):
        load_supplier_keys(tmp_path)
