"""The owner's side of a standing permission: draft, show, sign, withdraw, use."""

from __future__ import annotations

import dataclasses
import json
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign import storage
from countersign.boundary import BoundaryError, Proof, boundary_for, load_boundary
from countersign.cards import CardStore
from countersign.ledger import Ledger, verify
from countersign.mandate_office import MandateOffice, MandateOfficeError, describe_boundary
from countersign.mandates import Mandate
from countersign.signing import SoftwareSigner, b64url_encode

from .factories import (
    CARD_A,
    CARD_B,
    FILTER,
    IGNITER,
    OTHER_PAYMENT_ID,
    PAYMENT_ID,
    TENANT_A,
    make_charge,
)
from .test_approvals import Desk
from .worlds import CHUNK, TOKEN

pytestmark = pytest.mark.unit

TERMS = {"daily_minor": 10_000, "monthly_minor": 25_000, "days": 30}


class Office(Desk):
    def __init__(self, state: Path, **overrides: Any) -> None:
        super().__init__(state, **overrides)
        self.office = MandateOffice(
            gate=self.gate, drafts=self.drafts, gateway=self.gateway, pending=self.service.pending,
            sandboxes_of=self.sandboxes_of, ledger=Ledger(self.ledger_path), new_id=self._new_id,
        )  # fmt: skip

    def _new_id(self) -> str:
        """The first is ``m-test``; a permission never gets the name of an earlier one."""
        self.permissions = getattr(self, "permissions", 0) + 1
        return "m-test" if self.permissions == 1 else f"m-test{self.permissions}"

    def in_force(self, **terms: Any) -> Mandate:
        draft = self.office.draft(TENANT_A, **{**TERMS, **terms})
        return self.office.sign(TENANT_A, self.phone_a.sign(draft.to_bytes()))

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.records()]


@pytest.fixture
def desk(tmp_path: Path) -> Office:
    return Office(tmp_path)


def test_a_draft_names_the_card_the_limits_and_a_boundary_stored_under_its_hash(desk: Office) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    assert (draft.mandate_id, draft.card, draft.customer) == ("m-test", CARD_A.label, CARD_A.customer)
    assert (draft.daily_minor, draft.monthly_minor, draft.currency) == (10_000, 25_000, "usd")
    stored = load_boundary(desk.state, draft.boundary_sha256)
    assert stored == boundary_for(desk.policies.policy, desk.settings)
    assert desk.store.draft(TENANT_A.name) == draft and desk.standing.in_force(TENANT_A) is None
    # Each of the customer's sandboxes was proven inside the boundary before it is shown.
    assert [candidate for _, candidate in desk.prover.calls] == [desk.policies.policy] * 2


def test_no_draft_without_a_sandbox_or_when_a_sandbox_is_already_outside(desk: Office) -> None:
    desk.prover.answer = Proof(False, "it would also allow (network) method=GET host=evil.example")
    with pytest.raises(MandateOfficeError, match="already outside the boundary"):
        desk.office.draft(TENANT_A, **TERMS)
    desk.scope.sandboxes = {}
    with pytest.raises(MandateOfficeError, match="no sandbox"):
        desk.office.draft(TENANT_A, **TERMS)
    assert desk.store.draft(TENANT_A.name) is None


@pytest.mark.parametrize("terms", [{"days": 0}, {"daily_minor": 30_000}, {"monthly_minor": 0}])
def test_terms_that_make_no_sense_are_refused(desk: Office, terms: dict[str, int]) -> None:
    with pytest.raises(MandateOfficeError, match="could not be drafted"):
        desk.office.draft(TENANT_A, **{**TERMS, **terms})


def test_no_draft_for_a_sandbox_without_the_guard(desk: Office) -> None:
    desk.policies.policy = {**desk.policies.policy, "network_middlewares": {}}
    with pytest.raises(MandateOfficeError, match="charge-guard"):
        desk.office.draft(TENANT_A, **TERMS)


def test_the_owners_device_puts_the_draft_in_force(desk: Office) -> None:
    mandate = desk.in_force()
    assert desk.standing.in_force(TENANT_A) == mandate and desk.store.draft(TENANT_A.name) is None
    assert desk.kinds() == ["mandate_drafted", "mandate_signed"] and verify(desk.ledger_path).ok


