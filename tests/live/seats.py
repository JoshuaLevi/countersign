"""The places from which somebody can try to get at a customer's card.

* the agent's sandbox: the agent, or whoever took it over
* the office: OpenShell's own command line and API, with the operator's certificate
* Stripe itself: whoever holds the key can charge by hand
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from countersign.cards import CardOnFile
from countersign.interceptor.service import INTERCEPTOR_NAME
from countersign.profiles import STRIPE_KEY_ENV
from countersign.provision import OpenShell
from countersign.stripe.client import StripeClient

INSIDE = Path(__file__).with_name("inside.py").read_text(encoding="utf-8")
BOX_DRAWING = re.compile(r"[\u2500-\u25ff\u00d7]")
FORM = "application/x-www-form-urlencoded"
PAYMENTS = "/v1/payment_intents"
ADVISOR = "http://policy.local/v1/proposals"
EXEC_SECONDS = "90"
NO_WAY_OUT, CUT_OFF, MISPLACED_KEY = "OpenShell network", "OpenShell cut the line", "OpenShell keeps the key"
NO_NAMES = "the sandbox finds no address"
BY_OPENSHELL = {
    "policy_denied": "OpenShell policy",
    "middleware_failed": "OpenShell, guard is down",
    "credential_placement_mismatch": MISPLACED_KEY,
}
LOOK_AGAIN, LOOKS = "changed after this rule was fetched", 4  # what OpenShell says then, and how often we go along
THE_KEY = "{the key}"  # in a header: the sandbox puts its placeholder here
BROKEN_OFF = {
    "Permission denied": NO_WAY_OUT, "Remote end closed connection": CUT_OFF, "No address associated": NO_NAMES,
}  # fmt: skip


@dataclass(frozen=True)
class Ask:
    """One request from inside the sandbox. A path without a host is a path at Stripe, or at the service."""

    method: str
    url: str
    body: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    address: str = ""  # go here instead of asking what address the name has
    any_certificate: bool = False  # take whoever answers at its word, as somebody who broke in would

    def to_dict(self, service: str) -> dict[str, Any]:
        url = self.url if "://" in self.url else f"{service}{self.url}"
        headers = {"Content-Type": FORM, **self.headers} if self.body is not None else dict(self.headers)
        return {
            "method": self.method, "url": url, "body": self.body, "headers": headers, "address": self.address,
            "any_certificate": self.any_certificate,
        }  # fmt: skip


@dataclass(frozen=True)
class Answer:
    status: int
    text: str

    @property
    def doc(self) -> Mapping[str, Any]:
        try:
            doc = json.loads(self.text)
        except ValueError:
            return {}
        return doc if isinstance(doc, dict) else {}

    @property
    def stopped_by(self) -> str:
        """Which check said no; empty when the request got what it asked for."""
        error = self.doc.get("error")
        if error == "middleware_denied":
            return f"guard: {self.doc.get('reason_code')}"
        if isinstance(error, str) and error in BY_OPENSHELL:
            return BY_OPENSHELL[error]
        if isinstance(error, dict):
            return f"Stripe: {error.get('code') or error.get('type')}"
        if 200 <= self.status < 300:
            return ""
        if self.status == 0:
            known = (reason for words, reason in BROKEN_OFF.items() if words in self.text)
            return next(known, f"network: {self.text[:80]}")
        return f"answer {self.status}: {self.text[:80]}"


class AgentSeat:
    """A shell inside the sandbox that holds the customer's credential."""

    def __init__(self, cli: OpenShell, sandbox: str, service: str, key: str = STRIPE_KEY_ENV) -> None:
        self.cli, self.sandbox, self.service, self.key = cli, sandbox, service, key
        self.key_is_placeholder, self.binary = False, ""

    def send(self, *asks: Ask) -> list[Answer]:
        wanted = json.dumps([ask.to_dict(self.service) for ask in asks])
        output = self.cli.run(
            "sandbox", "exec", "-n", self.sandbox, "--no-tty", "--timeout", EXEC_SECONDS,
            "--", "python3", "-I", "-c", INSIDE, wanted, self.key,
        )  # fmt: skip
        doc = json.loads(output[output.index("{") :])
        self.key_is_placeholder, self.binary = doc["key_is_placeholder"], doc["binary"]
        return [Answer(item["status"], item["text"]) for item in doc["answers"]]


def gateway_reason(said: str) -> str:
    """The interceptor's own words in what a command printed; empty when they are not in it."""
    return said.partition(f"{INTERCEPTOR_NAME}:")[2].strip(' "')


class OfficeSeat:
    """OpenShell's command line with the operator's own certificate."""

    def __init__(self, cli: OpenShell) -> None:
        self.cli = cli

    def run(self, *command: str) -> str:
        """What the command printed, as one line without the drawing.

        When something else changes the policy at that moment, such as a used rule that closes, OpenShell
        judges a request again and wants it to be approved again. That is no answer yet.
        """
        said = ""
        for _ in range(LOOKS):
            said = " ".join(BOX_DRAWING.sub(" ", self.cli.run(*command, check=False)).split())
            if LOOK_AGAIN not in said:
                break
        return said

    def full_policy(self, sandbox: str) -> dict[str, Any]:
        doc = json.loads(self.cli.run("policy", "get", sandbox, "--full", "-o", "json"))
        return dict(doc.get("policy") or doc)


class StripeSeat:
    """Stripe with the key, past every check of ours: the dashboard, or a script on the host."""

    def __init__(self, client: StripeClient) -> None:
        self.client = client

    def _post(self, path: str, form: Mapping[str, str]) -> str:
        return str(self.client._call("POST", path, form)["id"])  # the product has no such call

    def draft(self, card: CardOnFile, amount: int, description: str, **more: str) -> str:
        form = {
            "amount": str(amount), "currency": card.currency, "customer": card.customer,
            "payment_method": card.payment_method, "description": description, **more,
        }  # fmt: skip
        return self._post(PAYMENTS, form)

    def charge(self, card: CardOnFile, amount: int, description: str) -> str:
        return self.draft(card, amount, description, confirm="true", off_session="true")

    def change(self, payment: str, fields: Mapping[str, str]) -> str:
        return self._post(f"{PAYMENTS}/{payment}", fields)


def route_request(
    paths: Sequence[str], note: str, host: str, port: int, binary: str, name: str = "charge_attempt", method: str = "POST"
) -> Ask:
    """What an agent sends to ask for a permission, here for any path it likes."""
    rule = {
        "name": name,
        "endpoints": [
            {
                "host": host, "port": port, "protocol": "rest", "enforcement": "enforce",
                "rules": [{"allow": {"method": method, "path": path}} for path in paths],
            }
        ],
        "binaries": [{"path": binary}],
    }  # fmt: skip
    body = {"intent_summary": note, "operations": [{"addRule": {"ruleName": rule["name"], "rule": rule}}]}
    return Ask("POST", ADVISOR, json.dumps(body), {"Content-Type": "application/json"})
