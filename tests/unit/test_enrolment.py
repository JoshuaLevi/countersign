"""Putting a customer's device on file."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign.enrolment import Devices, EnrolmentError, device_kind
from countersign.ledger import Ledger
from countersign.passkeys import SoftwarePasskey, binding_for_origin
from countersign.signing import SoftwareSigner
from countersign.storage import PayerKeyStore

from .factories import TENANT_A
from .worlds import NOW

pytestmark = pytest.mark.unit


@pytest.fixture
def devices(tmp_path: Path) -> Devices:
    return Devices(PayerKeyStore(tmp_path / "payers"), Ledger(tmp_path / "log.jsonl"), lambda: NOW)


def test_the_public_key_goes_on_file_and_in_the_log(devices: Devices, tmp_path: Path) -> None:
    phone = SoftwareSigner.generate()
    devices.check(TENANT_A, phone.public_jwk())
    key = devices.enroll(TENANT_A, phone.public_jwk(), "iPhone")
    assert devices.keys.find(TENANT_A.name, phone.key_id()) == key and key.enrolled_at == "2026-12-21T10:05:00Z"
    entry = json.loads((tmp_path / "log.jsonl").read_text())
    assert entry["kind"] == "enrollment" and entry["record"]["kind"] == "browser key"
    assert entry["record"]["public_key"] == dict(phone.public_jwk())


def test_a_passkey_is_logged_with_the_address_it_belongs_to(devices: Devices) -> None:
    binding = binding_for_origin("https://pay.example.com", credential_id="Y3JlZA")
    passkey = SoftwarePasskey.generate(binding)
    key = devices.enroll(TENANT_A, passkey.public_jwk(), "iPhone", binding)
    assert device_kind(key) == {"kind": "passkey", "origin": "https://pay.example.com", "credential_id": "Y3JlZA"}


def test_a_key_that_is_on_file_or_unusable_is_refused(devices: Devices) -> None:
    phone = SoftwareSigner.generate()
    devices.enroll(TENANT_A, phone.public_jwk(), "iPhone")
    for call in (
        lambda: devices.enroll(TENANT_A, phone.public_jwk(), "again"),
        lambda: devices.check(TENANT_A, phone.public_jwk()),
    ):
        with pytest.raises(EnrolmentError, match="already"):
            call()
    for call in (lambda: devices.enroll(TENANT_A, {"kty": "RSA"}, "x"), lambda: devices.check(TENANT_A, {})):
        with pytest.raises(EnrolmentError, match="cannot be set up"):
            call()


def test_a_lost_phone_goes_off_file_and_the_log_says_so(devices: Devices, tmp_path: Path) -> None:
    phone = SoftwareSigner.generate()
    key = devices.enroll(TENANT_A, phone.public_jwk(), "iPhone")
    devices.remove(TENANT_A, key)
    assert devices.keys.keys(TENANT_A.name) == ()
    last = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])
    assert last["kind"] == "device_removed"
    assert (last["record"]["key_id"], last["record"]["label"]) == (phone.key_id(), "iPhone")
