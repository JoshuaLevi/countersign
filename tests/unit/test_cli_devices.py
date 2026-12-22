"""`countersign devices` and `remove-device`: what the office has on file, and taking it back."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign import wiring
from countersign.ledger import verify
from countersign.passkeys import SoftwarePasskey, binding_for_origin
from countersign.signing import SoftwareSigner, payer_key_from_jwk
from countersign.storage import PayerKeyStore, StorageError

from .commands import run, write_settings

pytestmark = pytest.mark.unit

ORIGIN = "https://pay.blue-heron.example"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    return write_settings(tmp_path)


def store(config: Path) -> PayerKeyStore:
    return PayerKeyStore(config.parent / "state" / "payers")


def enroll_two(config: Path) -> tuple[str, str]:
    """A browser key and a passkey for customer A; returns their key ids."""
    browser = payer_key_from_jwk(
        SoftwareSigner.generate().public_jwk(), label="Laptop", enrolled_at="2026-12-21T09:00:00Z"
    )
    passkey = SoftwarePasskey.generate(binding_for_origin(ORIGIN, credential_id="Y3JlZA"))
    phone = payer_key_from_jwk(
        passkey.public_jwk(), label="iPhone", enrolled_at="2026-12-21T09:05:00Z", passkey=passkey.binding
    )
    store(config).enroll("dock-street-14", browser)
    store(config).enroll("dock-street-14", phone)
    return browser.key_id, phone.key_id


def test_devices_lists_what_the_office_has_on_file(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    browser_id, phone_id = enroll_two(config)
    assert run(config, "devices", "dock-street-14") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    assert browser_id[:12] in lines[0] and "Laptop" in lines[0] and "browser key" in lines[0]
    assert phone_id[:12] in lines[1] and "iPhone" in lines[1]
    assert f"passkey at {ORIGIN}" in lines[1]


def test_a_customer_without_devices_says_so(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "devices", "ferry-lane-3") == 0
    assert "no signing device" in capsys.readouterr().out


def test_removing_a_device_takes_it_off_file_and_into_the_record(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    browser_id, phone_id = enroll_two(config)
    assert run(config, "remove-device", "dock-street-14", phone_id[:10]) == 0
    assert "removed" in capsys.readouterr().out
    assert [key.key_id for key in store(config).keys("dock-street-14")] == [browser_id]
    ledger = config.parent / "state" / wiring.PAYER_LEDGER_NAME
    entry = json.loads(ledger.read_text().splitlines()[-1])
    assert entry["kind"] == "device_removed"
    assert entry["record"] == {
        "tenant": "dock-street-14",
        "key_id": phone_id,
        "label": "iPhone",
        "kind": "passkey",
        "origin": ORIGIN,
        "credential_id": "Y3JlZA",
    }
    assert verify(ledger).ok


def test_a_device_whose_id_starts_with_a_dash_can_be_removed_too(config: Path) -> None:
    """One key id in 64 does, and to a command line that looks like an option."""
    signer = next(s for s in iter(SoftwareSigner.generate, None) if s.key_id().startswith("-"))
    key = payer_key_from_jwk(signer.public_jwk(), label="Tablet", enrolled_at="2026-12-21T09:00:00Z")
    store(config).enroll("dock-street-14", key)
    assert run(config, "remove-device", "dock-street-14", key.key_id[:10]) == 0
    assert not store(config).keys("dock-street-14")


def test_an_unknown_device_is_an_error(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    enroll_two(config)
    assert run(config, "remove-device", "dock-street-14", "nope") == 1
    assert "no device" in capsys.readouterr().err
    assert len(store(config).keys("dock-street-14")) == 2


def test_an_ambiguous_device_is_an_error(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    enroll_two(config)
    assert run(config, "remove-device", "dock-street-14", "") == 1
    assert "more than one" in capsys.readouterr().err
    assert len(store(config).keys("dock-street-14")) == 2


def test_a_device_can_be_named_by_its_label(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    browser_id, _ = enroll_two(config)
    assert run(config, "remove-device", "dock-street-14", "iPhone") == 0
    assert [key.key_id for key in store(config).keys("dock-street-14")] == [browser_id]


def test_the_store_refuses_to_remove_what_is_not_there(config: Path) -> None:
    enroll_two(config)
    with pytest.raises(StorageError):
        store(config).remove("dock-street-14", "missing")
