"""The cardholder's side of one charge: see it, sign it or refuse it, and the route closes again."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.approvals import ApprovalError, ApprovalService, Approved, Counter, PendingCharge
from countersign.gateway import GatewayError
from countersign.ledger import Ledger, verify
from countersign.signing import SoftwareSigner, b64url_decode, payer_key_from_jwk
from countersign.statements import ChargeStatement
from countersign.storage import Refusal, StorageError
from countersign.stripe.payments import CANCELED, WAITING
from countersign.verdicts import Refused

from .factories import (
    CARD_A,
    CARD_B,
    FILTER,
    OTHER_PAYMENT_ID,
    PAYMENT_ID,
    TENANT_A,
    TENANT_B,
    charge_rule,
    endpoint,
    make_charge,
    make_settings,
)
from .worlds import CHUNK, OPENCLAW_SANDBOX, TOKEN, World

pytestmark = pytest.mark.unit

NOTE = "The heater igniter was replaced on Friday; it is above your USD 100 limit."


class Desk(World):
    """The world plus the service behind the customer's page."""

    def __init__(self, state: Path, *, payments: Any = None, **overrides: Any) -> None:
        super().__init__(state, settings=replace(make_settings(state), **overrides), payments=payments)
        self.ledger_path = state / "ledger-payer.jsonl"
        self.waits: list[float] = []
        self.let_through = ""  # when the guard last let the charge out, as its log says
        counter = Counter(
            settings=self.settings, gateway=self.gateway, keys=self.keys, signatures=self.signatures,
            ledger=Ledger(self.ledger_path), sandboxes_of=self.sandboxes_of, clock=self.clock, sleep=self.pause,
        )  # fmt: skip
        self.service = ApprovalService(
            counter, drafts=self.drafts, refusals=self.refusals, let_through=lambda _: self.let_through
        )

    def pause(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += timedelta(seconds=seconds)

    def waiting(self) -> PendingCharge:
        (item,), refused = self.service.pending(TENANT_A)
        assert refused == ()
        return item

    def yes(self, phone: SoftwareSigner | None = None) -> Approved:
        statement = self.waiting().statement
        return self.service.submit(TENANT_A, (phone or self.phone_a).sign(statement.to_bytes()))

    def records(self) -> list[tuple[str, dict[str, Any]]]:
        entries = [json.loads(line) for line in self.ledger_path.read_text().splitlines()]
        return [(entry["kind"], entry["record"]) for entry in entries]


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def test_the_customer_sees_the_charge_as_stripe_has_it_next_to_the_agents_note(desk: Desk) -> None:
    desk.propose(make_charge(), note=NOTE)
    item = desk.waiting()
    view = item.to_view()
    assert (view["total"], view["payment_id"], view["agent_note"]) == ("USD 385.00", PAYMENT_ID, NOTE)
    shown = ChargeStatement.from_bytes(b64url_decode(view["statement"]))
    assert shown == item.statement and shown.charge == make_charge() and shown.review_token == TOKEN
    assert view["route"] == f"POST api.stripe.com/v1/payment_intents/{PAYMENT_ID}/confirm"


def test_requests_that_do_not_reach_stripe_are_not_the_customers_business(desk: Desk) -> None:
    desk.ask({"name": "docs", "endpoints": [{"host": "pypi.org", "port": 443, "protocol": "rest"}]})
    assert desk.service.pending(TENANT_A) == ((), ())


@pytest.mark.parametrize(
    "rule",
    [
        charge_rule(rules=[{"allow": {"method": "POST", "path": "/v1/payment_intents/*/confirm"}}]),
        {"name": "refund", "endpoints": [endpoint("POST", "/v1/refunds")], "binaries": [{"path": "/usr/bin/curl"}]},
    ],
)
def test_a_request_for_more_than_one_charge_cannot_be_signed(desk: Desk, rule: dict[str, Any]) -> None:
    desk.draft(make_charge())
    desk.ask(rule, note="so I do not have to ask each time")
    payable, (refused,) = desk.service.pending(TENANT_A)
    assert payable == () and "no signature can approve this" in refused.reason
    assert refused.to_view()["agent_note"] == "so I do not have to ask each time"


def test_a_request_without_a_waiting_draft_cannot_be_signed(desk: Desk) -> None:
    desk.ask(charge_rule())
    assert "there is no payment" in desk.service.pending(TENANT_A)[1][0].reason
    desk.draft(make_charge(card=CARD_B))  # somebody else's payment does not exist either
    assert "there is no payment" in desk.service.pending(TENANT_A)[1][0].reason
    desk.draft(make_charge())
    desk.payments.charge(PAYMENT_ID)
    assert "already been charged" in desk.service.pending(TENANT_A)[1][0].reason


def test_signing_files_the_signature_under_the_payment_and_opens_the_route(desk: Desk) -> None:
    rule = desk.propose(make_charge())
    approved = desk.yes()
    assert approved == Approved(TENANT_A.sandbox, CHUNK, rule["name"], 7, "hash7", PAYMENT_ID)
    assert desk.gateway.approved == [(TENANT_A.sandbox, CHUNK, TOKEN)]
    assert desk.evidence.signed(TENANT_A, PAYMENT_ID).statement.charge == make_charge()
    ((kind, record),) = desk.records()
    assert (kind, record["tenant"], record["payment_id"], record["total"]) == (
        "signature", TENANT_A.name, PAYMENT_ID, "USD 385.00",
    )  # fmt: skip
    assert {"scheme", "key_id", "statement", "signature", "chunk_id"} <= set(record)
    assert verify(desk.ledger_path).ok and desk.service.pending(TENANT_A) == ((), ())


def test_a_charge_that_changed_after_signing_is_refused_by_the_gateway(desk: Desk) -> None:
    desk.propose(make_charge())
    signed = desk.phone_a.sign(desk.waiting().statement.to_bytes())
    desk.draft(make_charge(FILTER))
    with pytest.raises(ApprovalError, match="the gateway refused.*not the one the customer signed"):
        desk.service.submit(TENANT_A, signed)
    assert desk.gateway.approved == []


def test_a_yes_that_crosses_another_route_is_asked_once_more(desk: Desk) -> None:
    """While the owner shows a face, the route of an earlier bill closes. OpenShell then wants a fresh yes."""
    desk.propose(make_charge())
    signed = desk.phone_a.sign(desk.waiting().statement.to_bytes())
    desk.gateway.rules_changed("a newer token")
    with pytest.raises(ApprovalError, match="Please approve this once more") as caught:
        desk.service.submit(TENANT_A, signed)
    assert "token" not in str(caught.value) and desk.gateway.approved == []
    desk.yes()
    assert desk.gateway.approved == [(TENANT_A.sandbox, CHUNK, "a newer token")]


def test_only_an_enrolled_device_of_this_customer_can_sign(desk: Desk) -> None:
    desk.propose(make_charge())
    for phone in (SoftwareSigner.generate(), desk.phone_b):
        with pytest.raises(ApprovalError, match="not set up"):
            desk.yes(phone)
    signed = desk.phone_a.sign(desk.waiting().statement.to_bytes())
    both = payer_key_from_jwk(desk.phone_a.public_jwk(), label="same phone", enrolled_at="t")
    desk.keys.enroll(TENANT_B.name, both)
    with pytest.raises(ApprovalError, match="someone else"):
        desk.service.submit(TENANT_B, signed)
    assert desk.gateway.approved == [] and desk.signatures.get(PAYMENT_ID) is None


def test_a_yes_that_comes_too_late_opens_nothing(desk: Desk) -> None:
    desk.propose(make_charge())
    signed = desk.phone_a.sign(desk.waiting().statement.to_bytes())
    desk.now += timedelta(seconds=601)
    with pytest.raises(ApprovalError, match="expired"):
        desk.service.submit(TENANT_A, signed)
    desk.now -= timedelta(seconds=601)
    desk.gateway.items.clear()
    with pytest.raises(ApprovalError, match="no longer waiting"):
        desk.service.submit(TENANT_A, signed)


def test_a_signature_is_only_filed_under_the_payment_that_was_asked_about(desk: Desk) -> None:
    """Otherwise one customer could overwrite the yes of another, whose charge would then be refused."""
    ours = make_charge()
    desk.propose(ours)
    desk.yes()
    filed = desk.signatures.get(PAYMENT_ID)
    desk.propose(make_charge(card=CARD_B, payment_id=OTHER_PAYMENT_ID), sandbox=TENANT_B.sandbox, chunk_id="chunk-b")
    about_ours = desk.statement(ours, tenant=TENANT_B, sandbox=TENANT_B.sandbox, chunk_id="chunk-b")
    with pytest.raises(ApprovalError, match="another payment"):
        desk.service.submit(TENANT_B, desk.phone_b.sign(about_ours))
    assert desk.signatures.get(PAYMENT_ID) == filed and desk.signatures.get(OTHER_PAYMENT_ID) is None


def test_a_signature_for_another_sandbox_or_a_wide_route_is_not_filed(desk: Desk) -> None:
    desk.propose(make_charge())
    elsewhere = desk.phone_a.sign(desk.statement(make_charge(), sandbox=OPENCLAW_SANDBOX))
    with pytest.raises(ApprovalError, match="no longer waiting"):
        desk.service.submit(TENANT_A, elsewhere)
    desk.ask(charge_rule(rules=[{"allow": {"method": "POST", "path": "/v1/**"}}]), chunk_id="wide")
    with pytest.raises(ApprovalError, match="no signature can approve this"):
        desk.service.submit(TENANT_A, desk.phone_a.sign(desk.statement(make_charge(), chunk_id="wide")))
    assert desk.signatures.get(PAYMENT_ID) is None and desk.gateway.approved == []


def test_a_signature_that_cannot_be_stored_opens_nothing(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: Any) -> None:
        raise StorageError("no space left")

    desk.propose(make_charge())
    monkeypatch.setattr(desk.signatures, "put", full)
    with pytest.raises(ApprovalError, match="could not be stored: no space left"):
        desk.yes()
    assert desk.gateway.approved == []


def test_garbage_is_refused(desk: Desk) -> None:
    with pytest.raises(ApprovalError, match="not accepted"):
        desk.service.submit(TENANT_A, desk.phone_a.sign(b"not a statement"))


def test_every_sandbox_of_the_customer_counts(desk: Desk) -> None:
    desk.propose(make_charge(), sandbox=OPENCLAW_SANDBOX)
    assert desk.waiting().statement.sandbox == OPENCLAW_SANDBOX
    assert desk.yes().sandbox == OPENCLAW_SANDBOX


def test_a_refusal_reaches_the_agent_and_withdraws_the_draft(desk: Desk) -> None:
    desk.propose(make_charge())
    desk.service.reject(TENANT_A, CHUNK, "Nobody asked me about this")
    assert desk.gateway.rejected == [(TENANT_A.sandbox, CHUNK, "Nobody asked me about this")]
    assert desk.payments.known[PAYMENT_ID].status == CANCELED
    assert desk.records() == [
        ("rejection", {"tenant": TENANT_A.name, "chunk_id": CHUNK, "payment_id": PAYMENT_ID,
                       "reason": "Nobody asked me about this", "draft": "withdrawn"})
    ]  # fmt: skip
    with pytest.raises(ApprovalError, match="no longer waiting"):
        desk.service.reject(TENANT_A, CHUNK, "again")


def test_a_no_is_kept_with_its_visit_before_anything_else_can_go_wrong(desk: Desk) -> None:
    desk.propose(make_charge())
    desk.gateway.down = True
    monkey = desk.gateway.proposals
    desk.gateway.proposals = lambda sandbox, status="pending": tuple(  # type: ignore[method-assign]
        item for item in desk.gateway.items if item.sandbox == sandbox
    )
    with pytest.raises(ApprovalError, match="could not record the refusal"):
        desk.service.reject(TENANT_A, CHUNK, "no")
    desk.gateway.proposals = monkey  # type: ignore[method-assign]
    assert desk.refusals.of(TENANT_A.name) == (Refusal(PAYMENT_ID, CARD_A.customer, "2026-12-18", "2026-12-21T10:05:00Z"),)
    assert desk.refusals.of(TENANT_B.name) == ()


def test_a_no_that_cannot_be_kept_is_not_passed_on_as_if_it_were(desk: Desk) -> None:
    desk.propose(make_charge())
    (desk.state / "refusals").write_text("a file where the folder should be")
    with pytest.raises(ApprovalError, match="could not be stored"):
        desk.service.reject(TENANT_A, CHUNK, "no")
    assert desk.gateway.rejected == [] and desk.payments.known[PAYMENT_ID].status == WAITING


def test_a_refusal_never_touches_another_customers_draft(desk: Desk) -> None:
    desk.draft(make_charge(card=CARD_B, payment_id=OTHER_PAYMENT_ID))
    desk.ask(charge_rule(OTHER_PAYMENT_ID))
    desk.service.reject(TENANT_A, CHUNK, "not mine")
    assert desk.payments.known[OTHER_PAYMENT_ID].status == WAITING


def test_a_refusal_stands_when_stripe_cannot_be_reached_or_there_is_no_single_charge(desk: Desk) -> None:
    desk.propose(make_charge())
    desk.payments.down = True
    desk.service.reject(TENANT_A, CHUNK, "no")
    assert "could not be read" in desk.records()[0][1]["draft"]
    assert [(no.payment_id, no.visit) for no in desk.refusals.of(TENANT_A.name)] == [(PAYMENT_ID, "")]
    desk.payments.down = False
    desk.ask(charge_rule(rules=[{"allow": {"method": "POST", "path": "/v1/**"}}]), chunk_id="wide")
    desk.service.reject(TENANT_A, "wide", "no")
    assert desk.records()[1][1]["draft"] == "none" and desk.payments.known[PAYMENT_ID].status == WAITING


def test_the_route_closes_as_soon_as_the_card_was_charged(desk: Desk) -> None:
    desk.propose(make_charge())
    approved = desk.yes()
    desk.payments.charge(PAYMENT_ID)
    desk.let_through = "2026-12-21T10:05:00.000+00:00"
    assert desk.service.close_route(TENANT_A, approved) == "used"
    assert desk.gateway.removed == [(TENANT_A.sandbox, approved.rule_name)] and desk.waits == []
    assert desk.records()[-1] == (
        "route_closed",
        {"tenant": TENANT_A.name, "payment_id": PAYMENT_ID, "rule_name": approved.rule_name, "outcome": "used"},
    )


@pytest.mark.parametrize("gone", ["withdrawn at Stripe", "not a payment of this card any more"])
def test_a_route_closes_when_its_bill_can_never_be_charged(desk: Desk, gone: str) -> None:
    desk.propose(make_charge())
    approved = desk.yes()
    if gone.startswith("withdrawn"):
        desk.payments.cancel(PAYMENT_ID)
    else:
        del desk.payments.known[PAYMENT_ID]
    assert desk.service.close_route(TENANT_A, approved) == "void"
    assert desk.gateway.removed == [(TENANT_A.sandbox, approved.rule_name)] and desk.waits == []


def test_a_route_that_is_not_used_closes_when_its_time_is_up_even_without_stripe(desk: Desk) -> None:
    desk.propose(make_charge())
    approved = desk.yes()
    desk.payments.down = True
    assert desk.service.close_route(TENANT_A, approved) == "expired"
    assert sum(desk.waits) >= desk.settings.route_ttl_seconds and len(desk.gateway.removed) == 1


def test_a_route_can_stay_open_for_a_day_and_hardly_ask_stripe_anything(tmp_path: Path) -> None:
    """The guard writes down every charge it lets out, so its log says when there is something to ask."""
    desk = Desk(tmp_path, route_ttl_seconds=86_400)
    desk.propose(make_charge())
    approved = desk.yes()
    before = desk.payments.asked
    assert desk.service.close_route(TENANT_A, approved) == "expired"
    assert sum(desk.waits) >= 86_400 and max(desk.waits) <= 1
    assert desk.payments.asked - before <= 290  # once in five minutes, in case the guard's log is lost


def test_a_route_opened_within_a_days_limit_closes_with_that_day(tmp_path: Path) -> None:
    desk = Desk(tmp_path, route_ttl_seconds=86_400)
    desk.propose(make_charge())
    approved = replace(desk.yes(), today_only=True)
    assert desk.service.close_route(TENANT_A, approved) == "expired"
    midnight = datetime(2026, 12, 22, tzinfo=UTC)
    assert midnight <= desk.now <= midnight + timedelta(seconds=1)


def test_a_charge_that_left_is_followed_until_stripe_has_it(desk: Desk) -> None:
    desk.propose(make_charge())
    approved = desk.yes()
    before = desk.payments.asked

    def pause(seconds: float) -> None:
        desk.pause(seconds)
        if len(desk.waits) == 60:
            desk.let_through = desk.now.isoformat()
        if len(desk.waits) == 63:
            desk.payments.charge(PAYMENT_ID)

    desk.service._sleep = pause
    assert desk.service.close_route(TENANT_A, approved) == "used"
    assert len(desk.waits) == 63 and desk.payments.asked - before <= 5


def test_a_declined_card_does_not_keep_the_closer_asking(desk: Desk) -> None:
    desk.propose(make_charge())
    approved = desk.yes()
    desk.let_through = desk.now.isoformat()
    before = desk.payments.asked
    assert desk.service.close_route(TENANT_A, approved) == "expired"
    assert desk.payments.asked - before <= 31 + desk.settings.route_ttl_seconds // 300


def test_a_charge_that_cannot_be_read_now_is_not_called_impossible(desk: Desk) -> None:
    """Stripe being away for a moment says nothing about the request."""
    desk.propose(make_charge())
    desk.payments.down = True
    with pytest.raises(Refused, match="could not be read") as caught:
        desk.service.pending(TENANT_A)
    assert caught.value.code == "stripe_unreachable"
    desk.payments.down = False
    assert desk.waiting().statement.charge == make_charge()


def test_requests_that_need_no_second_look_are_not_read_again(desk: Desk) -> None:
    desk.propose(make_charge())
    before = desk.payments.asked
    assert desk.service.pending(TENANT_A, skip={CHUNK}) == ((), ()) and desk.payments.asked == before


def test_an_unreachable_gateway_is_reported_not_hidden(desk: Desk) -> None:
    desk.propose(make_charge())
    approved = desk.yes()
    desk.gateway.down = True
    for call in (lambda: desk.service.pending(TENANT_A), lambda: desk.service.reject(TENANT_A, CHUNK, "x")):
        with pytest.raises(ApprovalError, match="gateway"):
            call()
    desk.payments.charge(PAYMENT_ID)
    with pytest.raises(ApprovalError, match="could not be closed"):
        desk.service.close_route(TENANT_A, approved)
    desk.gateway.down, desk.scope.broken = False, True
    with pytest.raises(ApprovalError, match="could not list"):
        desk.service.pending(TENANT_A)


def test_a_sandbox_that_disappears_does_not_hide_what_waits_in_another(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.propose(make_charge())
    ask = desk.gateway.proposals
    trouble = "NOT_FOUND"

    def proposals(sandbox: str, status: str = "pending") -> Any:
        if sandbox == "gone":
            raise GatewayError(trouble, "sandbox not found")
        return ask(sandbox, status)

    monkeypatch.setattr(desk.gateway, "proposals", proposals)
    monkeypatch.setattr(desk.service, "_sandboxes_of", lambda tenant: ("gone", *desk.sandboxes_of(tenant)))
    assert desk.waiting().proposal.chunk_id == CHUNK
    trouble = "UNAVAILABLE"
    with pytest.raises(ApprovalError, match="could not list"):
        desk.service.pending(TENANT_A)
