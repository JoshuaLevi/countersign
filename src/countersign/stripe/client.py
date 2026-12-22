"""This host's own view of Stripe.

The page, the gateway interceptor and the guard never believe what an agent
says about a payment. They read it here, with a key the sandbox does not have.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from countersign.cards import CardOnFile
from countersign.charges import PAYMENT_ID
from countersign.stripe import API_VERSION
from countersign.stripe.forms import FORM_TYPE, encode_form
from countersign.stripe.payments import Payment, PaymentError, read_payment

DEFAULT_TIMEOUT_SECONDS = 4.0
FIRST_PAUSE_SECONDS = 0.25  # doubles after every "too many requests"
TOO_MANY = 429
USER_AGENT = "countersign"
MISSING = "resource_missing"
RATE_LIMITED = "rate_limit"
TOO_LONG = "too_many"
PAGE_SIZE = 100  # the most Stripe gives at once
MOST_PAGES = 50
KEY_TEXT = re.compile(r"\b(?:sk|rk|rkcs)_(?:test|live)_[\w*]+")


class StripeError(Exception):
    """Stripe refused, could not be reached or gave an unusable answer."""

    def __init__(self, code: str, message: str, status: int = 0) -> None:
        super().__init__(KEY_TEXT.sub("[key]", message))
        self.code = code
        self.status = status  # 0 when there was no answer


class StripeClient:
    """``timeout_seconds`` covers a whole question, with the times it has to be asked again.

    A list that needs several pages is several questions.
    """

    def __init__(
        self,
        base_url: str,
        key: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        page: int = PAGE_SIZE,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._key = key
        self._timeout = timeout_seconds
        self._page = page

    def _call(self, method: str, path: str, form: Mapping[str, str] | None = None) -> Any:
        """Stripe's answer. What it turned away for coming too fast was not carried out, so it is sent again."""
        deadline, pause = time.monotonic() + self._timeout, FIRST_PAUSE_SECONDS
        while True:
            try:
                return self._once(method, path, form, deadline - time.monotonic())
            except StripeError as exc:
                if exc.status != TOO_MANY or time.monotonic() + pause >= deadline:
                    raise
            time.sleep(pause)
            pause *= 2

    def _once(self, method: str, path: str, form: Mapping[str, str] | None, timeout: float) -> Any:
        request = urllib.request.Request(self._base_url + path, method=method)
        request.add_header("Authorization", f"Bearer {self._key}")
        request.add_header("Stripe-Version", API_VERSION)
        request.add_header("User-Agent", USER_AGENT)
        if form is not None:
            request.data = encode_form(form)
            request.add_header("Content-Type", FORM_TYPE)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise _refusal(exc) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise StripeError("unreachable", f"Stripe could not be read: {exc}") from exc

    def payment(self, payment_id: str) -> Payment:
        if not PAYMENT_ID.fullmatch(payment_id):
            raise StripeError("bad_id", "that is not a payment id")
        found = _payment(self._call("GET", f"/v1/payment_intents/{payment_id}"))
        if found.payment_id != payment_id:
            raise StripeError("unusable", "Stripe answered with a different payment")
        return found

    def _listed(self, card: CardOnFile, limit: int, after: str = "") -> tuple[tuple[Payment, ...], bool]:
        """One page of this customer's payments, newest first, and whether there are more."""
        cursor = {"starting_after": after} if after else {}
        query = urlencode({"customer": card.customer, "limit": str(limit), **cursor})
        doc = self._call("GET", f"/v1/payment_intents?{query}")
        if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
            raise StripeError("unusable", "Stripe gave no list of payments")
        return tuple(_payment(item) for item in doc["data"]), doc.get("has_more") is True

    def payments(self, card: CardOnFile) -> tuple[Payment, ...]:
        """All payments of this customer, newest first.

        An agent can draft as often as it likes, so a list that stops somewhere without saying so
        would let it push a real charge out of sight.
        """
        found: tuple[Payment, ...] = ()
        for _ in range(MOST_PAGES):
            page, more = self._listed(card, self._page, found[-1].payment_id if found else "")
            found = (*found, *page)
            if not more:
                return found
        raise StripeError(TOO_LONG, f"this card has more payments than can be shown ({len(found)} were read)")

    def check_customer(self, card: CardOnFile) -> None:
        """Raises unless Stripe answers and knows this customer."""
        self._listed(card, 1)

    def cancel(self, payment_id: str) -> Payment:
        """Withdraw a draft, so it can never be charged."""
        if not PAYMENT_ID.fullmatch(payment_id):
            raise StripeError("bad_id", "that is not a payment id")
        return _payment(self._call("POST", f"/v1/payment_intents/{payment_id}/cancel", {}))

    def add_customer(self, name: str) -> str:
        doc = self._call("POST", "/v1/customers", {"name": name})
        return str(doc["id"])

    def attach_card(self, customer: str, payment_method: str) -> tuple[str, str]:
        """Put a card on file; returns its id and how to name it to its owner."""
        doc = self._call("POST", f"/v1/payment_methods/{payment_method}/attach", {"customer": customer})
        card = doc.get("card") or {}
        return str(doc["id"]), f"{str(card.get('brand', 'card')).capitalize()} ending {card.get('last4')}"


def _payment(doc: Any) -> Payment:
    try:
        return read_payment(doc)
    except PaymentError as exc:
        raise StripeError("unusable", str(exc)) from exc


def _refusal(exc: urllib.error.HTTPError) -> StripeError:
    try:
        error = json.loads(exc.read()).get("error") or {}
    except (ValueError, OSError, AttributeError):
        error = {}
    code = str(error.get("code") or error.get("type") or f"http_{exc.code}")
    return StripeError(code, f"Stripe refused ({exc.code}, {code}): {error.get('message', '')}", exc.code)
