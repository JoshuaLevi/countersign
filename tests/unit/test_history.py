"""Every charge on a card, next to who said yes to it."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from countersign.enrolment import Devices
from countersign.history import NOBODY, SIGNED, STANDING, CardHistory, HistoryError, unsigned
from countersign.ledger import Ledger
from countersign.signing import SoftwareSigner
from countersign.spend import Ticket

from .factories import (
    CARD_A,
    CARD_B,
    FILTER,
    IGNITER,
    OTHER_PAYMENT_ID,
    PAYMENT_ID,
    TENANT_A,
    TENANT_B,
    make_charge,
)
from .test_approvals import Desk
from .worlds import CHUNK, OPENCLAW_SANDBOX

pytestmark = pytest.mark.unit


class Home(Desk):
    def __init__(self, state: Path) -> None:
        super().__init__(state)
        self.phone = SoftwareSigner.generate()
        self.log = Ledger(self.ledger_path)
        Devices(self.keys, self.log, self.clock).enroll(TENANT_A, self.phone.public_jwk(), "iPhone")
        self.history = CardHistory(self.payments, self.drafts, self.ledger_path, self.book)

    def pay(self) -> None:
        self.yes(self.phone)
        self.payments.charge(PAYMENT_ID)


@pytest.fixture
def home(tmp_path: Path) -> Home:
    return Home(tmp_path)


def test_a_signed_charge_names_the_device_that_signed(home: Home) -> None:
    home.propose(make_charge())
    assert home.history.lines(TENANT_A) == ()  # a draft is not a charge
    home.pay()
    (line,) = home.history.lines(TENANT_A)
    assert (line.payment_id, line.total, line.yes, line.by) == (PAYMENT_ID, "USD 385.00", SIGNED, "iPhone")
    assert (line.visit, line.description) == ("2026-12-18", make_charge().description)
    assert line.items == ("Hot-surface igniter kit", "Labor, 2 hours")
    assert unsigned(home.history.lines(TENANT_A)) == ()
    assert home.history.lines(TENANT_B) == ()


def test_a_charge_made_by_hand_shows_up_as_nobodys(home: Home) -> None:
    """The office, or anyone with the key, charges the card in Stripe's own dashboard."""
    home.draft(make_charge(IGNITER))
    home.payments.charge(PAYMENT_ID)
    (line,) = home.history.lines(TENANT_A)
    assert (line.yes, line.by) == (NOBODY, "") and unsigned((line,)) == (line,)
    assert line.to_view()["yes"] == "nobody" and line.to_view()["total"] == "USD 385.00"


def test_a_charge_of_another_size_than_was_signed_counts_as_nobodys(home: Home) -> None:
    home.propose(make_charge(FILTER))
    home.yes(home.phone)
    home.draft(make_charge(IGNITER))
    home.payments.charge(PAYMENT_ID)
    assert home.history.lines(TENANT_A)[0].yes == NOBODY


def test_a_signature_that_does_not_check_out_does_not_count(home: Home) -> None:
    home.propose(make_charge())
    home.pay()
    lines = home.ledger_path.read_text().splitlines()
    entry = json.loads(lines[-1])
    entry["record"]["key_id"] = "someone-else"
    home.ledger_path.write_text("\n".join([*lines[:-1], json.dumps(entry)]) + "\n")
    with pytest.raises(HistoryError, match="chain broken"):
        home.history.lines(TENANT_A)


def test_a_charge_inside_the_standing_permission_says_so(home: Home) -> None:
    mandate = home.allow_in_advance(phone=home.phone)
    signed = home.store.signed(TENANT_A.name)
    assert signed is not None
    record = {"tenant": TENANT_A.name, "mandate_id": mandate.mandate_id, **signed.envelope.to_dict()}
    home.propose(make_charge(FILTER), sandbox=OPENCLAW_SANDBOX)
    assert home.approve(OPENCLAW_SANDBOX).code == "within_mandate"
    home.payments.charge(PAYMENT_ID)
    # Without the customer's signature on the permission in the log, a ticket proves nothing.
    assert home.history.lines(TENANT_A)[0].yes == NOBODY
    home.log.append("mandate_signed", record)
    (line,) = home.history.lines(TENANT_A)
    assert (line.yes, line.by) == (STANDING, "iPhone")


