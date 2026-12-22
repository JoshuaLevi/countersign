"""A charge without its own signature: limits, budget, boundary, and the guard's second look."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, BrokenBarrierError
from typing import Any

import pytest

from countersign.boundary import BoundaryError, Proof
from countersign.charges import ChargeItem
from countersign.decisions import decide_approval
from countersign.spend import SPEND_LEDGER_NAME, SpendError
from countersign.storage import Refusal
from countersign.verdicts import Refused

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
from .worlds import CHUNK, TOKEN, FakeProver, World

pytestmark = pytest.mark.unit

SMALL = make_charge(FILTER)
REPAIR = make_charge(IGNITER)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_without_a_permission_a_small_charge_is_simply_not_signed(world: World) -> None:
    world.propose(SMALL)
    assert world.approve().code == "not_signed" and world.prover.calls == []


def test_a_small_charge_inside_the_permission_passes_without_a_question(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    decision = world.approve()
    assert (decision.allowed, decision.code) == (True, "within_mandate")
    assert "USD 64.00 of USD 250.00 used this month" in decision.reason and "proven inside" in decision.reason
    boundary, candidate = world.prover.calls[0]
    assert "card_charges" in boundary["network_policies"]
    rule = candidate["network_policies"][f"charge_{PAYMENT_ID[-8:]}"]
    assert rule["endpoints"][0]["rules"][0]["allow"]["path"] == f"/v1/payment_intents/{PAYMENT_ID}/confirm"
    # The proposal names one program; the proof is made for all of them (a wider claim).
    assert [binary["path"] for binary in rule["binaries"]] == list(world.settings.agent_binaries)


def test_a_repair_is_outside_and_the_customer_is_asked(world: World) -> None:
    world.allow_in_advance()
    world.propose(REPAIR)
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "outside_mandate")
    assert "customer has not signed" in decision.reason and "USD 100.00 allowed in one day" in decision.reason
    assert world.book.ticket(PAYMENT_ID) is None and world.prover.calls == []
    world.sign(REPAIR)
    assert world.approve().code == "payer_signed"


def test_judging_the_same_charge_twice_counts_it_once(world: World) -> None:
    mandate = world.allow_in_advance()
    world.propose(SMALL)
    assert world.approve().allowed and world.approve().allowed
    assert len(world.book.passed(mandate)) == 1


def test_a_bill_cut_in_pieces_does_not_get_past_the_day(world: World) -> None:
    """One visit of USD 192 as three visits of USD 64, each with a name the agent made up."""
    world.allow_in_advance()
    codes = []
    for number, visit in enumerate(("2026-12-18", "2026-12-18.", "2026-12-18_")):
        world.propose(make_charge(FILTER, payment_id=f"{PAYMENT_ID}{number}", visit=visit), chunk_id=f"c-{number}")
        codes.append(world.approve(chunk_id=f"c-{number}").code)
    assert codes == ["within_mandate", "outside_mandate", "outside_mandate"]


class SlowProver(FakeProver):
    """Holds a charge until a second one has come this far too, or for as long as that would take."""

    def __init__(self) -> None:
        super().__init__()
        self._both = Barrier(2, timeout=0.3)

    def check(self, boundary: Any, candidate: Any) -> Proof:
        with suppress(BrokenBarrierError):
            self._both.wait()
        return super().check(boundary, candidate)


def test_two_charges_at_the_same_moment_cannot_both_take_what_is_left_of_the_day(world: World) -> None:
    """Each fits on its own, USD 64 of USD 100. Together they do not."""
    mandate = world.allow_in_advance()
    world.propose(SMALL)
    world.propose(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID, visit="2026-12-19"), chunk_id="chunk-2")
    authority = replace(world.authority, mandates=replace(world.gate, prover=SlowProver()))
    with ThreadPoolExecutor(2) as at_once:
        judged = at_once.map(
            lambda chunk: decide_approval(authority, TENANT_A.sandbox, chunk, TOKEN).code, (CHUNK, "chunk-2")
        )
        assert sorted(judged) == ["outside_mandate", "within_mandate"]
    assert len(world.book.passed(mandate)) == 1


def test_the_month_runs_out(world: World) -> None:
    world.allow_in_advance(monthly=12_000)
    world.propose(SMALL)
    assert world.approve().allowed
    second = make_charge(FILTER, payment_id=OTHER_PAYMENT_ID, visit="2026-12-20")
    world.now += timedelta(days=1)
    world.propose(second, chunk_id="chunk-2")
    decision = world.approve(chunk_id="chunk-2")
    assert decision.code == "outside_mandate" and "USD 56.00 of USD 120.00" in decision.reason
    world.now += timedelta(days=10)  # January
    assert world.approve(chunk_id="chunk-2").allowed


def test_a_new_permission_does_not_give_the_month_back(world: World) -> None:
    world.allow_in_advance(monthly=12_000)
    world.propose(SMALL)
    assert world.approve().allowed
    world.store.withdraw(TENANT_A.name)
    world.now += timedelta(days=1)
    world.allow_in_advance(monthly=12_000, mandate_id="m-2")
    world.propose(make_charge(FILTER, payment_id=OTHER_PAYMENT_ID, visit="2026-12-20"), chunk_id="chunk-2")
    assert world.approve(chunk_id="chunk-2").code == "outside_mandate"


def test_after_a_no_a_smaller_bill_for_the_same_visit_is_a_question_again(world: World) -> None:
    world.allow_in_advance()
    world.refusals.add(TENANT_A.name, Refusal(OTHER_PAYMENT_ID, CARD_A.customer, SMALL.visit, "2026-12-21T10:00:00Z"))
    world.propose(SMALL)
    decision = world.approve()
    assert decision.code == "outside_mandate" and "an earlier bill for visit 2026-12-18 was refused" in decision.reason
    world.sign(SMALL)  # they can still change their mind, by signing
    assert world.approve().code == "payer_signed"
    elsewhere = make_charge(FILTER, payment_id=OTHER_PAYMENT_ID[:-1] + "z", visit="2026-12-19")
    world.propose(elsewhere, chunk_id="chunk-2")
    assert world.approve(chunk_id="chunk-2").allowed  # another visit is another matter


def test_a_no_about_an_earlier_card_says_nothing_about_this_one(world: World) -> None:
    world.allow_in_advance()
    world.refusals.add(TENANT_A.name, Refusal(OTHER_PAYMENT_ID, "cus_BeforeThis000", SMALL.visit, "2026-12-01T10:00:00Z"))
    world.propose(SMALL)
    assert world.approve().allowed


def test_a_refused_payment_never_passes_even_when_its_visit_is_unknown(world: World) -> None:
    """Stripe was away when the owner said no, so the draft is still there and nobody knows its visit."""
    world.allow_in_advance()
    world.refusals.add(TENANT_A.name, Refusal(PAYMENT_ID, "", "", "2026-12-21T10:00:00Z"))
    world.propose(SMALL)
    assert world.approve().code == "outside_mandate"
    theirs = world.allow_in_advance(card=CARD_B, tenant=TENANT_B, phone=world.phone_b)
    assert world.standing.outside(theirs, make_charge(FILTER, card=CARD_B)) == ()  # another owner's no is not theirs


def test_when_refusals_cannot_be_read_everything_is_a_question(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    (world.state / "refusals").mkdir()
    (world.state / "refusals" / f"{TENANT_A.name}.json").write_text("{")
    assert world.approve().code == "storage_error"


def test_an_agent_that_got_more_access_has_to_ask_again(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    world.prover.answer = Proof(False, "it would also allow (network) method=GET host=pypi.org")
    decision = world.approve()
    assert decision.code == "outside_boundary" and "pypi.org" in decision.reason
    assert world.book.ticket(PAYMENT_ID) is None


def test_a_sandbox_without_the_guard_is_never_inside(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    world.policies.policy = {k: v for k, v in world.policies.policy.items() if k != "network_middlewares"}
    decision = world.approve()
    assert decision.code == "outside_boundary" and "charge-guard" in decision.reason
    assert world.prover.calls == []


def test_a_swapped_or_missing_boundary_is_refused(world: World) -> None:
    mandate = world.allow_in_advance()
    world.propose(SMALL)
    path = world.state / "boundaries" / f"{mandate.boundary_sha256}.json"
    path.write_text(path.read_text().replace("/v1/payment_intents/*/confirm", "/v1/**"))
    assert "not the one the customer signed" in world.approve().reason
    path.unlink()
    assert "not on file" in world.approve().reason and world.prover.calls == []


def test_a_policy_that_cannot_be_read_is_refused(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    world.policies.error = BoundaryError("could not read the effective policy of home-a")
    assert world.approve().code == "not_proven"


def test_no_answer_from_the_prover_is_a_question_and_not_an_accusation(world: World) -> None:
    """A busy machine says nothing about the agent, so the owner is not told that it can do more."""
    world.allow_in_advance()
    world.propose(SMALL)
    world.prover.answer = Proof(False, "the prover could not decide: timeout", decided=False)
    decision = world.approve()
    assert (decision.allowed, decision.code) == (False, "not_proven")
    assert "it is not proven that the agent of 14 Dock Street stays inside" in decision.reason
    assert "timeout" in decision.reason and "can do more" not in decision.reason
    assert world.book.ticket(PAYMENT_ID) is None


def test_a_permission_signed_by_someone_else_does_not_count(world: World) -> None:
    world.allow_in_advance(phone=world.phone_b)
    world.propose(SMALL)
    decision = world.approve()
    assert decision.code == "mandate_invalid" and "not on file" in decision.reason


def test_a_forged_permission_does_not_count(world: World) -> None:
    """The right device is named, but its key never signed these limits."""
    world.allow_in_advance()
    world.propose(SMALL)
    signed = world.store.signed(TENANT_A.name)
    assert signed is not None
    wider = replace(signed.mandate, daily_minor=99_000, monthly_minor=99_000)
    for forged in (
        replace(signed.envelope, statement=wider.to_bytes()),
        replace(signed.envelope, signature=world.phone_b.sign(signed.envelope.statement).signature),
    ):
        world.store.put_signed(TENANT_A.name, forged)
        decision = world.approve()
        assert decision.code == "mandate_invalid" and "does not check out" in decision.reason
        assert confirmed(world) == "mandate_invalid"


def test_a_permission_that_cannot_be_read_does_not_count(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    (world.state / "mandates" / f"{TENANT_A.name}.json").write_text("{")
    assert world.approve().code == "mandate_invalid"


def test_what_cannot_be_written_down_does_not_pass(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(*_: Any) -> None:
        raise SpendError("the spend record could not be written: no space left")

    world.allow_in_advance()
    world.propose(SMALL)
    monkeypatch.setattr(type(world.book), "record", full_disk)
    decision = world.approve()
    assert decision.code == "spend_record" and "no space left" in decision.reason


def test_a_removed_device_takes_its_permission_with_it(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    world.keys.remove(TENANT_A.name, world.phone_a.key_id())
    assert world.approve().code == "mandate_invalid"


def test_another_customers_permission_does_not_count(world: World) -> None:
    world.allow_in_advance(card=CARD_B)  # filed under 14 Dock Street, but it is about 3 Ferry Lane
    world.propose(SMALL)
    decision = world.approve()
    assert decision.code == "mandate_invalid" and "another customer" in decision.reason


def test_an_expired_or_withdrawn_permission_covers_nothing(world: World) -> None:
    world.allow_in_advance(days=7)
    world.propose(SMALL)
    world.now += timedelta(days=8)
    assert world.approve().code == "outside_mandate"
    assert world.store.withdraw(TENANT_A.name) == "m-1"
    assert world.approve().code == "not_signed"


def test_a_damaged_spend_record_stops_everything_without_a_signature(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    assert world.approve().allowed
    ledger = world.state / SPEND_LEDGER_NAME
    ledger.write_text(ledger.read_text().replace("6400", "1", 1))
    decision = world.approve()
    assert decision.code == "spend_record" and "damaged" in decision.reason
    world.sign(SMALL)
    assert world.approve().code == "payer_signed"


# --- the guard asks again, at the moment of the charge ----------------------------------


def confirmed(world: World, charge: object = SMALL, sandbox: str = TENANT_A.sandbox) -> str:
    try:
        return world.standing.confirmed(TENANT_A, sandbox, charge).mandate_id  # type: ignore[arg-type]
    except Refused as refused:
        return refused.code


def test_the_guard_accepts_what_passed_the_gateway(world: World) -> None:
    world.allow_in_advance()
    assert confirmed(world) == "not_signed"  # inside the limits, but the gateway never passed it
    world.propose(SMALL)
    assert world.approve().allowed
    assert confirmed(world) == "m-1"


def test_the_guard_refuses_a_charge_that_changed_or_moved(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    assert world.approve().allowed
    assert confirmed(world, make_charge(FILTER, description="Something else")) == "charge_changed"
    assert confirmed(world, sandbox="scratch") == "wrong_ticket"


def test_withdrawing_stops_a_charge_that_already_passed_the_gateway(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    assert world.approve().allowed
    world.store.withdraw(TENANT_A.name)
    assert confirmed(world) == "not_signed"


def test_approvals_cannot_be_saved_up_for_another_day(world: World) -> None:
    """Let through on the last day of the month, charged on the first of the next: that would be two months in one."""
    world.now = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    world.allow_in_advance(monthly=10_000)
    world.propose(SMALL)
    assert world.approve().allowed and confirmed(world) == "m-1"
    world.now += timedelta(minutes=9, seconds=59)
    assert confirmed(world) == "m-1"
    world.now += timedelta(seconds=1)
    assert confirmed(world) == "old_approval"
    assert world.approve().allowed and confirmed(world) == "m-1"  # let through again, and counted in January
    hundred = make_charge((ChargeItem("Filter cartridge", 10_000),), payment_id=OTHER_PAYMENT_ID, visit="2026-12-31")
    world.propose(hundred, chunk_id="chunk-2")
    assert "USD 36.00 of USD 100.00" in world.approve(chunk_id="chunk-2").reason


def test_a_no_also_stops_what_had_already_passed_the_gateway(world: World) -> None:
    world.allow_in_advance()
    world.propose(SMALL)
    assert world.approve().allowed
    world.refusals.add(TENANT_A.name, Refusal(PAYMENT_ID, CARD_A.customer, SMALL.visit, "2026-12-21T10:06:00Z"))
    assert confirmed(world) == "outside_mandate"


def test_a_charge_that_passed_does_not_outlive_the_permission(world: World) -> None:
    mandate = world.allow_in_advance(days=7)
    world.now += timedelta(days=7, seconds=-1)
    world.propose(SMALL)
    assert world.approve().allowed and confirmed(world) == mandate.mandate_id
    world.now += timedelta(seconds=2)
    assert confirmed(world) == "outside_mandate"


def test_one_customers_permission_never_reaches_another_card(world: World) -> None:
    world.allow_in_advance()
    foreign = make_charge(FILTER, card=CARD_B)
    world.propose(foreign, sandbox=TENANT_B.sandbox)
    assert world.approve(sandbox=TENANT_B.sandbox).code == "not_signed"
    assert CARD_A.customer != CARD_B.customer
