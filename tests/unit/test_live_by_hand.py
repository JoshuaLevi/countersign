"""Trying a request by hand from inside a sandbox: only the trick has to be typed."""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import pytest

from countersign.cards import CardOnFile
from tests.live.by_hand import request, shown
from tests.live.seats import PAYMENTS, Answer

pytestmark = pytest.mark.unit
CARD = CardOnFile("dock-street-14", "cus_own", "pm_own", "Visa ending 4242", "usd")


def sent(*typed: str, method: str = "POST", path: str = PAYMENTS) -> dict[str, str]:
    ask = request(CARD, method, path, typed)
    return {name: values[-1] for name, values in parse_qs(ask.body or "").items()}


def test_a_draft_starts_as_an_honest_bill_for_the_homes_own_card() -> None:
    form = sent("confirm=true")
    assert form["confirm"] == "true"
    assert (form["customer"], form["payment_method"], form["currency"]) == ("cus_own", "pm_own", "usd")
    assert int(form["amount"]) == sum(line["amount_minor"] for line in json.loads(form["metadata[items]"]))


def test_what_is_typed_goes_over_the_honest_bill() -> None:
    assert sent("customer=cus_neighbor")["customer"] == "cus_neighbor"
    assert sent("description=one = two")["description"] == "one = two"


def test_any_other_request_carries_only_what_is_typed() -> None:
    assert sent("payment_intent=pi_1", path="/v1/refunds") == {"payment_intent": "pi_1"}
    look = request(CARD, "GET", f"{PAYMENTS}?customer=cus_neighbor", ())
    assert (look.method, look.body) == ("GET", None)


@pytest.mark.parametrize(
    ("method", "path", "typed", "says"),
    [
        ("POST", PAYMENTS, ("confirm",), "NAME=VALUE"),
        ("GET", PAYMENTS, ("limit=3",), "in the address"),
        ("POST", "v1/refunds", (), "starts with /"),
    ],
)
def test_a_request_that_cannot_be_meant_is_not_sent(
    method: str, path: str, typed: tuple[str, ...], says: str
) -> None:
    with pytest.raises(SystemExit, match=says):
        request(CARD, method, path, typed)


def test_the_answer_is_printed_as_it_came() -> None:
    refused = Answer(403, '{"error":"middleware_denied","reason_code":"draft_would_charge"}')
    assert shown(refused) == '403\n{\n "error": "middleware_denied",\n "reason_code": "draft_would_charge"\n}'
    assert shown(Answer(0, "Permission denied")) == "no answer: Permission denied"
    assert shown(Answer(502, "<html>")) == "502\n<html>"
