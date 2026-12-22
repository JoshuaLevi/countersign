"""What cannot be read counts as a no. A damaged file is never taken for an empty one."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.approvals import ApprovalError
from countersign.guard.trust import TRUST_FILE, TrustError, load_trust
from countersign.ledger import Ledger, LedgerError, verify
from countersign.links import LinkError, LinkStore
from countersign.mandate_office import MandateOfficeError
from countersign.spend import SPEND_LEDGER_NAME, SpendBook, SpendError
from countersign.storage import (
    MandateStore,
    PayerKeyStore,
    QuestionStore,
    Refusal,
    RefusalStore,
    SeenStore,
    SignatureStore,
    StorageError,
)
from countersign.verdicts import Refused

from .factories import CARD_A, FILTER, PAYMENT_ID, TENANT_A, make_charge
from .test_mandate_office import Office
from .worlds import World

pytestmark = pytest.mark.unit

HOME = TENANT_A.name


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@pytest.mark.parametrize(
    ("doc", "name", "read"),
    [
        ({}, HOME, lambda folder: PayerKeyStore(folder).keys(HOME)),
        ({"keys": [1]}, HOME, lambda folder: PayerKeyStore(folder).keys(HOME)),
        ({"scheme": "p256"}, PAYMENT_ID, lambda folder: SignatureStore(folder).get(PAYMENT_ID)),
        ({"questions": [{"text": "x"}]}, PAYMENT_ID, lambda folder: QuestionStore(folder).questions(PAYMENT_ID)),
        ({}, HOME, lambda folder: RefusalStore(folder).of(HOME)),
        ({"refusals": [{"visit": "x"}]}, HOME, lambda folder: RefusalStore(folder).of(HOME)),
        ({}, HOME, lambda folder: SeenStore(folder).of(HOME)),
        ({"payment_ids": 1}, HOME, lambda folder: SeenStore(folder).of(HOME)),
        ([], HOME, lambda folder: MandateStore(folder).draft(HOME)),
        ({"tenant": "someone-else"}, HOME, lambda folder: MandateStore(folder).signed(HOME)),
        ({"tenant": HOME, "draft": {}}, HOME, lambda folder: MandateStore(folder).draft(HOME)),
        ({"tenant": HOME, "signed": {}}, HOME, lambda folder: MandateStore(folder).signed(HOME)),
    ],
)
def test_a_damaged_record_is_an_error(tmp_path: Path, doc: Any, name: str, read: Callable[[Path], Any]) -> None:
    (tmp_path / f"{name}.json").write_text(json.dumps(doc))
    with pytest.raises(StorageError, match="corrupt"):
        read(tmp_path)


def test_a_file_that_is_not_text_is_an_error(tmp_path: Path) -> None:
    (tmp_path / f"{HOME}.json").write_bytes(b"\xff\xfe")
    with pytest.raises(StorageError, match="cannot read"):
        PayerKeyStore(tmp_path).keys(HOME)


def test_saying_no_again_keeps_the_visit_that_was_known(tmp_path: Path) -> None:
    store = RefusalStore(tmp_path)
    known = Refusal(PAYMENT_ID, CARD_A.customer, "2026-12-18", "2026-12-21T10:00:00Z")
    store.add(HOME, known)
    store.add(HOME, Refusal(PAYMENT_ID, "", "", "2026-12-21T10:01:00Z"))  # Stripe was away the second time
    assert store.of(HOME) == (replace(known, at="2026-12-21T10:01:00Z"),)


def test_saying_no_again_adds_the_visit_that_was_not_known(tmp_path: Path) -> None:
    store = RefusalStore(tmp_path)
    store.add(HOME, Refusal(PAYMENT_ID, "", "", "2026-12-21T10:00:00Z"))  # Stripe was away the first time
    now_known = Refusal(PAYMENT_ID, CARD_A.customer, "2026-12-18", "2026-12-21T10:01:00Z")
    store.add(HOME, now_known)
    assert store.of(HOME) == (now_known,)


def test_a_signed_text_that_is_not_a_charge_is_refused(world: World) -> None:
    world.signatures.put(PAYMENT_ID, world.phone_a.sign(b'{"note":"I agree to everything"}'))
    with pytest.raises(Refused, match="signed statement is invalid") as caught:
        world.evidence.signed(TENANT_A, PAYMENT_ID)
    assert caught.value.code == "bad_statement"


def test_without_a_readable_list_of_devices_no_signature_counts(world: World) -> None:
    world.sign(make_charge())
    (world.state / "payers" / f"{HOME}.json").write_text("{}")
    with pytest.raises(Refused, match="device record unreadable") as caught:
        world.evidence.signed(TENANT_A, PAYMENT_ID)
    assert caught.value.code == "storage_error"


def test_a_line_in_the_spending_record_that_is_no_charge_stops_everything(world: World) -> None:
    """The chain is whole, but nobody can tell what was spent."""
    path = world.state / SPEND_LEDGER_NAME
    Ledger(path).append("ticket", {"mandate_id": "m-1"})
    with pytest.raises(SpendError, match="unreadable"):
        SpendBook(path).passed(world.allow_in_advance())
    world.propose(make_charge(FILTER))
    assert world.approve().code == "spend_record"
    with pytest.raises(Refused, match="unreadable"):
        world.standing.confirmed(TENANT_A, TENANT_A.sandbox, make_charge(FILTER))


def test_a_charge_that_cannot_be_counted_does_not_pass(world: World) -> None:
    """Without the line in the record the next charge would start at zero again."""
    world.allow_in_advance()
    world.propose(make_charge(FILTER))
    record = world.state / SPEND_LEDGER_NAME
    record.touch()
    record.chmod(0o400)
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "spend_record")
    record.chmod(0o600)
    assert world.approve().allowed


def test_an_owner_hears_that_the_permission_on_file_is_unreadable(tmp_path: Path) -> None:
    desk = Office(tmp_path)
    assert desk.office.withdraw(TENANT_A) is None and not desk.ledger_path.exists()  # nothing to withdraw, nothing logged
    (tmp_path / "mandates").mkdir(exist_ok=True)
    (tmp_path / "mandates" / f"{HOME}.json").write_text("[]")
    for act in (desk.office.decline, desk.office.withdraw):
        with pytest.raises(MandateOfficeError, match="records are unreadable"):
            act(TENANT_A)


def test_a_link_without_a_token_opens_nothing(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    path.write_text(json.dumps({HOME: {"invites": []}, "other": {"page_token": None}}))
    assert LinkStore(path).tenant_for("") is None
    path.write_text("[]")
    with pytest.raises(LinkError, match="not a JSON object"):
        LinkStore(path).tenant_for("x")


@pytest.mark.parametrize("text", ["{", "[]", '{"issuer": "openshell-gateway:x", "kid": "k", "x": "!!"}'])
def test_a_guard_that_cannot_read_its_gateways_key_does_not_start(tmp_path: Path, text: str) -> None:
    (tmp_path / TRUST_FILE).parent.mkdir()
    (tmp_path / TRUST_FILE).write_text(text)
    with pytest.raises(TrustError):
        load_trust(tmp_path)


def test_a_log_that_ends_in_half_a_line_is_found_at_start_up(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    Ledger(path).append("a", {})
    path.write_text(path.read_text() + '{"seq": 2, "ha')
    with pytest.raises(LedgerError, match="corrupt line"):
        Ledger(path)
    with pytest.raises(LedgerError, match="cannot read"):
        Ledger(tmp_path)  # a folder


def test_a_long_log_keeps_one_chain(tmp_path: Path) -> None:
    """Only the end of the file is read for the next line, also when that line is longer than the end."""
    path = tmp_path / "ledger.jsonl"
    for size in (10, 40_000, 40_000, 200_000, 10):
        Ledger(path).append("note", {"text": "x" * size})
    assert verify(path).ok and verify(path).entries == 5


def test_a_signature_that_ran_out_is_not_filed(tmp_path: Path) -> None:
    desk = Office(tmp_path)
    desk.propose(make_charge())
    signed = desk.phone_a.sign(desk.waiting().statement.to_bytes())
    desk.now += timedelta(seconds=desk.settings.statement_ttl_seconds + 1)
    with pytest.raises(ApprovalError, match="has expired"):
        desk.service.submit(TENANT_A, signed)
    assert desk.signatures.get(PAYMENT_ID) is None and desk.gateway.approved == []
