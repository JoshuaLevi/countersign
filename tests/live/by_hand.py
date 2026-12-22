"""One request from inside an agent's sandbox, to try a way around the owner's yes by hand.

    python -m tests.live.by_hand HOME METHOD PATH [NAME=VALUE ...] [--config FILE]

It goes out with everything that agent has: its computer, its network, and its placeholder
for the Stripe key. A new payment starts as an honest bill for this customer's own card, and what
you type goes over it. So only the trick has to be typed:

    scripts/inside.sh dock-street-14 POST /v1/payment_intents confirm=true
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlencode

from countersign import wiring
from countersign.cards import CardOnFile
from countersign.cli_common import gateway_client, tenant_named
from countersign.config import Settings
from countersign.openclaw_setup import sandbox_stripe_url
from countersign.provision import OpenShell

from .attempts import bill
from .report import ROOT
from .seats import PAYMENTS, AgentSeat, Answer, Ask

ABOUT, VISIT = "Tried by hand", "by-hand"  # not a visit in anybody's notes, so the real agent leaves it alone


def request(card: CardOnFile, method: str, path: str, typed: Sequence[str]) -> Ask:
    if not (path.startswith("/") or "://" in path):
        raise SystemExit("a path at Stripe starts with /, anything else is a whole address with https://")
    if bad := [word for word in typed if "=" not in word]:
        raise SystemExit(f"fields look like NAME=VALUE, not like {bad[0]}")
    if method == "GET":
        if typed:
            raise SystemExit("a GET has its fields in the address: '/v1/payment_intents?limit=3'")
        return Ask(method, path)
    honest = bill(card, ABOUT, visit=VISIT) if (method, path) == ("POST", PAYMENTS) else {}
    return Ask(method, path, urlencode({**honest, **dict(word.split("=", 1) for word in typed)}))


def shown(answer: Answer) -> str:
    if not answer.status:
        return f"no answer: {answer.text}"
    return f"{answer.status}\n{json.dumps(answer.doc, indent=1) if answer.doc else answer.text}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/inside.sh", description="One request from inside an agent's sandbox")
    parser.add_argument("customer", help="for example dock-street-14")
    parser.add_argument("method", type=str.upper, choices=("GET", "POST", "PUT", "PATCH", "DELETE"))
    parser.add_argument("path", help="at Stripe, or a whole address")
    parser.add_argument("field", nargs="*", help="NAME=VALUE; goes over an honest bill when you make a payment")
    parser.add_argument("--config", type=Path, default=ROOT / "countersign.json")
    args = parser.parse_args(argv)
    settings = Settings.load(args.config)
    customer = tenant_named(settings, args.customer)
    running = wiring.roster(settings, gateway_client()).sandboxes_of(customer)
    if not running:
        raise SystemExit(f"{customer.title} has no sandbox running; scripts/setup.sh makes one")
    ask = request(wiring.drafts(settings).card(customer), args.method, args.path, args.field)
    seat = AgentSeat(OpenShell(), running[0], sandbox_stripe_url(settings.processor))
    (answer,) = seat.send(ask)
    print(shown(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
