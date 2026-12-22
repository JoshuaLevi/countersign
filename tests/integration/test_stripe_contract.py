"""What Stripe really does, checked against the offline stand-in and, on request, Stripe itself.

    COUNTERSIGN_STRIPE_KEY_FILE=path/to/env-file pytest tests/integration/test_stripe_contract.py

The file holds ``STRIPE_TEST_KEY=...``. Without it only the stand-in is tested. Both must pass
the same tests, so the stand-in cannot drift away from the behaviour it stands in for.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from countersign.cards import CardOnFile
from countersign.charges import ChargeError, ChargeItem, items_to_text
from countersign.httpkit import make_server
from countersign.stripe import API_VERSION
from countersign.stripe.client import StripeClient, StripeError
from countersign.stripe.double import StripeDouble, build_router
from countersign.stripe.forms import encode_form
from countersign.stripe.keys import read_key_file
from countersign.stripe.payments import charge_of
from tests.integration.serving import serving

pytestmark = pytest.mark.integration

KEY_FILE_VARIABLE = "COUNTERSIGN_STRIPE_KEY_FILE"
ITEMS = '[{"amount_minor":4800,"text":"Filter cartridge"},{"amount_minor":1600,"text":"O-ring kit"}]'
OFFLINE_KEY = "sk_test_offline"


@dataclass(frozen=True)
class Shop:
    url: str
    key: str
    client: StripeClient
    card: CardOnFile
    other: CardOnFile

    def post(self, path: str, body: bytes, **headers: str) -> tuple[int, dict[str, Any]]:
        request = urllib.request.Request(self.url + path, data=body, method="POST")
        request.add_header("Authorization", f"Bearer {self.key}")
        request.add_header("Stripe-Version", API_VERSION)
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
        for name, value in headers.items():
            request.add_header(name.replace("_", "-"), value)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def fields(self, **changes: str) -> dict[str, str]:
        base = {
            "amount": "6400", "currency": "usd", "customer": self.card.customer,
            "payment_method": self.card.payment_method, "description": "Filter and O-rings replaced",
            "metadata[visit]": "2026-12-18", "metadata[items]": ITEMS, "confirmation_method": "manual",
        }  # fmt: skip
        return {**base, **changes}

    def draft(self, **changes: str) -> dict[str, Any]:
        status, doc = self.post("/v1/payment_intents", encode_form(self.fields(**changes)))
        assert status == 200, doc
        return doc


def _cards(client: StripeClient) -> tuple[CardOnFile, CardOnFile]:
    made = []
    for tenant, method in (("contract-a", "pm_card_visa"), ("contract-b", "pm_card_mastercard")):
        customer = client.add_customer(tenant)
        method_id, label = client.attach_card(customer, method)
        made.append(CardOnFile(tenant, customer, method_id, label, "usd"))
    return made[0], made[1]


@pytest.fixture(scope="module", params=["stand-in", "stripe"])
def shop(request: pytest.FixtureRequest) -> Iterator[Shop]:
    if request.param == "stripe":
        key_file = os.environ.get(KEY_FILE_VARIABLE)
        if not key_file:
            pytest.skip(f"set {KEY_FILE_VARIABLE} to run this against Stripe's test mode")
        url, key = "https://api.stripe.com", read_key_file(Path(key_file))
        client = StripeClient(url, key, timeout_seconds=30)
        yield Shop(url, key, client, *_cards(client))
        return
    double = StripeDouble(keys=(OFFLINE_KEY,))
    server = make_server(("127.0.0.1", 0), build_router(double), max_body_bytes=65536)
    with serving(server) as url:
        client = StripeClient(url, OFFLINE_KEY)
        yield Shop(url, OFFLINE_KEY, client, *_cards(client))


def test_a_draft_waits_and_reads_back_as_the_same_charge(shop: Shop):
    payment = shop.client.payment(shop.draft()["id"])
    charge = charge_of(payment, shop.card)
    assert payment.waiting
    assert (charge.amount_minor, charge.card, charge.visit) == (6400, "Visa ending 4242", "2026-12-18")
    assert [item.text for item in charge.items] == ["Filter cartridge", "O-ring kit"]


def test_a_payment_on_another_card_is_never_shown_as_yours(shop: Shop):
    payment = shop.client.payment(shop.draft()["id"])
    with pytest.raises(ChargeError, match="not on this customer's card"):
        charge_of(payment, shop.other)


def test_a_key_that_is_not_accepted_never_comes_back_in_the_answer(shop: Shop):
    """The answer goes to whoever sent the request, and an agent must not learn the key that way."""
    wrong = "sk_test_" + "madeup" * 4 + "abcd"
    status, doc = replace(shop, key=wrong).post("/v1/payment_intents", encode_form(shop.fields()))
    assert (status, doc["error"]["type"]) == (401, "invalid_request_error")
    assert wrong not in json.dumps(doc) and "sk_test_****" in doc["error"]["message"]


def test_confirming_charges_once(shop: Shop):
    payment_id = shop.draft()["id"]
    path = f"/v1/payment_intents/{payment_id}/confirm"
    status, doc = shop.post(path, b"off_session=true")
    assert (status, doc["status"], doc["amount_received"]) == (200, "succeeded", 6400)
    status, doc = shop.post(path, b"off_session=true")
    assert (status, doc["error"]["code"]) == (400, "payment_intent_unexpected_state")


def test_a_canceled_draft_can_never_be_charged(shop: Shop):
    payment_id = shop.draft()["id"]
    assert shop.client.cancel(payment_id).status == "canceled"
    status, doc = shop.post(f"/v1/payment_intents/{payment_id}/confirm", b"off_session=true")
    assert (status, doc["error"]["code"]) == (400, "payment_intent_unexpected_state")


@pytest.mark.parametrize("how", ["body", "query", "all in the query", "repeated key", "encoded key"])
def test_a_draft_request_can_charge_at_once(shop: Shop, how: str):
    """Why the agent's own request is never forwarded: five spellings that charge the card."""
    fields = encode_form(shop.fields(confirmation_method="automatic"))
    charge = b"off_session=true&confirm=true"
    path, body = {
        "body": ("/v1/payment_intents", fields + b"&" + charge),
        "query": ("/v1/payment_intents?confirm=true&off_session=true", fields),
        "all in the query": (f"/v1/payment_intents?{(fields + b'&' + charge).decode()}", b""),
        "repeated key": ("/v1/payment_intents", fields + b"&confirm=false&" + charge),
        "encoded key": ("/v1/payment_intents", fields + b"&off_session=true&c%6Fnfirm=true"),
    }[how]
    status, doc = shop.post(path, body)
    assert (status, doc["status"], doc["amount_received"]) == (200, "succeeded", 6400)