def test_signing_something_else_or_with_another_device_is_refused(desk: Office) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    wider = dataclasses.replace(draft, monthly_minor=99_999_900)
    with pytest.raises(MandateOfficeError, match="not the standing permission that was shown"):
        desk.office.sign(TENANT_A, desk.phone_a.sign(wider.to_bytes()))
    for stranger in (SoftwareSigner.generate(), desk.phone_b):
        with pytest.raises(MandateOfficeError, match="not set up"):
            desk.office.sign(TENANT_A, stranger.sign(draft.to_bytes()))
    signed = desk.phone_a.sign(draft.to_bytes())
    forged = dataclasses.replace(signed, signature=signed.signature[::-1])
    with pytest.raises(MandateOfficeError, match="not accepted"):
        desk.office.sign(TENANT_A, forged)
    assert desk.standing.in_force(TENANT_A) is None
    desk.office.decline(TENANT_A)
    with pytest.raises(MandateOfficeError, match="no standing permission waiting"):
        desk.office.sign(TENANT_A, signed)
    assert desk.kinds() == ["mandate_drafted", "mandate_declined"]


def test_a_draft_for_a_card_that_is_no_longer_on_file_waits_for_nobody(desk: Office) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    CardStore(desk.state).save((dataclasses.replace(CARD_A, payment_method=CARD_B.payment_method), CARD_B))
    assert desk.office.view(TENANT_A)["draft"] is None
    with pytest.raises(MandateOfficeError, match="no standing permission waiting"):
        desk.office.sign(TENANT_A, desk.phone_a.sign(draft.to_bytes()))
    assert desk.standing.in_force(TENANT_A) is None
    # A new draft is for the new card, and that one can be signed.
    assert desk.in_force() == desk.standing.in_force(TENANT_A)


def test_withdrawing_needs_no_signature_and_ends_the_permission(desk: Office) -> None:
    desk.in_force()
    assert desk.office.withdraw(TENANT_A) == "m-test" and desk.standing.in_force(TENANT_A) is None
    assert desk.office.withdraw(TENANT_A) is None
    assert desk.kinds().count("mandate_withdrawn") == 1


def test_the_page_sees_the_draft_and_then_what_is_left_this_month(desk: Office) -> None:
    draft = desk.office.draft(TENANT_A, **TERMS)
    view = desk.office.view(TENANT_A)
    assert view["active"] is None and view["draft"]["statement"] == b64url_encode(draft.to_bytes())
    assert view["draft"]["boundary"]["fingerprint"] == draft.boundary_sha256[:12]
    rules = {item["rule"]: item["plain"] for item in view["draft"]["boundary"]["rules"]}
    assert rules["POST /v1/payment_intents/*/confirm"].startswith("charge a draft")
    assert all(rules.values()) and len(rules) == 4
    desk.office.sign(TENANT_A, desk.phone_a.sign(draft.to_bytes()))
    desk.propose(make_charge(FILTER))
    ((approved),) = desk.office.approve_inside(TENANT_A)
    active = desk.office.view(TENANT_A)["active"]
    assert approved.payment_id == PAYMENT_ID
    assert (active["used"], active["left"], active["monthly"]) == ("USD 64.00", "USD 186.00", "USD 250.00")
    assert (active["daily"], active["expired"]) == ("USD 100.00", False)
    assert [item["total"] for item in active["charges"]] == ["USD 64.00"]
    assert desk.office.view(TENANT_A)["draft"] is None


def test_the_owner_is_told_why_a_charge_is_not_covered(desk: Office) -> None:
    assert desk.office.assess(TENANT_A, make_charge()) is None
    desk.in_force()
    assert desk.office.assess(TENANT_A, make_charge(FILTER)) == {"inside": True, "reasons": []}
    outside = desk.office.assess(TENANT_A, make_charge(IGNITER))
    assert outside is not None and not outside["inside"] and "more than the USD 100.00" in outside["reasons"][0]


def test_a_bill_that_does_not_fit_today_goes_through_tomorrow_unless_the_owner_said_no(desk: Office) -> None:
    desk.in_force()
    desk.propose(make_charge(FILTER))
    assert len(desk.office.approve_inside(TENANT_A)) == 1
    desk.propose(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID, visit="2026-12-19"), chunk_id="chunk-2")
    assert desk.office.approve_inside(TENANT_A) == ()
    verdict = desk.office.about(TENANT_A, desk.waiting())
    assert verdict is not None and verdict["reasons"] == [
        "USD 64.00 is more than what is left today (USD 36.00 of USD 100.00)"
    ]
    desk.now += timedelta(days=1)
    (approved,) = desk.office.approve_inside(TENANT_A)
    assert approved.payment_id == OTHER_PAYMENT_ID and approved.today_only


