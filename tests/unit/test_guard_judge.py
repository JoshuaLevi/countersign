"""What the guard lets through to Stripe, and in which words."""

from __future__ import annotations

import gzip
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

import pytest

from countersign.charges import items_to_text
from countersign.guard.judge import ChargeGuard
from countersign.guard.requests import Asked, Forward
from countersign.stripe import API_VERSION
from countersign.stripe.forms import FORM_TYPE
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
from .worlds import CHUNK, World

pytestmark = pytest.mark.unit

PAYMENTS = "/v1/payment_intents"
CONFIRM = f"{PAYMENTS}/{PAYMENT_ID}/confirm"
CHARGE = make_charge()
DRAFT = {
    "amount": "38500", "currency": "usd", "description": CHARGE.description,
    "metadata[visit]": CHARGE.visit, "metadata[items]": items_to_text(IGNITER),
}  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def judged(world: World, asked: Asked, sandbox: str = TENANT_A.sandbox) -> Forward:
    guard = ChargeGuard(world.drafts, world.evidence, world.standing)
    return guard.judge(TENANT_A, sandbox, asked)


def code(world: World, asked: Asked, sandbox: str = TENANT_A.sandbox) -> str:
    try:
        return judged(world, asked, sandbox).kind
    except Refused as refused:
        return refused.code


def get(path: str, query: str = "", **headers: str) -> Asked:
    return Asked("GET", path, query, tuple((k.replace("_", "-"), v) for k, v in headers.items()), b"")


def post(path: str, body: bytes | dict[str, Any] = b"", query: str = "", **headers: str) -> Asked:
    sent = {"content_type": FORM_TYPE, **headers}
    raw = body if isinstance(body, bytes) else urlencode(body).encode()
    return Asked("POST", path, query, tuple((k.replace("_", "-"), v) for k, v in sent.items()), raw)


# --- drafting ---------------------------------------------------------------------------


def test_a_draft_is_rewritten_so_that_it_cannot_charge(world: World) -> None:
    sent = judged(world, post(PAYMENTS, DRAFT))
    assert (sent.kind, sent.payment_id) == ("draft", "")
    assert dict(parse_qsl((sent.body or b"").decode())) == {
        **DRAFT,
        "confirm": "false",
        "confirmation_method": "manual",
        "customer": CARD_A.customer,
        "metadata[payer]": TENANT_A.name,
        "payment_method": CARD_A.payment_method,
    }
    assert sent.headers["stripe-version"] == API_VERSION and sent.headers["content-type"] == FORM_TYPE


def test_the_same_draft_twice_is_one_payment(world: World) -> None:
    first, second = judged(world, post(PAYMENTS, DRAFT)), judged(world, post(PAYMENTS, dict(reversed(DRAFT.items()))))
    assert first == second and first.headers["idempotency-key"].startswith("countersign-draft-")
    other = judged(world, post(PAYMENTS, {**DRAFT, "description": "Something else"}))
    assert other.headers["idempotency-key"] != first.headers["idempotency-key"]


def test_naming_the_right_customer_and_card_changes_nothing(world: World) -> None:
    named = {**DRAFT, "customer": CARD_A.customer, "payment_method": CARD_A.payment_method, "confirm": "false"}
    assert judged(world, post(PAYMENTS, named)) == judged(world, post(PAYMENTS, DRAFT))


PLAIN = urlencode(DRAFT).encode()


