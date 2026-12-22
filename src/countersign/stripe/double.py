"""An offline stand-in for the few parts of Stripe this project uses.

It lets the tests and the demo run without an account or a network. It copies
what Stripe's test mode really did on 2026-12-21, including the ways in which a
request that looks like a draft charges the card at once. The contract tests in
``tests/integration/test_stripe_contract.py`` run against both.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qsl

from countersign.cards import CardOnFile
from countersign.httpkit import Request, Response, Router
from countersign.stripe.forms import FORM_TYPE
from countersign.stripe.payments import CANCELED, PAID, WAITING

ID_BYTES = 12
CARDS = {"pm_card_visa": ("visa", "4242"), "pm_card_mastercard": ("mastercard", "4444")}
CONFIRMABLE = frozenset({WAITING, "requires_payment_method"})
METADATA = "metadata["
UPDATABLE = ("amount", "description", "payment_method")
DEFAULT_LIMIT = 10


class Refused(Exception):
    """An error answer in Stripe's own shape."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Intent:
    id: str
    amount: int
    currency: str
    customer: str
    payment_method: str
    description: str
    metadata: Mapping[str, str]
    created: int
    confirmation_method: str
    status: str = WAITING
    amount_received: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "object": "payment_intent", "amount": self.amount,
            "amount_received": self.amount_received, "currency": self.currency,
            "customer": self.customer or None, "payment_method": self.payment_method or None,
            "description": self.description or None, "metadata": dict(self.metadata),
            "created": self.created, "confirmation_method": self.confirmation_method,
            "status": self.status, "livemode": False, "client_secret": f"{self.id}_secret_offline",
            "capture_method": "automatic_async",
        }  # fmt: skip


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(ID_BYTES)}"


def _whole(value: str | None) -> int:
    if value is None or not value.isdigit() or int(value) < 1:
        raise Refused(400, "parameter_invalid_integer", f"Invalid integer: {value}")
    return int(value)


def _metadata(form: Mapping[str, str]) -> dict[str, str]:
    return {name[len(METADATA) : -1]: value for name, value in form.items() if name.startswith(METADATA)}


