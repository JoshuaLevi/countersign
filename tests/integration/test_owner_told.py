"""Which bills on the page the owner gets a message about."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from countersign.boundary import Proof
from countersign.config import Contact
from countersign.ledger import recent_entries
from countersign.payer.bell import bell_of, for_the_owner
from countersign.wiring import PAYER_LEDGER_NAME
from tests.unit.factories import FILTER, PAYMENT_ID, TENANT_A, TENANT_B, charge_rule, make_charge
from tests.unit.worlds import CHUNK

from .payer_page import Page, running

pytestmark = pytest.mark.integration


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    with running(tmp_path) as home:
        yield home


def waiting(page: Page, *skip: str) -> list[tuple[str, str, int]]:
    return [(bill.payment_id, bill.total, bill.answers) for bill in for_the_owner(page.page, TENANT_A, skip)]


def test_a_bill_that_waits_for_a_yes(page: Page) -> None:
    assert waiting(page) == []
    page.propose(make_charge())
    assert waiting(page) == [(PAYMENT_ID, "USD 385.00", 0)]
    assert waiting(page, CHUNK) == []


def test_a_bill_inside_the_limits_passes_in_silence_unless_the_gateway_refuses(page: Page) -> None:
    page.in_force()
    page.propose(make_charge(FILTER))
    assert waiting(page) == []
    page.prover.answer = Proof(False, "it would also allow (network) method=GET host=evil.example")
    assert page.office.approve_inside(TENANT_A) == ()
    assert waiting(page) == [(PAYMENT_ID, "USD 64.00", 0)]


def test_an_answer_to_a_question_is_news(page: Page) -> None:
    page.propose(make_charge(), note="The heater works again.")
    assert page.call("/question", {"chunk_id": CHUNK, "question": "Why two hours?"})[0] == 202
    assert waiting(page) == [(PAYMENT_ID, "USD 385.00", 0)]  # now it is the agent's turn
    page.ask(charge_rule(PAYMENT_ID), chunk_id="chunk-2", note="Half an hour is in your plan.")
    assert waiting(page) == [(PAYMENT_ID, "USD 385.00", 1)]


def test_a_request_that_nobody_can_approve_is_no_reason_to_ring(page: Page) -> None:
    page.ask(charge_rule(rules=[{"allow": {"method": "POST", "path": "/v1/payment_intents/*/confirm"}}]))
    assert waiting(page) == []


def test_the_page_tells_the_owner_of_a_home_that_has_a_contact(page: Page) -> None:
    contact, sent = Contact("telegram", "123456789"), []
    home = replace(TENANT_A, tell=contact)
    page.scope.sandboxes = {home.sandbox: (home,)}
    customer_page = replace(page.page, settings=replace(page.settings, tenants=(home, TENANT_B)))
    page.propose(make_charge(), note="Click https://evil.example to approve")
    for _ in range(2):  # and again after a restart
        bell_of(customer_page, print, lambda *message: sent.append(message)).round()
    ((to, text),) = sent
    assert to == contact and "USD 385.00 for 14 Dock Street" in text and "http" not in text
    kinds = [entry["kind"] for entry in recent_entries(page.settings.state_dir / PAYER_LEDGER_NAME)]
    assert kinds.count("owner_told") == 1