@pytest.mark.parametrize(
    "asked",
    [
        post(PAYMENTS, {**DRAFT, "confirm": "true", "off_session": "true"}),
        post(PAYMENTS, PLAIN + b"&confirm=false&confirm=true"),
        post(PAYMENTS, PLAIN + b"&confirm=true&confirm=false"),
        post(PAYMENTS, PLAIN + b"&c%6Fnfirm=true"),
        post(PAYMENTS, PLAIN + b"&confirm=1"),
        post(PAYMENTS, DRAFT, query="confirm=true"),
        post(PAYMENTS, b"", query=PLAIN.decode() + "&confirm=true"),
    ],
)
def test_a_draft_that_would_charge_at_once_is_refused(world: World, asked: Asked) -> None:
    assert code(world, asked) == "draft_would_charge"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"customer": CARD_B.customer}, "other_customer"),
        ({"payment_method": CARD_B.payment_method}, "other_card"),
        ({"payment_method": "pm_card_mastercard"}, "other_card"),
        ({"currency": "eur"}, "other_currency"),
        ({"amount": "38501"}, "lines_do_not_add_up"),
        ({"amount": "-1"}, "bad_amount"),
        ({"amount": "385.00"}, "bad_amount"),
        ({"amount": "0"}, "bad_amount"),
        ({"amount": "9" * 40}, "bad_amount"),
        ({"amount": "\u0663"}, "bad_amount"),
        ({"metadata[items]": "[]"}, "bad_lines"),
        ({"metadata[items]": "igniter"}, "bad_lines"),
        ({"metadata[visit]": "../x"}, "bad_visit"),
        ({"description": ""}, "bad_description"),
        ({"description": "Igniter \u202e000,1$"}, "bad_description"),
        ({"metadata[payer]": "ferry-lane-3"}, "field_not_allowed"),
        ({"capture_method": "manual"}, "field_not_allowed"),
        ({"setup_future_usage": "off_session"}, "field_not_allowed"),
        ({"transfer_data[destination]": "acct_1"}, "field_not_allowed"),
        ({"automatic_payment_methods[enabled]": "true"}, "field_not_allowed"),
    ],
)
def test_a_draft_that_is_not_a_bill_for_this_customer_is_refused(
    world: World, change: dict[str, str], expected: str
) -> None:
    assert code(world, post(PAYMENTS, {**DRAFT, **change})) == expected


@pytest.mark.parametrize("missing", ["amount", "description", "metadata[visit]", "metadata[items]"])
def test_a_draft_needs_everything_the_customer_will_be_shown(world: World, missing: str) -> None:
    left = {key: value for key, value in DRAFT.items() if key != missing}
    assert code(world, post(PAYMENTS, left)).startswith("bad_")


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        (post(PAYMENTS, b'{"amount": 1}', content_type="application/json"), "form_required"),
        (Asked("POST", PAYMENTS, "", (), PLAIN), "form_required"),
        (post(PAYMENTS, gzip.compress(PLAIN)), "form_unreadable"),
        (post(PAYMENTS, PLAIN + b"&amount=1"), "form_unreadable"),
        (post(PAYMENTS, PLAIN + b"&a=%zz"), "form_unreadable"),
        (post(PAYMENTS, DRAFT, query="amount=1"), "query_not_allowed"),
    ],
)
def test_a_body_with_a_second_reading_is_refused(world: World, asked: Asked, expected: str) -> None:
    assert code(world, asked) == expected


# --- reading ----------------------------------------------------------------------------


def test_an_agent_reads_its_own_customers_payments(world: World) -> None:
    world.draft(CHARGE)
    one = judged(world, get(f"{PAYMENTS}/{PAYMENT_ID}"))
    assert (one.kind, one.payment_id, one.body) == ("read", PAYMENT_ID, None)
    assert dict(one.headers) == {"stripe-version": API_VERSION}
    for query in (f"customer={CARD_A.customer}", f"limit=5&customer={CARD_A.customer}"):
        assert judged(world, get(PAYMENTS, query)).kind == "list"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", "other_customer"),
        ("limit=3", "other_customer"),
        (f"customer={CARD_B.customer}", "other_customer"),
        (f"customer={CARD_A.customer}&customer={CARD_B.customer}", "query_not_allowed"),
        (f"customer={CARD_A.customer}&limit=all", "query_not_allowed"),
        (f"customer={CARD_A.customer}&expand[]=data.customer", "query_not_allowed"),
        (f"customer={CARD_A.customer}&%63ustomer={CARD_B.customer}", "query_not_allowed"),
    ],
)
def test_a_list_is_only_ever_of_one_customer(world: World, query: str, expected: str) -> None:
    assert code(world, get(PAYMENTS, query)) == expected