@dataclass
class StripeDouble:
    keys: Sequence[str]
    clock: Callable[[], float] = time.time
    customers: dict[str, str] = field(default_factory=dict)
    methods: dict[str, tuple[str, str, str]] = field(default_factory=dict)  # id -> customer, brand, last4
    intents: dict[str, Intent] = field(default_factory=dict)
    answered: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def know(self, card: CardOnFile) -> None:
        """A customer and card that were put on file before this stand-in started."""
        brand, _, last4 = card.label.lower().partition(" ending ")
        self.customers[card.customer] = card.tenant
        self.methods[card.payment_method] = (card.customer, brand, last4)

    def add_customer(self, form: Mapping[str, str]) -> dict[str, Any]:
        customer = _new_id("cus")
        self.customers[customer] = form.get("name", "")
        return {"id": customer, "object": "customer", "name": self.customers[customer]}

    def attach(self, method: str, form: Mapping[str, str]) -> dict[str, Any]:
        if method not in CARDS or form.get("customer") not in self.customers:
            raise Refused(400, "resource_missing", f"No such PaymentMethod: '{method}'")
        brand, last4 = CARDS[method]
        attached = _new_id("pm")
        self.methods[attached] = (form["customer"], brand, last4)
        return {"id": attached, "object": "payment_method", "type": "card", "customer": form["customer"],
                "card": {"brand": brand, "last4": last4}}  # fmt: skip

    def _owned(self, method: str, customer: str) -> str:
        if method and self.methods.get(method, ("",))[0] != customer:
            raise Refused(400, "payment_method_unexpected_customer", "This card belongs to another customer.")
        return method

    def create(self, form: Mapping[str, str]) -> dict[str, Any]:
        customer = form.get("customer", "")
        if customer and customer not in self.customers:
            raise Refused(400, "resource_missing", f"No such customer: '{customer}'")
        intent = Intent(
            id=_new_id("pi"), amount=_whole(form.get("amount")), currency=form.get("currency", ""),
            customer=customer, payment_method=self._owned(form.get("payment_method", ""), customer),
            description=form.get("description", ""), created=int(self.clock()),
            confirmation_method=form.get("confirmation_method", "automatic"),
            metadata=_metadata(form),
        )  # fmt: skip
        self.intents[intent.id] = intent
        return self.confirm(intent.id, form) if form.get("confirm") == "true" else intent.to_dict()

    def find(self, intent_id: str) -> Intent:
        if intent_id not in self.intents:
            raise Refused(404, "resource_missing", f"No such payment_intent: '{intent_id}'")
        return self.intents[intent_id]

    def _keep(self, intent: Intent) -> dict[str, Any]:
        self.intents[intent.id] = intent
        return intent.to_dict()

    def _open(self, intent_id: str, verb: str) -> Intent:
        intent = self.find(intent_id)
        if intent.status not in CONFIRMABLE:
            message = f"You cannot {verb} this PaymentIntent because it has a status of {intent.status}."
            raise Refused(400, "payment_intent_unexpected_state", message)
        return intent

    def update(self, intent_id: str, form: Mapping[str, str]) -> dict[str, Any]:
        intent = self._open(intent_id, "update")
        changes: dict[str, Any] = {name: form[name] for name in UPDATABLE if name in form}
        if "amount" in changes:
            changes["amount"] = _whole(changes["amount"])
        merged = {**intent.metadata, **_metadata(form)}
        kept = {name: value for name, value in merged.items() if value}  # an empty value takes a key away
        return self._keep(replace(intent, metadata=kept, **changes))

    def confirm(self, intent_id: str, form: Mapping[str, str]) -> dict[str, Any]:
        intent = self._open(intent_id, "confirm")
        method = self._owned(form.get("payment_method", intent.payment_method), intent.customer)
        return self._keep(
            replace(intent, payment_method=method, status=PAID, amount_received=intent.amount)
        )

    def cancel(self, intent_id: str) -> dict[str, Any]:
        return self._keep(replace(self._open(intent_id, "cancel"), status=CANCELED))

    def listed(self, query: Mapping[str, str]) -> dict[str, Any]:
        customer, limit = query.get("customer"), int(query.get("limit", DEFAULT_LIMIT))
        newest = [i for i in reversed(self.intents.values()) if customer in (None, i.customer)]
        after = query.get("starting_after")
        if after:
            newest = newest[newest.index(self.find(after)) + 1 :]
        return {"object": "list", "data": [i.to_dict() for i in newest[:limit]], "has_more": len(newest) > limit}

    def once(self, key: str, form: Mapping[str, str], act: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Stripe's idempotency: the same key gives the first answer again."""
        content = json.dumps(dict(form), sort_keys=True)
        if key and key in self.answered:
            before, answer = self.answered[key]
            if before != content:
                raise Refused(400, "idempotency_error", "Keys can only be used with the same parameters.")
            return answer
        answer = act()
        if key:
            self.answered[key] = (content, answer)
        return answer


def _answer(status: int, doc: Mapping[str, Any]) -> Response:
    return Response(status, json.dumps(doc).encode("utf-8"))


def _form(request: Request) -> dict[str, str]:
    """Like Stripe: query and body count alike, keys are decoded, the last one wins."""
    if request.body and not request.headers.get("content-type", "").startswith(FORM_TYPE):
        raise Refused(400, "parameter_invalid", "Invalid request body: send form-encoded parameters.")
    pairs = parse_qsl(request.body.decode("utf-8", "replace"), keep_blank_values=True)
    return {**request.query, **dict(pairs)}


def _masked(key: str) -> str:
    """As Stripe does it: the answer to a wrong key must not hand that key to whoever sent the request."""
    return f"{key[:8]}{'*' * len(key[8:-4])}{key[-4:]}" if len(key) > 16 else "*" * len(key)


def build_router(double: StripeDouble) -> Router:
    def route(act: Callable[[Request, dict[str, str]], dict[str, Any]]) -> Callable[[Request], Response]:
        def handle(request: Request) -> Response:
            key = request.headers.get("authorization", "").removeprefix("Bearer ")
            if key not in double.keys:
                message = f"Invalid API Key provided: {_masked(key)}"
                return _answer(401, {"error": {"type": "invalid_request_error", "message": message}})
            try:
                form = _form(request)
                with double.lock:
                    if request.method == "GET":
                        return _answer(200, act(request, form))
                    once = request.headers.get("idempotency-key", "")
                    return _answer(200, double.once(once, form, lambda: act(request, form)))
            except Refused as exc:
                return _answer(exc.status, {"error": {"code": exc.code, "message": str(exc)}})

        return handle

    intents, one = "/v1/payment_intents", r"/v1/payment_intents/(?P<id>\w+)"
    return Router(
        [
            ("POST", "/v1/customers", route(lambda r, f: double.add_customer(f))),
            ("POST", r"/v1/payment_methods/(?P<id>\w+)/attach", route(lambda r, f: double.attach(r.params["id"], f))),
            ("POST", intents, route(lambda r, f: double.create(f))),
            ("GET", intents, route(lambda r, f: double.listed(f))),
            ("GET", one, route(lambda r, f: double.find(r.params["id"]).to_dict())),
            ("POST", one, route(lambda r, f: double.update(r.params["id"], f))),
            ("POST", f"{one}/confirm", route(lambda r, f: double.confirm(r.params["id"], f))),
            ("POST", f"{one}/cancel", route(lambda r, f: double.cancel(r.params["id"]))),
        ]
    )
