"""Re-checking every customer signature from the evidence log alone."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from countersign.audit import FAILED, UNKNOWN_KEY, VERIFIED, read_entries, recheck
from countersign.enrolment import Devices
from countersign.ledger import Ledger
from countersign.mandates import Mandate
from countersign.passkeys import SoftwarePasskey, binding_for_origin
from countersign.signing import Envelope, PayerKey, SoftwareSigner, payer_key_from_jwk
from countersign.statements import ChargeStatement

from .factories import PAYMENT_ID, TENANT_A, TENANT_B, make_charge
from .service_world import LOGIN, ME
from .test_approvals import Desk
from .test_mandates import mandate
from .test_request_approvals import Desk as Requests
from .worlds import World

pytestmark = pytest.mark.unit

A, B = TENANT_A.name, TENANT_B.name
ORIGIN = "https://pay.blue-heron.example"
JWK_FIELDS = ("kty", "crv", "x", "y")


def enrollment(tenant: str, key: PayerKey, *, with_public_key: bool = True) -> dict[str, Any]:
    record: dict[str, Any] = {"tenant": tenant, "key_id": key.key_id, "label": key.label}
    if key.passkey is None:
        record["kind"] = "browser key"
    else:
        record = {**record, "kind": "passkey", "origin": key.passkey.origin,
                  "credential_id": key.passkey.credential_id}  # fmt: skip
    if with_public_key:
        record["public_key"] = {name: key.to_dict()[name] for name in JWK_FIELDS}
    return {"kind": "enrollment", "record": record}


def charge_signature(tenant: str, envelope: Envelope, **changes: Any) -> dict[str, Any]:
    statement = json.loads(envelope.statement)
    record = {
        "tenant": tenant,
        "chunk_id": statement["chunk_id"],
        "payment_id": statement["charge"]["payment_id"],
        "total": "USD 385.00",
        **envelope.to_dict(),
        **changes,
    }
    return {"kind": "signature", "record": record}


def mandate_signature(tenant: str, envelope: Envelope, mandate_id: str = "m-1") -> dict[str, Any]:
    return {"kind": "mandate_signed", "record": {"tenant": tenant, "mandate_id": mandate_id, **envelope.to_dict()}}


def numbered(*entries: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"seq": seq, **entry} for seq, entry in enumerate(entries, start=1)]


def browser_key(signer: SoftwareSigner) -> PayerKey:
    return payer_key_from_jwk(signer.public_jwk(), label="Laptop", enrolled_at="2026-12-21T09:00:00Z")


def phone() -> tuple[SoftwarePasskey, PayerKey]:
    passkey = SoftwarePasskey.generate(binding_for_origin(ORIGIN, credential_id="Y3JlZA"))
    key = payer_key_from_jwk(
        passkey.public_jwk(), label="iPhone", enrolled_at="2026-12-21T09:05:00Z", passkey=passkey.binding
    )
    return passkey, key


@pytest.fixture
def make_statement(tmp_path: Path) -> Any:
    """Statements as the page would show them, for one charge."""
    world = World(tmp_path)

    def build(**terms: Any) -> ChargeStatement:
        return ChargeStatement.from_bytes(world.statement(make_charge(), **terms))

    return build


def test_a_browser_key_signature_verifies_from_the_log_alone(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    log = numbered(enrollment(A, browser_key(signer)), charge_signature(A, envelope))
    (check,) = recheck(log)
    assert (check.seq, check.kind, check.tenant, check.outcome) == (2, "signature", A, VERIFIED)
    assert check.detail == "public key from the log"


def test_a_passkey_signature_verifies_from_the_log_alone(make_statement: Any) -> None:
    passkey, key = phone()
    statement = make_statement().to_bytes()
    envelope = Envelope.from_assertion(key.key_id, statement, passkey.assert_statement(statement))
    (check,) = recheck(numbered(enrollment(A, key), charge_signature(A, envelope)))
    assert check.outcome == VERIFIED


def test_a_standing_permission_signature_verifies_too() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(mandate().to_bytes())
    log = numbered(enrollment(A, browser_key(signer)), mandate_signature(A, envelope))
    (check,) = recheck(log)
    assert (check.kind, check.subject, check.outcome) == ("mandate_signed", "m-1", VERIFIED)
    assert isinstance(check.signed, Mandate)


def test_a_signature_over_other_bytes_fails(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    signed = signer.sign(make_statement().to_bytes())
    other = make_statement(chunk_id="another-request").to_bytes()
    swapped = dataclasses.replace(signed, statement=other)
    (check,) = recheck(numbered(enrollment(A, browser_key(signer)), charge_signature(A, swapped)))
    assert check.outcome == FAILED and "does not verify" in check.detail


def test_a_record_that_names_another_charge_than_was_signed_fails(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    entry = charge_signature(A, envelope, payment_id="pi_3UpE57KC9wXdyd0W1Tq2zzPa")
    (check,) = recheck(numbered(enrollment(A, browser_key(signer)), entry))
    assert check.outcome == FAILED and "another charge" in check.detail


def test_a_record_that_names_another_permission_than_was_signed_fails() -> None:
    signer = SoftwareSigner.generate()
    entry = mandate_signature(A, signer.sign(mandate().to_bytes()), mandate_id="m-2")
    (check,) = recheck(numbered(enrollment(A, browser_key(signer)), entry))
    assert check.outcome == FAILED and "another standing permission" in check.detail


def test_a_key_the_log_never_introduced_cannot_be_checked(make_statement: Any) -> None:
    envelope = SoftwareSigner.generate().sign(make_statement().to_bytes())
    (check,) = recheck(numbered(charge_signature(A, envelope)))
    assert check.outcome == UNKNOWN_KEY


def test_an_older_enrolment_without_a_public_key_falls_back_to_the_key_on_file(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    envelope = signer.sign(make_statement().to_bytes())
    log = numbered(enrollment(A, key, with_public_key=False), charge_signature(A, envelope))
    assert recheck(log)[0].outcome == UNKNOWN_KEY
    (check,) = recheck(log, on_file={A: (key,)})
    assert check.outcome == VERIFIED and check.detail == "key on file"


def test_a_key_of_one_customer_does_not_vouch_for_another(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    envelope = signer.sign(make_statement().to_bytes())
    log = numbered(enrollment(B, key), charge_signature(A, envelope))
    assert recheck(log, on_file={B: (key,)})[0].outcome == UNKNOWN_KEY


def test_a_signature_logged_after_its_device_was_removed_fails(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    removed = {"kind": "device_removed", "record": {"tenant": A, "key_id": key.key_id}}
    late = charge_signature(A, signer.sign(make_statement().to_bytes()))
    early = charge_signature(A, signer.sign(make_statement(chunk_id="earlier").to_bytes()))
    checks = recheck(numbered(enrollment(A, key), early, removed, late))
    assert [check.outcome for check in checks] == [VERIFIED, FAILED]
    assert "after this device was removed" in checks[1].detail


def test_a_logged_public_key_that_does_not_match_its_id_is_not_trusted(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    entry = enrollment(A, browser_key(signer))
    entry["record"]["public_key"] = dict(SoftwareSigner.generate().public_jwk())
    log = numbered(entry, charge_signature(A, signer.sign(make_statement().to_bytes())))
    assert recheck(log)[0].outcome == UNKNOWN_KEY


def test_a_mangled_signature_record_fails_instead_of_crashing(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    entry = charge_signature(A, signer.sign(make_statement().to_bytes()), signature=7)
    (check,) = recheck(numbered(enrollment(A, browser_key(signer)), entry))
    assert check.outcome == FAILED


def test_what_the_service_logs_is_enough_to_recheck_it(tmp_path: Path) -> None:
    """Guards the two sides against drifting apart: real enrolment, real signature, no key store."""
    desk = Desk(tmp_path)
    phone = SoftwareSigner.generate()
    Devices(desk.keys, Ledger(desk.ledger_path), desk.clock).enroll(TENANT_A, phone.public_jwk(), "iPhone")
    desk.propose(make_charge())
    desk.yes(phone)
    (check,) = recheck(read_entries(desk.ledger_path))
    assert (check.kind, check.subject, check.outcome) == ("signature", PAYMENT_ID, VERIFIED)
    assert (check.detail, check.device) == ("public key from the log", "iPhone")
    assert isinstance(check.signed, ChargeStatement) and check.signed.charge == make_charge()


def test_a_signature_on_a_request_somewhere_else_is_rechecked_too(tmp_path: Path) -> None:
    desk, phone = Requests(tmp_path), SoftwareSigner.generate()
    Devices(desk.keys, Ledger(desk.ledger_path), desk.clock).enroll(ME, phone.public_jwk(), "iPhone")
    desk.propose(LOGIN)
    desk.yes(phone)
    enrolled, signed = read_entries(desk.ledger_path)
    (check,) = recheck([enrolled, signed])
    assert (check.kind, check.outcome, check.device) == ("request_signature", VERIFIED, "iPhone")
    assert check.subject == check.signed.about and check.signed.says == "Delete the branch feature/login of ada/shop"
    for changes in ({"request_id": "req_other"}, {"chunk_id": "other"}, {"says": "Say hello"}):
        (check,) = recheck([enrolled, {**signed, "record": {**signed["record"], **changes}}])
        assert check.outcome == FAILED and "another request" in check.detail


def test_a_record_from_before_passkeys_has_no_scheme_and_is_read_as_a_browser_key_signature(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    entry = charge_signature(A, signer.sign(make_statement().to_bytes()))
    del entry["record"]["scheme"]
    assert recheck(numbered(enrollment(A, browser_key(signer)), entry))[0].outcome == VERIFIED


def test_dropping_the_scheme_does_not_let_a_passkey_record_pass_as_something_weaker(make_statement: Any) -> None:
    passkey, key = phone()
    statement = make_statement().to_bytes()
    envelope = Envelope.from_assertion(key.key_id, statement, passkey.assert_statement(statement))
    entry = charge_signature(A, envelope)
    del entry["record"]["scheme"]
    (check,) = recheck(numbered(enrollment(A, key), entry))
    assert check.outcome == FAILED and "passkey" in check.detail


def test_a_signature_logged_before_its_device_was_enrolled_fails(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    early = charge_signature(A, signer.sign(make_statement().to_bytes()))
    for with_public_key in (True, False):
        log = numbered(early, enrollment(A, key, with_public_key=with_public_key))
        (check,) = recheck(log, on_file={A: (key,)})
        assert check.outcome == FAILED and "before this device was enrolled" in check.detail


def test_a_device_whose_enrolment_is_not_in_this_log_is_checked_against_the_key_on_file_and_flagged(make_statement: Any) -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    log = numbered(charge_signature(A, signer.sign(make_statement().to_bytes())))
    (check,) = recheck(log, on_file={A: (key,)})
    assert check.outcome == VERIFIED and check.detail == "key on file, enrolment not in this log"
    forged = numbered(charge_signature(A, SoftwareSigner.generate().sign(make_statement().to_bytes())))
    assert recheck(forged, on_file={A: (key,)})[0].outcome == UNKNOWN_KEY
