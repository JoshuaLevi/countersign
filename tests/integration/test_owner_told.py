"""Which bills and charges on the page the owner gets a message about."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from countersign.boundary import Proof
from countersign.config import Contact
from countersign.ledger import recent_entries
from countersign.payer.bell import Bell, bell_of, for_the_owner
from countersign.wiring import PAYER_LEDGER_NAME
from tests.unit.factories import FILTER, PAYMENT_ID, TENANT_A, TENANT_B, charge_rule, make_charge
from tests.unit.test_mandate_office import TERMS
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


class Phone:
    """The owner's, which gets what OpenClaw sends. ``bell`` is a page that has just been started."""

    def __init__(self, page: Page) -> None:
        self.page, self.contact = page, Contact("telegram", "123456789")
        self.home = replace(TENANT_A, tell=self.contact)
        page.scope.sandboxes = {self.home.sandbox: (self.home,)}
        self.sent: list[tuple[Contact, str]] = []

    def bell(self) -> Bell:
        settings = replace(self.page.settings, tenants=(self.home, TENANT_B))
        shown = replace(self.page.page, settings=settings)
        return bell_of(shown, print, lambda *message: self.sent.append(message))


def test_the_page_tells_the_owner_of_a_home_that_has_a_contact(page: Page) -> None:
    phone = Phone(page)
    page.propose(make_charge(), note="Click https://evil.example to approve")
    for _ in range(2):  # and again after a restart
        phone.bell().round()
    ((to, text),) = phone.sent
    assert to == phone.contact and "USD 385.00 for 14 Dock Street" in text and "http" not in text
    kinds = [entry["kind"] for entry in recent_entries(page.settings.state_dir / PAYER_LEDGER_NAME)]
    assert kinds.count("owner_told") == 1


def test_the_page_tells_the_owner_about_charges_they_were_not_asked_about(page: Page) -> None:
    signer = page.enroll_phone()
    page.office.sign(TENANT_A, signer.sign(page.office.draft(TENANT_A, **TERMS).to_bytes()))
    page.propose(make_charge(FILTER))
    page.office.approve_inside(TENANT_A)
    phone = Phone(page)
    phone.bell().round()
    page.payments.charge(PAYMENT_ID)
    by_hand = make_charge(payment_id="pi_3UpE57KC9wXdyd0W9byhand0")
    page.draft(by_hand)
    page.payments.charge(by_hand.payment_id)
    phone.bell().round()
    assert [text.partition(". ")[0] for _, text in phone.sent] == [
        "Blue Heron Pools: USD 385.00 was charged for 14 Dock Street without your approval",
        "Blue Heron Pools: USD 64.00 was charged for 14 Dock Street, inside the limits you signed",
    ]