def test_a_charge_nobody_can_read_is_still_listed(home: Home) -> None:
    home.draft(make_charge(), metadata={}, description="")
    home.payments.charge(PAYMENT_ID)
    (line,) = home.history.lines(TENANT_A)
    assert (line.yes, line.total, line.visit) == (NOBODY, "USD 385.00", "")


def test_a_heap_of_drafts_does_not_push_a_charge_off_the_page(home: Home) -> None:
    """An agent can draft as often as it likes. A charge nobody approved must stay in sight."""
    home.draft(make_charge(IGNITER))
    home.payments.charge(PAYMENT_ID)
    for number in range(250):
        home.draft(make_charge(FILTER, payment_id=f"pi_3UpE58KC9wXdyd0W{number:08d}"))
    assert [(line.payment_id, line.yes) for line in home.history.lines(TENANT_A)] == [(PAYMENT_ID, NOBODY)]


def test_only_this_customers_verified_signatures_count(home: Home) -> None:
    """The log is whole, but what it holds for this charge is a forgery, or another customer's."""
    charge = make_charge()
    home.draft(charge)
    home.payments.charge(PAYMENT_ID)
    real = home.phone.sign(home.statement(charge))
    forged = replace(real, signature=home.phone_b.sign(real.statement).signature)
    about = {"payment_id": PAYMENT_ID, "chunk_id": CHUNK}
    for tenant, envelope in ((TENANT_A, forged), (TENANT_B, real)):
        home.log.append("signature", {"tenant": tenant.name, **about, **envelope.to_dict()})
        assert home.history.lines(TENANT_A)[0].yes == NOBODY
    home.log.append("signature", {"tenant": TENANT_A.name, **about, **real.to_dict()})
    assert home.history.lines(TENANT_A)[0].yes == SIGNED


def test_a_ticket_only_counts_for_the_same_charge_under_the_same_permission(home: Home) -> None:
    home.allow_in_advance(phone=home.phone)
    signed = home.store.signed(TENANT_A.name)
    assert signed is not None
    home.log.append("mandate_signed", {"tenant": TENANT_A.name, "mandate_id": "m-1", **signed.envelope.to_dict()})
    home.propose(make_charge(FILTER), sandbox=OPENCLAW_SANDBOX)
    assert home.approve(OPENCLAW_SANDBOX).code == "within_mandate"
    home.draft(make_charge(FILTER, description="Something else than what passed"))
    home.payments.charge(PAYMENT_ID)
    assert home.history.lines(TENANT_A)[0].yes == NOBODY
    other = make_charge(FILTER, payment_id=OTHER_PAYMENT_ID)
    home.book.record(Ticket("m-never-signed", TENANT_A.name, OPENCLAW_SANDBOX, "c-9", other))
    home.draft(other)
    home.payments.charge(OTHER_PAYMENT_ID)
    assert home.history.lines(TENANT_A)[0].yes == NOBODY


def test_a_charge_that_was_only_partly_taken_is_listed(home: Home) -> None:
    home.draft(make_charge(IGNITER), status="requires_capture", received_minor=5_000)
    assert [line.total for line in home.history.lines(TENANT_A)] == ["USD 50.00"]


def test_newest_first_and_only_this_customers(home: Home) -> None:
    home.draft(make_charge(IGNITER))
    home.draft(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID))
    home.draft(make_charge(FILTER, card=CARD_B, payment_id="pi_3UpE57KC9wXdyd0W9other00"))
    for payment in list(home.payments.known):
        home.payments.charge(payment)
    assert [line.payment_id for line in home.history.lines(TENANT_A)] == [OTHER_PAYMENT_ID, PAYMENT_ID]
    assert CARD_A.customer != CARD_B.customer


def test_no_answer_from_stripe_is_an_error_not_an_empty_list(home: Home) -> None:
    home.payments.down = True
    with pytest.raises(HistoryError, match="could not be read"):
        home.history.lines(TENANT_A)