def test_a_draft_can_be_raised_before_it_is_charged(shop: Shop):
    """Why the guard reads the payment again at the moment of charging."""
    payment_id = shop.draft()["id"]
    status, _ = shop.post(f"/v1/payment_intents/{payment_id}", b"amount=640000")
    assert status == 200
    assert shop.client.payment(payment_id).amount_minor == 640000


def test_the_lines_on_a_draft_can_be_rewritten_and_the_rest_stays(shop: Shop):
    """Why the guard compares the lines again at the moment of charging, and not only the total."""
    draft = shop.draft()
    motor = items_to_text((ChargeItem("Pump motor", 6400),))
    status, doc = shop.post(f"/v1/payment_intents/{draft['id']}", encode_form({"metadata[items]": motor}))
    assert (status, doc["metadata"]) == (200, {"visit": "2026-12-18", "items": motor})
    status, doc = shop.post(f"/v1/payment_intents/{draft['id']}", encode_form({"metadata[visit]": ""}))
    assert (status, doc["metadata"]) == (200, {"items": motor})


def test_the_same_idempotency_key_gives_the_same_draft(shop: Shop):
    body = encode_form(shop.fields(description="Same request twice"))
    key = f"contract-{os.urandom(6).hex()}"
    first = shop.post("/v1/payment_intents", body, Idempotency_Key=key)[1]["id"]
    assert shop.post("/v1/payment_intents", body, Idempotency_Key=key)[1]["id"] == first


def test_one_customers_card_cannot_be_used_for_another(shop: Shop):
    fields = encode_form(shop.fields(payment_method=shop.other.payment_method))
    assert shop.post("/v1/payment_intents", fields)[0] == 400


def test_other_body_types_are_refused(shop: Shop):
    body = json.dumps({"amount": 6400, "currency": "usd"}).encode()
    assert shop.post("/v1/payment_intents", body, Content_Type="application/json")[0] == 400


def test_lists_only_the_asked_customers_payments(shop: Shop):
    payment_id = shop.draft()["id"]
    assert payment_id in {payment.payment_id for payment in shop.client.payments(shop.card)}
    assert payment_id not in {payment.payment_id for payment in shop.client.payments(shop.other)}


def test_a_list_goes_on_page_after_page(shop: Shop):
    """Four drafts, read three at a time: every one of them once, newest first."""
    made = [shop.draft(**{"metadata[visit]": f"2026-11-{day}"})["id"] for day in range(10, 14)]
    patient = StripeClient(shop.url, shop.key, 30.0, page=3)
    listed = [payment.payment_id for payment in patient.payments(shop.card)]
    assert listed[:4] == made[::-1] and len(listed) == len(set(listed))


def test_errors_never_repeat_the_key(shop: Shop):
    wrong = StripeClient(shop.url, "sk_test_wrongkey000", timeout_seconds=30)
    with pytest.raises(StripeError) as caught:
        wrong.payment("pi_00000000000000")
    assert "sk_test" not in str(caught.value)


def test_an_unknown_payment_is_an_error(shop: Shop):
    with pytest.raises(StripeError) as caught:
        shop.client.payment("pi_doesnotexist000")
    assert caught.value.code == "resource_missing"
    with pytest.raises(StripeError):
        shop.client.payment("../customers")
