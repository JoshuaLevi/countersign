"""The shape of a request to Stripe: what kind it is, and whether it has one meaning.

Four kinds exist. A sandbox can list its customer's payments, read one, draft a
new one, and charge a draft. Everything else is refused here, also when the
network policy would allow it.

A request is never forwarded as it came in. What Stripe receives is written by
this project; the agent's own words only decide what goes into it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import parse_qsl

from countersign.cards import CardOnFile
from countersign.charges import (
    MAX_AMOUNT_MINOR,
    ChargeError,
    check_sum,
    checked_description,
    checked_visit,
    items_from_text,
)
from countersign.routes import CONFIRM_PATH, PAYMENTS_PATH
from countersign.stripe import API_VERSION
from countersign.stripe.forms import FORM_TYPE, FormError, encode_form, parse_form
from countersign.stripe.payments import ITEMS_KEY, VISIT_KEY
from countersign.verdicts import Refused

LIST, READ, DRAFT, CHARGE = "list", "read", "draft", "charge"
ONE_PAYMENT = re.compile(r"^/v1/payment_intents/(pi_[A-Za-z0-9]{10,64})$")
LIMIT = re.compile(r"^[1-9][0-9]?$")
AMOUNT = re.compile(r"^[1-9][0-9]{0,7}$")
VERSION_HEADER, ONCE_HEADER, TYPE_HEADER = "stripe-version", "idempotency-key", "content-type"
SET_HERE = frozenset({VERSION_HEADER, ONCE_HEADER, TYPE_HEADER})
OVERRIDES = frozenset({"x-http-method-override", "x-http-method", "x-method-override"})
VISIT_FIELD, ITEMS_FIELD, PAYER_FIELD = (f"metadata[{key}]" for key in (VISIT_KEY, ITEMS_KEY, "payer"))
DRAFT_FIELDS = frozenset(
    {"amount", "currency", "customer", "payment_method", "description", "confirm", VISIT_FIELD, ITEMS_FIELD}
)


@dataclass(frozen=True)
class Asked:
    """One request as the sandbox sent it, before any key is added."""

    method: str
    path: str
    query: str
    headers: tuple[tuple[str, str], ...]
    body: bytes


@dataclass(frozen=True)
class Forward:
    """What goes to Stripe. ``body`` is ``None`` for a request without one."""

    kind: str
    headers: Mapping[str, str]
    said: str
    payment_id: str = ""
    body: bytes | None = None


def kind_of(asked: Asked) -> tuple[str, str]:
    """The kind of request, and the payment it names."""
    if asked.method == "GET":
        one = ONE_PAYMENT.fullmatch(asked.path)
        if one:
            return READ, one.group(1)
        if asked.path == PAYMENTS_PATH:
            return LIST, ""
    if asked.method == "POST":
        charge = CONFIRM_PATH.fullmatch(asked.path)
        if charge:
            return CHARGE, charge.group(1)
        if asked.path == PAYMENTS_PATH:
            return DRAFT, ""
    raise Refused("not_allowed", f"{asked.method} {asked.path} is not something an agent does at Stripe")


def check_headers(asked: Asked) -> None:
    """Headers can make Stripe read a request differently or act on another account."""
    seen: set[str] = set()
    for name, _ in asked.headers:
        foreign = name.startswith("stripe-") and name != VERSION_HEADER
        if foreign or name in OVERRIDES or (name in SET_HERE and name in seen):
            raise Refused("header_not_allowed", f"header {name} is not accepted here")
        seen.add(name)


def read_headers() -> dict[str, str]:
    return {VERSION_HEADER: API_VERSION}


def write_headers(once: str) -> dict[str, str]:
    """``once`` makes a repeated request the same request at Stripe."""
    return {VERSION_HEADER: API_VERSION, TYPE_HEADER: FORM_TYPE, ONCE_HEADER: f"countersign-{once}"}


def no_query(asked: Asked) -> None:
    if asked.query:
        raise Refused("query_not_allowed", "this request takes no parameters in the address")


def list_query(asked: Asked, card: CardOnFile) -> None:
    """A list is of this customer's payments only. The guard cannot rewrite a query, so it is strict."""
    try:
        fields = parse_form(asked.query.encode("ascii"))
    except (FormError, UnicodeEncodeError) as exc:
        raise Refused("query_not_allowed", f"unclear parameters: {exc}") from exc
    if set(fields) - {"customer", "limit"} or not LIMIT.fullmatch(fields.get("limit", "10")):
        raise Refused("query_not_allowed", "a list takes a customer and a limit below 100")
    if fields.get("customer") != card.customer:
        raise Refused("other_customer", "a list must name this sandbox's own customer")


