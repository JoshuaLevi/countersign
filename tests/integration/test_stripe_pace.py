"""Stripe answers 429 when it wants fewer questions. Wait a moment, but never past the caller's patience."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from countersign.httpkit import Request, Response, Router, make_server
from countersign.stripe.client import RATE_LIMITED, StripeClient, StripeError
from tests.unit.factories import CARD_A, PAYMENT_ID

from .serving import serving

pytestmark = pytest.mark.integration

PAYMENT = {
    "id": PAYMENT_ID, "object": "payment_intent", "status": "requires_confirmation", "amount": 6400,
    "currency": "usd", "customer": CARD_A.customer, "payment_method": CARD_A.payment_method, "created": 1,
}  # fmt: skip
SLOW_DOWN = Response(429, json.dumps({"error": {"type": "rate_limit_error", "code": "rate_limit"}}).encode())


class Busy:
    """A Stripe that turns the first ``refusals`` requests away."""

    def __init__(self, refusals: int) -> None:
        self.refusals = refusals
        self.asked: list[str] = []

    def _answer(self, request: Request, doc: Any) -> Response:
        self.asked.append(f"{request.method} {request.path}")
        if len(self.asked) <= self.refusals:
            return SLOW_DOWN
        return Response(200, json.dumps(doc).encode())

    def router(self) -> Router:
        one = f"/v1/payment_intents/{PAYMENT_ID}"
        return Router(
            [
                ("GET", "/v1/payment_intents", lambda r: self._answer(r, {"data": [PAYMENT]})),
                ("GET", one, lambda r: self._answer(r, PAYMENT)),
                ("POST", f"{one}/cancel", lambda r: self._answer(r, PAYMENT)),
            ]
        )


@contextmanager
def busy(refusals: int, patience: float) -> Iterator[tuple[Busy, StripeClient]]:
    stripe = Busy(refusals)
    with serving(make_server(("127.0.0.1", 0), stripe.router(), max_body_bytes=1024)) as url:
        yield stripe, StripeClient(url, "sk_test_offline", patience)


def test_a_question_that_comes_too_fast_is_asked_again_a_little_later() -> None:
    with busy(2, 4.0) as (stripe, client):
        assert client.payment(PAYMENT_ID).payment_id == PAYMENT_ID
        assert len(stripe.asked) == 3


def test_a_refused_withdrawal_was_not_carried_out_so_it_may_be_sent_again() -> None:
    with busy(1, 4.0) as (stripe, client):
        assert client.cancel(PAYMENT_ID).payment_id == PAYMENT_ID
        assert stripe.asked == [f"POST /v1/payment_intents/{PAYMENT_ID}/cancel"] * 2


def test_a_list_that_never_ends_is_an_error_and_not_half_a_list() -> None:
    more = {"data": [PAYMENT], "has_more": True}
    router = Router([("GET", "/v1/payment_intents", lambda _: Response(200, json.dumps(more).encode()))])
    with (
        serving(make_server(("127.0.0.1", 0), router, max_body_bytes=1024)) as url,
        pytest.raises(StripeError, match="more payments than can be shown") as caught,
    ):
        StripeClient(url, "sk_test_offline", 20.0).payments(CARD_A)
    assert caught.value.code == "too_many"


def test_waiting_for_stripe_stays_inside_the_time_the_caller_has() -> None:
    with busy(10_000, 1.0) as (stripe, client):
        began = time.monotonic()
        with pytest.raises(StripeError) as caught:
            client.payments(CARD_A)
        assert caught.value.code == RATE_LIMITED and time.monotonic() - began < 1.1
        assert 2 <= len(stripe.asked) <= 4