def test_a_permission_that_ran_out_before_it_was_signed_is_not_put_in_force(desk: Office) -> None:
    draft = desk.office.draft(TENANT_A, **{**TERMS, "days": 1})
    desk.now += timedelta(days=1, seconds=1)
    with pytest.raises(MandateOfficeError, match="already run out"):
        desk.office.sign(TENANT_A, desk.phone_a.sign(draft.to_bytes()))
    assert desk.standing.in_force(TENANT_A) is None and desk.kinds() == ["mandate_drafted"]


def test_a_permission_withdrawn_while_the_office_drafts_a_new_one_stays_withdrawn(
    desk: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page and the command line are two processes that change the same small file."""
    desk.in_force()
    read, turns = storage.read_json, [threading.Event(), threading.Event()]

    def slow(path: Path) -> Any:
        doc = read(path)
        if threading.current_thread().name == "office" and path.name == f"{TENANT_A.name}.json":
            turns[0].set()  # the office has read the old permission; now the owner takes it back
            turns[1].wait(1.0)
        return doc

    monkeypatch.setattr(storage, "read_json", slow)
    office = threading.Thread(target=lambda: desk.office.draft(TENANT_A, **TERMS), name="office")
    office.start()
    assert turns[0].wait(5)
    owner = threading.Thread(target=lambda: desk.office.withdraw(TENANT_A))
    owner.start()
    owner.join(0.2)
    turns[1].set()
    office.join(5)
    owner.join(5)
    assert desk.standing.in_force(TENANT_A) is None and desk.store.draft(TENANT_A.name) is not None


def test_the_clerk_asks_the_gateway_only_for_charges_that_fit(desk: Office) -> None:
    desk.propose(make_charge(FILTER))
    assert desk.office.approve_inside(TENANT_A) == () and desk.gateway.approved == []
    desk.in_force()
    desk.propose(make_charge(IGNITER, payment_id=OTHER_PAYMENT_ID), chunk_id="chunk-2", program="/usr/bin/curl")
    (approved,) = desk.office.approve_inside(TENANT_A)
    assert desk.gateway.approved == [(TENANT_A.sandbox, CHUNK, TOKEN)]
    assert (approved.chunk_id, approved.payment_id, approved.policy_version) == (CHUNK, PAYMENT_ID, 7)
    assert desk.records()[-1][0] == "mandate_charge" and desk.records()[-1][1]["total"] == "USD 64.00"


def test_the_clerk_reads_a_charge_outside_the_limits_once_until_something_can_have_changed(desk: Office) -> None:
    """A bill may wait on the owner's phone for hours. That must not cost a question to Stripe every two seconds."""
    desk.in_force()
    desk.propose(make_charge(IGNITER))
    for _ in range(50):
        assert desk.office.approve_inside(TENANT_A) == ()
    assert desk.payments.asked == 1
    desk.now += timedelta(days=1)  # a new day: there is room again
    for _ in range(50):
        desk.office.approve_inside(TENANT_A)
    assert desk.payments.asked == 2
    desk.office.withdraw(TENANT_A)
    desk.in_force(daily_minor=50_000, monthly_minor=50_000)
    assert [approved.payment_id for approved in desk.office.approve_inside(TENANT_A)] == [PAYMENT_ID]


def test_trouble_with_the_records_is_not_remembered_as_outside_the_limits(desk: Office) -> None:
    desk.in_force()
    desk.propose(make_charge(FILTER))
    spend = desk.state / "ledger-mandate.jsonl"
    spend.write_text("not a record\n")
    assert desk.office.approve_inside(TENANT_A) == ()
    spend.unlink()
    assert [approved.payment_id for approved in desk.office.approve_inside(TENANT_A)] == [PAYMENT_ID]


def test_after_a_refusal_the_clerk_asks_again_only_once_the_sandbox_has_changed(desk: Office) -> None:
    desk.in_force()
    desk.propose(make_charge(FILTER))
    desk.prover.answer = Proof(False, "it would also allow (network) host=evil.example")
    assert desk.office.approve_inside(TENANT_A) == ()
    desk.prover.answer = Proof(True, "")
    # Nothing about the sandbox changed, so asking again would only repeat the refusal.
    assert desk.office.approve_inside(TENANT_A) == () and desk.gateway.approved == []
    assert desk.kinds().count("mandate_charge_refused") == 1
    assert "evil.example" in dict(desk.records())["mandate_charge_refused"]["reason"]
    # The page must offer the decision to the owner after all.
    assert desk.office.about(TENANT_A, desk.waiting()) == {"inside": True, "reasons": [], "by_itself": False}
    # The host put the sandbox's policy right: now it is worth asking once more.
    desk.policies.policy = {**desk.policies.policy, "version": 1, "landlock": {"compatibility": "hard"}}
    assert [approved.chunk_id for approved in desk.office.approve_inside(TENANT_A)] == [CHUNK]


def test_a_refusal_because_the_machine_was_busy_is_tried_again_a_little_later(desk: Office) -> None:
    """Otherwise one slow moment turns a small bill into a question for the owner."""
    desk.in_force()
    desk.propose(make_charge(FILTER))
    desk.prover.answer = Proof(False, "the prover could not decide: timeout", decided=False)
    tried = []
    for _ in range(120):  # two minutes, a round every second
        assert desk.office.approve_inside(TENANT_A) == ()
        tried.append(desk.kinds().count("mandate_charge_refused"))
        desk.now += timedelta(seconds=1)
    assert [tried.index(times) for times in (1, 2, 3, 4)] == [0, 10, 30, 70]  # it waits longer every time
    assert desk.office.about(TENANT_A, desk.waiting()) == {"inside": True, "reasons": [], "by_itself": False}
    desk.prover.answer = Proof(True, "")
    desk.now += timedelta(minutes=2)
    assert [approved.chunk_id for approved in desk.office.approve_inside(TENANT_A)] == [CHUNK]


def test_waiting_between_two_tries_never_takes_longer_than_ten_minutes(desk: Office) -> None:
    desk.in_force()
    desk.propose(make_charge(FILTER))
    desk.prover.answer = Proof(False, "the prover could not run", decided=False)
    for _ in range(100):  # most of a day
        desk.office.approve_inside(TENANT_A)
        desk.now += timedelta(minutes=10)
    assert desk.kinds().count("mandate_charge_refused") == 100


def test_a_refusal_stands_while_the_sandbox_policy_cannot_be_read(desk: Office) -> None:
    desk.in_force()
    desk.propose(make_charge(FILTER))
    desk.policies.error = BoundaryError("the gateway did not answer")
    assert desk.office.approve_inside(TENANT_A) == ()
    assert desk.office.approve_inside(TENANT_A) == () and desk.gateway.approved == []
    assert desk.kinds().count("mandate_charge_refused") == 1


def test_a_permission_that_does_not_check_out_is_shown_as_a_problem_and_covers_nothing(desk: Office) -> None:
    desk.in_force()
    desk.keys.remove(TENANT_A.name, desk.phone_a.key_id())  # a lost phone
    desk.propose(make_charge(FILTER))
    assert desk.office.approve_inside(TENANT_A) == ()
    view = desk.office.view(TENANT_A)
    assert view["active"] is None and "the device it was signed with is not on file" in view["problem"]
    assert desk.office.assess(TENANT_A, make_charge(FILTER)) is None


def test_a_damaged_spend_record_covers_nothing_and_is_shown(desk: Office) -> None:
    desk.in_force()
    desk.propose(make_charge(FILTER))
    desk.office.approve_inside(TENANT_A)
    spend = next(desk.state.glob("ledger-mandate.jsonl"))
    entry = json.loads(spend.read_text())
    spend.write_text(json.dumps({**entry, "ts": "2026-11-01T00:00:00.000+00:00"}) + "\n")
    view = desk.office.view(TENANT_A)
    assert "damaged" in view["problem"] and view["active"]["left"] == "USD 0.00"
    assert not desk.office.assess(TENANT_A, make_charge(FILTER, payment_id=OTHER_PAYMENT_ID))["inside"]


def test_rules_without_a_known_reading_are_shown_raw() -> None:
    rule = {"endpoints": [{"rules": [{"allow": {"method": "DELETE", "path": "/x"}}]}, {"host": "pypi.org", "port": 443}]}
    assert describe_boundary({"network_policies": {"a": rule}}) == [
        {"rule": "DELETE /x", "plain": ""},
        {"rule": "any request to pypi.org:443", "plain": ""},
    ]
    assert describe_boundary({}) == []
