"""Afterwards: `audit`, `ledger` and `reconcile`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from countersign import wiring
from countersign.ledger import Ledger
from countersign.signing import SoftwareSigner

from .commands import run, write_settings
from .factories import FILTER, OTHER_PAYMENT_ID, PAYMENT_ID, TENANT_A, make_charge
from .test_audit import browser_key, charge_signature, enrollment, mandate_signature
from .test_history import Home
from .test_mandates import mandate
from .worlds import World

pytestmark = pytest.mark.unit

A = TENANT_A.name


@pytest.fixture
def config(tmp_path: Path) -> Path:
    return write_settings(tmp_path)


def write_log(config: Path, *entries: dict[str, Any]) -> None:
    ledger = Ledger(config.parent / "state" / wiring.PAYER_LEDGER_NAME)
    for entry in entries:
        ledger.append(entry["kind"], entry["record"])


def test_the_audit_counts_what_it_checked_again(config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    signer, world = SoftwareSigner.generate(), World(tmp_path / "elsewhere")
    statement = world.statement(make_charge())
    write_log(
        config,
        enrollment(A, browser_key(signer)),
        charge_signature(A, signer.sign(statement)),
        mandate_signature(A, signer.sign(mandate().to_bytes())),
        charge_signature(A, SoftwareSigner.generate().sign(statement)),
    )
    assert run(config, "audit") == 0
    out = capsys.readouterr().out
    assert "ledger-payer.jsonl: 4 entries, chain intact" in out
    assert "customer signatures in the log: 3" in out
    assert "verified again: 2" in out and "with the public key in the log: 2" in out
    assert "cannot be checked: 1" in out and "failed: 0" in out


def test_the_audit_fails_loudly_on_a_bad_signature(config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    signer = SoftwareSigner.generate()
    envelope = signer.sign(World(tmp_path / "elsewhere").statement(make_charge()))
    wrong = charge_signature(A, envelope, payment_id=OTHER_PAYMENT_ID)
    write_log(config, enrollment(A, browser_key(signer)), wrong)
    assert run(config, "audit") == 1
    out = capsys.readouterr().out
    assert "failed: 1" in out and "entry 2" in out


def test_without_a_log_there_is_nothing_to_check(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "audit") == 0 and run(config, "ledger") == 0
    assert "not written yet" in capsys.readouterr().out


def test_an_edited_log_is_noticed(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_log(config, enrollment(A, browser_key(SoftwareSigner.generate())), {"kind": "x", "record": {"a": 1}})
    assert run(config, "ledger") == 0
    path = config.parent / "state" / wiring.PAYER_LEDGER_NAME
    before = path.read_text()
    path.write_text(before.replace('"a": 1', '"a": 2').replace('"a":1', '"a":2'))
    assert path.read_text() != before
    assert run(config, "ledger") == 1 and run(config, "audit") == 1


def test_reconcile_puts_every_charge_next_to_its_yes(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Home(config.parent / "state")
    monkeypatch.setattr(wiring, "card_history", lambda settings: home.history)
    home.propose(make_charge())
    home.pay()
    assert run(config, "reconcile") == 0
    out = capsys.readouterr().out
    assert "USD 385.00  visit 2026-12-18: approved by the customer (iPhone)" in out
    assert "3 Ferry Lane: 0 charge(s)" in out and "without a yes from the owner of the card: 0" in out

    home.draft(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID))
    home.payments.charge(OTHER_PAYMENT_ID)  # by hand, in Stripe's own dashboard
    assert run(config, "reconcile", A) == 1
    assert "NOBODY APPROVED THIS" in capsys.readouterr().out
    assert run(config, "reconcile", A, "--json") == 1
    lines = json.loads(capsys.readouterr().out)[A]
    assert {line["payment_id"]: line["yes"] for line in lines} == {
        PAYMENT_ID: "signed", OTHER_PAYMENT_ID: "nobody",
    }  # fmt: skip
