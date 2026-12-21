"""Re-checking every customer signature from the evidence log alone."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from countersign import cli
from countersign.audit import FAILED, UNKNOWN_KEY, VERIFIED, read_entries, recheck
from countersign.ledger import Ledger
from countersign.passkeys import SoftwarePasskey, binding_for_origin
from countersign.signing import Envelope, PayerKey, SoftwareSigner, payer_key_from_jwk

from .factories import TENANT_A
from .test_approvals import Desk
from .test_mandates import mandate
from .test_signing import make_statement

pytestmark = pytest.mark.unit

ORIGIN = "https://pay.harbor-it.example"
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


def order_signature(tenant: str, envelope: Envelope, **changes: Any) -> dict[str, Any]:
    statement = json.loads(envelope.statement)
    record = {
        "tenant": tenant,
        "chunk_id": statement["chunk_id"],
        "order_digest": statement["route"]["path"].rsplit("/", 1)[1],
        "total": "USD 170.00",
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


def test_a_browser_key_signature_verifies_from_the_log_alone() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    log = numbered(enrollment("customer-a", browser_key(signer)), order_signature("customer-a", envelope))
    (check,) = recheck(log)
    assert (check.seq, check.kind, check.tenant, check.outcome) == (2, "signature", "customer-a", VERIFIED)
    assert check.detail == "public key from the log"


def test_a_passkey_signature_verifies_from_the_log_alone() -> None:
    passkey, key = phone()
    statement = make_statement().to_bytes()
    envelope = Envelope.from_assertion(key.key_id, statement, passkey.assert_statement(statement))
    (check,) = recheck(numbered(enrollment("customer-a", key), order_signature("customer-a", envelope)))
    assert check.outcome == VERIFIED


def test_a_standing_permission_signature_verifies_too() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(mandate().to_bytes())
    log = numbered(enrollment("customer-a", browser_key(signer)), mandate_signature("customer-a", envelope))
    (check,) = recheck(log)
    assert (check.kind, check.subject, check.outcome) == ("mandate_signed", "m-1", VERIFIED)


def test_a_signature_over_other_bytes_fails() -> None:
    signer = SoftwareSigner.generate()
    signed = signer.sign(make_statement().to_bytes())
    other = make_statement(chunk_id="another-request").to_bytes()
    swapped = dataclasses.replace(signed, statement=other)
    (check,) = recheck(numbered(enrollment("customer-a", browser_key(signer)), order_signature("customer-a", swapped)))
    assert check.outcome == FAILED and "does not verify" in check.detail


def test_a_record_that_names_another_order_than_was_signed_fails() -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(make_statement().to_bytes())
    entry = order_signature("customer-a", envelope, order_digest="f" * 64)
    (check,) = recheck(numbered(enrollment("customer-a", browser_key(signer)), entry))
    assert check.outcome == FAILED and "another order" in check.detail


def test_a_record_that_names_another_permission_than_was_signed_fails() -> None:
    signer = SoftwareSigner.generate()
    entry = mandate_signature("customer-a", signer.sign(mandate().to_bytes()), mandate_id="m-2")
    (check,) = recheck(numbered(enrollment("customer-a", browser_key(signer)), entry))
    assert check.outcome == FAILED and "another standing permission" in check.detail


def test_a_key_the_log_never_introduced_cannot_be_checked() -> None:
    envelope = SoftwareSigner.generate().sign(make_statement().to_bytes())
    (check,) = recheck(numbered(order_signature("customer-a", envelope)))
    assert check.outcome == UNKNOWN_KEY


def test_an_older_enrolment_without_a_public_key_falls_back_to_the_key_on_file() -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    envelope = signer.sign(make_statement().to_bytes())
    log = numbered(enrollment("customer-a", key, with_public_key=False), order_signature("customer-a", envelope))
    assert recheck(log)[0].outcome == UNKNOWN_KEY
    (check,) = recheck(log, on_file={"customer-a": (key,)})
    assert check.outcome == VERIFIED and check.detail == "key on file"


def test_a_key_of_one_customer_does_not_vouch_for_another() -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    envelope = signer.sign(make_statement().to_bytes())
    log = numbered(enrollment("customer-b", key), order_signature("customer-a", envelope))
    assert recheck(log, on_file={"customer-b": (key,)})[0].outcome == UNKNOWN_KEY


def test_a_signature_logged_after_its_device_was_removed_fails() -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    removed = {"kind": "device_removed", "record": {"tenant": "customer-a", "key_id": key.key_id}}
    late = order_signature("customer-a", signer.sign(make_statement().to_bytes()))
    early = order_signature("customer-a", signer.sign(make_statement(chunk_id="earlier").to_bytes()))
    checks = recheck(numbered(enrollment("customer-a", key), early, removed, late))
    assert [check.outcome for check in checks] == [VERIFIED, FAILED]
    assert "after this device was removed" in checks[1].detail


def test_a_logged_public_key_that_does_not_match_its_id_is_not_trusted() -> None:
    signer = SoftwareSigner.generate()
    entry = enrollment("customer-a", browser_key(signer))
    entry["record"]["public_key"] = dict(SoftwareSigner.generate().public_jwk())
    log = numbered(entry, order_signature("customer-a", signer.sign(make_statement().to_bytes())))
    assert recheck(log)[0].outcome == UNKNOWN_KEY


def test_a_mangled_signature_record_fails_instead_of_crashing() -> None:
    signer = SoftwareSigner.generate()
    entry = order_signature("customer-a", signer.sign(make_statement().to_bytes()), signature=7)
    (check,) = recheck(numbered(enrollment("customer-a", browser_key(signer)), entry))
    assert check.outcome == FAILED


def test_what_the_service_logs_is_enough_to_recheck_it(tmp_path: Path) -> None:
    """Guards the two sides against drifting apart: real enrolment, real signature, no key store."""
    desk = Desk(tmp_path)
    desk.offer(make_statement().order)
    pending = desk.service.pending(TENANT_A)[0][0]
    desk.service.submit(TENANT_A, desk.phone.sign(pending.statement.to_bytes()))
    checks = recheck(read_entries(desk.ledger_path))
    assert [(check.kind, check.outcome, check.detail) for check in checks] == [
        ("signature", VERIFIED, "public key from the log")
    ]


CONFIG = {
    "state_dir": "state",
    "agent_binaries": ["/usr/bin/bash"],
    "statement_ttl_seconds": 600,
    "supplier": {"host": "host.docker.internal", "port": 18990, "local_url": "http://127.0.0.1:18990"},
    "tenants": [{"name": "customer-a", "sandbox": "job-a", "account": "acct-a", "title": "Brightside Dental"}],
}


def write_log(tmp_path: Path, *entries: dict[str, Any]) -> Path:
    config = tmp_path / "countersign.json"
    config.write_text(json.dumps(CONFIG))
    ledger = Ledger(tmp_path / "state" / "ledger-payer.jsonl")
    for entry in entries:
        ledger.append(entry["kind"], entry["record"])
    return config


def test_the_audit_command_counts_what_it_rechecked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    signer = SoftwareSigner.generate()
    stranger = SoftwareSigner.generate().sign(make_statement(chunk_id="unknown").to_bytes())
    config = write_log(
        tmp_path,
        enrollment("customer-a", browser_key(signer)),
        order_signature("customer-a", signer.sign(make_statement().to_bytes())),
        mandate_signature("customer-a", signer.sign(mandate().to_bytes())),
        order_signature("customer-a", stranger),
    )
    assert cli.main(["--config", str(config), "audit"]) == 0
    out = capsys.readouterr().out
    assert "ledger-payer.jsonl: 4 entries, chain intact" in out
    assert "customer signatures in the log: 3" in out
    assert "verified again: 2" in out and "with the public key in the log: 2" in out
    assert "with the key on file: 0" in out and "with the key on file, enrolment not in this log: 0" in out
    assert "cannot be checked: 1" in out and "failed: 0" in out


def test_the_audit_command_fails_loudly_on_a_bad_signature(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    signer = SoftwareSigner.generate()
    wrong = order_signature("customer-a", signer.sign(make_statement().to_bytes()), order_digest="f" * 64)
    config = write_log(tmp_path, enrollment("customer-a", browser_key(signer)), wrong)
    assert cli.main(["--config", str(config), "audit"]) == 1
    out = capsys.readouterr().out
    assert "failed: 1" in out and "entry 2" in out and "another order" in out


def test_the_audit_command_without_a_log_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "countersign.json"
    config.write_text(json.dumps(CONFIG))
    assert cli.main(["--config", str(config), "audit"]) == 0
    assert "not written yet" in capsys.readouterr().out


def test_a_record_from_before_passkeys_has_no_scheme_and_is_read_as_a_browser_key_signature() -> None:
    signer = SoftwareSigner.generate()
    entry = order_signature("customer-a", signer.sign(make_statement().to_bytes()))
    del entry["record"]["scheme"]
    assert recheck(numbered(enrollment("customer-a", browser_key(signer)), entry))[0].outcome == VERIFIED


def test_dropping_the_scheme_does_not_let_a_passkey_record_pass_as_something_weaker() -> None:
    passkey, key = phone()
    statement = make_statement().to_bytes()
    envelope = Envelope.from_assertion(key.key_id, statement, passkey.assert_statement(statement))
    entry = order_signature("customer-a", envelope)
    del entry["record"]["scheme"]
    (check,) = recheck(numbered(enrollment("customer-a", key), entry))
    assert check.outcome == FAILED and "passkey" in check.detail


def test_a_signature_logged_before_its_device_was_enrolled_fails() -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    early = order_signature("customer-a", signer.sign(make_statement().to_bytes()))
    for with_public_key in (True, False):
        log = numbered(early, enrollment("customer-a", key, with_public_key=with_public_key))
        (check,) = recheck(log, on_file={"customer-a": (key,)})
        assert check.outcome == FAILED and "before this device was enrolled" in check.detail


def test_a_device_whose_enrolment_is_not_in_this_log_is_checked_against_the_key_on_file_and_flagged() -> None:
    signer = SoftwareSigner.generate()
    key = browser_key(signer)
    log = numbered(order_signature("customer-a", signer.sign(make_statement().to_bytes())))
    (check,) = recheck(log, on_file={"customer-a": (key,)})
    assert check.outcome == VERIFIED and check.detail == "key on file, enrolment not in this log"
    forged = numbered(order_signature("customer-a", SoftwareSigner.generate().sign(make_statement().to_bytes())))
    assert recheck(forged, on_file={"customer-a": (key,)})[0].outcome == UNKNOWN_KEY