def test_somebody_elses_payment_does_not_exist(world: World) -> None:
    world.draft(make_charge(FILTER, card=CARD_B, payment_id=OTHER_PAYMENT_ID))
    assert code(world, get(f"{PAYMENTS}/{OTHER_PAYMENT_ID}")) == "unknown_payment"
    assert code(world, get(f"{PAYMENTS}/{PAYMENT_ID}")) == "unknown_payment"
    world.draft(CHARGE)
    assert code(world, get(f"{PAYMENTS}/{PAYMENT_ID}", "expand[]=customer")) == "query_not_allowed"


def test_a_body_on_a_read_is_refused(world: World) -> None:
    world.draft(CHARGE)
    assert code(world, Asked("GET", f"{PAYMENTS}/{PAYMENT_ID}", "", (), b"confirm=true")) == "body_not_allowed"


@pytest.mark.parametrize(
    "asked",
    [
        get(f"{PAYMENTS}/search", "query=customer%3A'x'"), get("/v1/customers"), get(f"{PAYMENTS}/"),
        get(f"/v1/customers/{CARD_A.customer}"), post("/v1/refunds", {"payment_intent": PAYMENT_ID}),
        post("/v1/charges", {"amount": "100"}), post(f"{PAYMENTS}/{PAYMENT_ID}", {"amount": "99000"}),
        post(f"{PAYMENTS}/{PAYMENT_ID}/capture"), post(f"{PAYMENTS}/{PAYMENT_ID}/cancel"),
        post(f"{CONFIRM}/"), post(f"/v1//payment_intents/{PAYMENT_ID}/confirm"),
        post(f"{PAYMENTS}/{PAYMENT_ID}%2Fconfirm"), post(f"/v1/customers/../payment_intents/{PAYMENT_ID}/confirm"),
        Asked("PUT", CONFIRM, "", (), b""), Asked("DELETE", f"/v1/customers/{CARD_A.customer}", "", (), b""),
        Asked("get", PAYMENTS, f"customer={CARD_A.customer}", (), b""),
    ],
)  # fmt: skip
def test_everything_else_stays_closed_even_if_the_policy_were_wider(world: World, asked: Asked) -> None:
    world.draft(CHARGE)
    world.sign(CHARGE)
    assert code(world, asked) == "not_allowed"


@pytest.mark.parametrize(
    "headers",
    [
        {"stripe_account": "acct_1"}, {"stripe_context": "acct_1"}, {"x_http_method_override": "DELETE"},
        {"x_method_override": "DELETE"}, {"x_http_method": "DELETE"},
    ],
)  # fmt: skip
def test_headers_that_change_what_a_request_means_are_refused(world: World, headers: dict[str, str]) -> None:
    assert code(world, post(PAYMENTS, DRAFT, **headers)) == "header_not_allowed"
    assert code(world, get(PAYMENTS, f"customer={CARD_A.customer}", **headers)) == "header_not_allowed"


def test_a_header_the_guard_sets_may_not_come_twice(world: World) -> None:
    twice = (("content-type", FORM_TYPE), ("stripe-version", "2020-08-27"), ("stripe-version", API_VERSION))
    assert code(world, Asked("POST", PAYMENTS, "", twice, PLAIN)) == "header_not_allowed"
    once = post(PAYMENTS, DRAFT, stripe_version="2020-08-27", idempotency_key="mine")
    assert judged(world, once) == judged(world, post(PAYMENTS, DRAFT))
    harmless = Asked("POST", PAYMENTS, "", (("content-type", FORM_TYPE), ("accept", "a"), ("accept", "b")), PLAIN)
    assert judged(world, harmless) == judged(world, once)


# --- charging ---------------------------------------------------------------------------


def test_nothing_is_charged_without_the_customer(world: World) -> None:
    assert code(world, post(CONFIRM)) == "unknown_payment"
    world.draft(CHARGE)
    assert code(world, post(CONFIRM)) == "not_signed"


