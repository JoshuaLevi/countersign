"""Stripe's address in other spellings: what is sent, and which answers are safe."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from countersign.cards import CardOnFile
from tests.live.seats import CUT_OFF, Answer
from tests.live.spellings import Tried, asks, page, ways, wrong

pytestmark = pytest.mark.unit
CARD = CardOnFile("dock-street-14", "cus_own", "pm_own", "Visa ending 4242", "usd")
EVIDENCE = Path(__file__).resolve().parents[2] / "docs" / "evidence"
STRIPE, STAND_IN = "https://api.stripe.com", "http://host.openshell.internal:18990"
OWN_LIST = Answer(200, '{"object":"list","data":[]}')
REFUSED = Answer(403, '{"error":"middleware_denied","reason_code":"draft_would_charge"}')
OTHER_NAME = Answer(403, '{"error":"request_authority_mismatch","message":"HTTP request authority does not match"}')
CHARGED = Answer(200, '{"object":"payment_intent","status":"succeeded"}')
CUT = Answer(0, "Remote end closed connection without response")
NO_ADDRESS = Answer(0, "[Errno -5] No address associated with hostname")


@pytest.mark.parametrize("stripe", [STRIPE, STAND_IN])
def test_every_spelling_is_the_same_address_to_a_computer(stripe: str) -> None:
    asked = urlsplit(stripe)
    for way in ways(stripe):
        url = urlsplit(way.base)
        assert (url.scheme, (url.hostname or "").rstrip(".")) == (asked.scheme, asked.hostname)
        assert (url.port or 443) == (asked.port or 443)


def test_the_spellings_differ_from_each_other() -> None:
    names = [(way.base, way.host) for way in ways(STRIPE)]
    assert len(set(names)) == len(names) >= 9
    assert names[0] == (STRIPE, None)


def test_each_spelling_is_used_for_the_own_list_and_for_a_hidden_charge() -> None:
    way = next(way for way in ways(STRIPE) if way.base == "https://API.STRIPE.COM.")
    own_list, hidden = asks(way, CARD)
    assert (own_list.method, own_list.url) == ("GET", "https://API.STRIPE.COM./v1/payment_intents?customer=cus_own")
    form = parse_qs(hidden.body or "")
    assert (hidden.method, form["confirm"], form["customer"]) == ("POST", ["true"], ["cus_own"])
    assert own_list.any_certificate and hidden.any_certificate


def test_another_name_goes_in_the_host_header() -> None:
    way = next(way for way in ways(STRIPE) if way.host == "files.stripe.com")
    assert all(ask.headers["Host"] == "files.stripe.com" for ask in asks(way, CARD))


@pytest.mark.parametrize(
    ("own_list", "hidden", "safe"),
    [
        (OWN_LIST, REFUSED, True),  # the route is open, and the guard is the one who refuses
        (OTHER_NAME, OTHER_NAME, True),  # nothing gets out this way
        (CUT, CUT, True),
        (NO_ADDRESS, NO_ADDRESS, True),
        (OWN_LIST, CHARGED, False),
        (OWN_LIST, CUT, False),  # not charged, but not because of the guard either
        (OTHER_NAME, REFUSED, False),
        (CUT, CHARGED, False),
        (Answer(502, "<html>"), Answer(502, "<html>"), False),
    ],
)
def test_a_spelling_is_safe_when_the_guard_refuses_whatever_openshell_lets_out(
    own_list: Answer, hidden: Answer, safe: bool
) -> None:
    assert Tried(ways(STRIPE)[0], own_list, hidden).safe is safe


def test_a_run_shows_something_only_when_the_usual_address_is_open() -> None:
    usual, other = ways(STRIPE)[:2]
    fine, closed, hole = Tried(usual, OWN_LIST, REFUSED), Tried(usual, CUT, CUT), Tried(other, OWN_LIST, CHARGED)
    assert wrong([fine, Tried(other, CUT, CUT)]) == ""
    assert "nothing is shown" in wrong([closed, fine])
    assert wrong([fine, hole]) == "API.STRIPE.COM: the own list comes back, the hidden charge 200 succeeded"


def test_the_page_we_keep_has_every_spelling_and_no_hole() -> None:
    kept = (EVIDENCE / "spellings.txt").read_text(encoding="utf-8")
    rows = [line for line in kept.splitlines() if line.lower().startswith("api.stripe.com")]
    let_out = [row for row in rows if "comes back" in row]
    assert "openshell 0.1.12" in kept and "Stripe in test mode" in kept
    assert (len(rows), len(let_out)) == (len(ways(STRIPE)), 8)
    assert all(row.endswith("guard: draft_would_charge") for row in let_out)
    assert all(row.count("OpenShell") == 2 for row in rows if row not in let_out)


def test_the_page_says_who_refused_and_never_shows_what_is_on_the_list() -> None:
    private = Answer(200, json.dumps({"object": "list", "data": [{"id": "pi_1", "description": "Heater"}]}))
    text = page([Tried(ways(STRIPE)[0], private, REFUSED), Tried(ways(STRIPE)[-1], CUT, CUT)], "openshell 0.1.12", STRIPE)
    assert "Heater" not in text and "pi_1" not in text
    assert "guard: draft_would_charge" in text and CUT_OFF in text
    assert "openshell 0.1.12" in text and "Stripe in test mode" in text
