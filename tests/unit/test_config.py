"""Settings file parsing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from countersign.config import ConfigError, Settings

pytestmark = pytest.mark.unit

VALID: dict[str, Any] = {
    "agent_binaries": ["/usr/bin/bash"],
    "supplier": {"host": "host.docker.internal", "port": 18990},
    "tenants": [
        {"name": "customer-a", "sandbox": "job-a", "account": "acct-a", "title": "Brightside Dental"},
        {"name": "customer-b", "sandbox": "job-b", "account": "acct-b"},
    ],
}


def test_valid_settings(tmp_path: Path) -> None:
    settings = Settings.from_dict(VALID, tmp_path)
    assert settings.state_dir == tmp_path / "state"
    assert settings.statement_ttl_seconds == 600
    assert settings.tenant("customer-b").title == "customer-b"  # type: ignore[union-attr]
    assert settings.tenant_for_profile("parts-supplier-acct-a").account == "acct-a"  # type: ignore[union-attr]
    assert settings.tenant_for_profile("nope") is None
    assert settings.tenants[1].provider == "supplier-acct-b"
    assert settings.supplier.port == 18990
    assert settings.shop == "The shop" and settings.payer_port == 18991
    assert settings.tenants[0].supplier.host_side_url() == "http://127.0.0.1:18990"


def test_local_url_override(tmp_path: Path) -> None:
    doc = {**VALID, "supplier": {**VALID["supplier"], "local_url": "http://localhost:9/"}}
    assert Settings.from_dict(doc, tmp_path).tenants[0].supplier.host_side_url() == "http://localhost:9"


def test_load_from_file(tmp_path: Path) -> None:
    path = tmp_path / "countersign.json"
    path.write_text(json.dumps({**VALID, "state_dir": "/abs/state"}))
    assert Settings.load(path).state_dir == Path("/abs/state")
    with pytest.raises(ConfigError):
        Settings.load(tmp_path / "missing.json")


@pytest.mark.parametrize(
    "change",
    [
        {"tenants": []},
        {"tenants": [VALID["tenants"][0], VALID["tenants"][0]]},
        {"tenants": [{"name": "bad name", "sandbox": "s", "account": "a"}]},
        {"agent_binaries": []},
        {"agent_binaries": ["/usr/bin/*"]},
        {"agent_binaries": ["bash"]},
        {"supplier": {"host": "*.example", "port": 1}},
        {"supplier": {"host": "h", "port": 0}},
        {"supplier": {"host": "h", "port": 80, "local_url": "ftp://x"}},
        {"supplier": None},
        {"statement_ttl_seconds": 0},
        {"shop": ""},
        {"payer_port": 70000},
        {"quote_ttl_seconds": "soon"},
        {"payer_origins": "https://pay.example"},
        {"payer_origins": ["http://127.0.0.1:18991"]},
        {"payer_origins": ["http://pay.example"]},
        {"payer_origins": ["https://pay.example/c/token"]},
        {"payer_origins": [7]},
    ],
)
def test_invalid_settings_are_rejected(tmp_path: Path, change: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_dict({**VALID, **change}, tmp_path)


def test_passkeys_work_on_localhost_unless_other_addresses_are_listed(tmp_path: Path) -> None:
    assert Settings.from_dict(VALID, tmp_path).passkey_origins == ("http://localhost:18991",)
    moved = Settings.from_dict({**VALID, "payer_port": 19000}, tmp_path)
    assert moved.passkey_origins == ("http://localhost:19000",)
    listed = ["https://pay.harbor-it.example", "http://localhost:18991"]
    public = Settings.from_dict({**VALID, "payer_origins": listed}, tmp_path)
    assert public.passkey_origins == tuple(listed)


def test_repository_settings_file_is_valid() -> None:
    settings = Settings.load(Path(__file__).resolve().parents[2] / "countersign.json")
    assert [tenant.sandbox for tenant in settings.tenants] == ["job-a", "job-b"]