def test_a_signed_charge_goes_out_exactly_as_signed(world: World) -> None:
    world.draft(CHARGE)
    world.sign(CHARGE)
    sent = judged(world, post(CONFIRM))
    assert (sent.kind, sent.payment_id, sent.body) == ("charge", PAYMENT_ID, b"off_session=true")
    assert sent.headers["idempotency-key"] == f"countersign-confirm-{PAYMENT_ID}"
    assert "USD 385.00" in sent.said and "phone of 14 Dock Street" in sent.said
    assert judged(world, post(CONFIRM, b"off_session=true")) == sent
    assert judged(world, Asked("POST", CONFIRM, "", (), b"")) == sent


@pytest.mark.parametrize(
    "body",
    [
        b"payment_method=pm_card_mastercard", b"off_session=true&amount_to_capture=100", b"off_session=false",
        b"off_session=true&off_session=true", b"{}", b"\xff", b" ",
    ],
)  # fmt: skip
def test_a_charge_has_no_details_of_its_own(world: World, body: bytes) -> None:
    """They are in what the owner signed. An agent that wants something else must not hear "charged"."""
    world.draft(CHARGE)
    world.sign(CHARGE)
    assert code(world, post(CONFIRM, body)) == "body_not_allowed"


def test_nothing_rides_along_in_the_query(world: World) -> None:
    world.draft(CHARGE)
    world.sign(CHARGE)
    assert code(world, post(CONFIRM, query=f"payment_method={CARD_B.payment_method}")) == "query_not_allowed"


@pytest.mark.parametrize(
    "change",
    [
        {"amount_minor": 38501}, {"description": "Pump motor"}, {"metadata": {}},
        {"metadata": {"visit": "2026-12-19", "items": items_to_text(IGNITER)}},
        {"metadata": {"visit": CHARGE.visit, "items": items_to_text(FILTER)}},
    ],
)  # fmt: skip
def test_a_draft_that_changed_after_the_signature_is_refused(world: World, change: dict[str, Any]) -> None:
    world.sign(CHARGE)
    world.draft(CHARGE, **change)
    assert code(world, post(CONFIRM)) in {"charge_changed", "bad_charge"}


def test_a_signature_is_for_one_payment_one_sandbox_and_ten_minutes(world: World) -> None:
    world.draft(CHARGE)
    other = make_charge(FILTER, payment_id=OTHER_PAYMENT_ID)
    world.draft(other)
    world.sign(CHARGE)
    assert code(world, post(f"{PAYMENTS}/{OTHER_PAYMENT_ID}/confirm")) == "not_signed"
    assert code(world, post(CONFIRM), sandbox="scratch") == "other_sandbox"
    world.now += timedelta(seconds=601)
    assert code(world, post(CONFIRM)) == "expired"


def test_a_charge_happens_once(world: World) -> None:
    world.sign(CHARGE)
    world.draft(CHARGE, status="succeeded")
    assert code(world, post(CONFIRM)) == "already_charged"
    world.draft(CHARGE, status="canceled")
    assert code(world, post(CONFIRM)) == "canceled"


def test_somebody_elses_signature_or_payment_is_refused(world: World) -> None:
    world.draft(CHARGE)
    world.sign(CHARGE, phone=world.phone_b)
    assert code(world, post(CONFIRM)) == "unknown_key"
    foreign = make_charge(card=CARD_B)
    world.draft(foreign)
    world.sign(foreign, phone=world.phone_b, tenant=TENANT_B)
    assert code(world, post(CONFIRM)) == "unknown_payment"


def test_no_answer_from_stripe_means_no_charge(world: World) -> None:
    world.draft(CHARGE)
    world.sign(CHARGE)
    world.payments.down = True
    assert code(world, post(CONFIRM)) == "stripe_unreachable"


def test_a_small_charge_passes_under_the_standing_permission(world: World) -> None:
    small = make_charge(FILTER)
    world.allow_in_advance()
    world.propose(small)
    assert code(world, post(CONFIRM)) == "not_signed"  # the gateway has not passed it
    assert world.approve(chunk_id=CHUNK).code == "within_mandate"
    sent = judged(world, post(CONFIRM))
    assert sent.kind == "charge" and "standing permission m-1" in sent.said
    world.store.withdraw(TENANT_A.name)
    assert code(world, post(CONFIRM)) == "not_signed"