def _charges_at_once(text: bytes) -> bool:
    """Read as loosely as Stripe does: any spelling of confirm that is not a plain "false"."""
    pairs = parse_qsl(text.decode("utf-8", "replace"), keep_blank_values=True)
    return any(name.startswith("confirm") and value != "false" for name, value in pairs if name != "confirmation_method")


def draft_body(asked: Asked, card: CardOnFile) -> bytes:
    """The agent's draft as this project writes it: one bill, on this customer's card, not charged."""
    if _charges_at_once(asked.query.encode()) or _charges_at_once(asked.body):
        raise Refused("draft_would_charge", "this draft would charge the card at once")
    no_query(asked)
    kinds = [value.split(";")[0].strip().lower() for name, value in asked.headers if name == TYPE_HEADER]
    if kinds != [FORM_TYPE]:
        raise Refused("form_required", f"a draft is sent as {FORM_TYPE}")
    try:
        fields = parse_form(asked.body)
    except FormError as exc:
        raise Refused("form_unreadable", f"the draft can be read in more than one way: {exc}") from exc
    unknown = sorted(set(fields) - DRAFT_FIELDS)
    if unknown:
        raise Refused("field_not_allowed", f"a draft has no field {unknown[0]}")
    _check_owner(fields, card)
    bill = _checked_bill(fields)
    return encode_form(
        {
            **bill,
            "confirm": "false",
            # Without this, whoever has the client secret can charge the draft from a browser.
            "confirmation_method": "manual",
            "currency": card.currency,
            "customer": card.customer,
            "payment_method": card.payment_method,
            PAYER_FIELD: card.tenant,
        }
    )


def _check_owner(fields: Mapping[str, str], card: CardOnFile) -> None:
    if fields.get("customer", card.customer) != card.customer:
        raise Refused("other_customer", "the draft is for another customer")
    if fields.get("payment_method", card.payment_method) != card.payment_method:
        raise Refused("other_card", "the draft is on another card")
    if fields.get("currency", card.currency) != card.currency:
        raise Refused("other_currency", f"this customer is billed in {card.currency}")


def _checked_bill(fields: Mapping[str, str]) -> dict[str, str]:
    """Everything the customer will be shown must be there, and the lines must add up."""
    amount = fields.get("amount", "")
    if not AMOUNT.fullmatch(amount) or int(amount) > MAX_AMOUNT_MINOR:
        raise Refused("bad_amount", "amount must be a whole number of cents")
    try:
        items = items_from_text(fields.get(ITEMS_FIELD, ""))
    except ChargeError as exc:
        raise Refused("bad_lines", str(exc)) from exc
    checks = (
        ("lines_do_not_add_up", lambda: check_sum(items, int(amount))),
        ("bad_visit", lambda: checked_visit(fields.get(VISIT_FIELD))),
        ("bad_description", lambda: checked_description(fields.get("description"))),
    )
    for code, check in checks:
        try:
            check()
        except ChargeError as exc:
            raise Refused(code, str(exc)) from exc
    return {name: fields[name] for name in ("amount", "description", VISIT_FIELD, ITEMS_FIELD)}


def draft_key(body: bytes) -> str:
    return f"draft-{hashlib.sha256(body).hexdigest()}"
