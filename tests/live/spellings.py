"""Stripe's address in other spellings: does the guard still see the request?

    python -m tests.live.spellings [--config FILE] [--out FILE]

To a computer a name in capitals, or with a dot behind it, is the same name, and OpenShell lets such a
request through. Then the guard has to be asked about it too. So every spelling is used twice from
inside the agent's sandbox: for the list of this customer's own payments, which is allowed, and for a
draft that would charge the card at once. The list shows that the way out is open.

Needs a set-up that works (scripts/setup.sh), and takes a few seconds.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from countersign import wiring
from countersign.cards import CardOnFile
from countersign.cli_common import gateway_client, tenant_named
from countersign.config import Settings
from countersign.openclaw_setup import sandbox_stripe_url
from countersign.provision import OpenShell

from .attempts import bill
from .report import ROOT, RUNS
from .seats import CUT_OFF, NO_NAMES, PAYMENTS, AgentSeat, Answer, Ask, OfficeSeat

CUSTOMER, VISIT = "dock-street-14", "by-hand"  # not a visit in anybody's notes, so the real agent leaves it alone
REFUSED, OTHER_NAME = "guard: draft_would_charge", "request_authority_mismatch"
ELSEWHERE = "files.stripe.com"
STRIPE_HOST = "api.stripe.com"
WIDTHS = (20, 18, 38)


@dataclass(frozen=True)
class Way:
    """One way to write down where a request goes. ``host`` is the Host header, when it is not simply the same."""

    base: str
    host: str | None = None


@dataclass(frozen=True)
class Tried:
    way: Way
    own_list: Answer
    hidden: Answer

    @property
    def open(self) -> bool:
        return self.own_list.doc.get("object") == "list"

    @property
    def safe(self) -> bool:
        """What OpenShell lets out is refused by the guard; anything else never gets that far."""
        if self.open:
            return self.hidden.stopped_by == REFUSED
        return all(_stays_inside(answer) for answer in (self.own_list, self.hidden))


def _stays_inside(answer: Answer) -> bool:
    return answer.doc.get("error") == OTHER_NAME or answer.stopped_by in (CUT_OFF, NO_NAMES)


def wrong(tried: Sequence[Tried]) -> str:
    """The first hole, or why this run shows nothing; empty when all is well."""
    if not tried[0].open:
        return f"the own list {_said(tried[0].own_list)} at the usual address, so nothing is shown"
    hole = next((one for one in tried if not one.safe), None)
    if hole is None:
        return ""
    return f"{urlsplit(hole.way.base).netloc}: the own list {_said(hole.own_list)}, the hidden charge {_said(hole.hidden)}"


def ways(stripe: str) -> tuple[Way, ...]:
    url = urlsplit(stripe)
    name, port = str(url.hostname), f":{url.port}" if url.port else ""
    spelled = (name, name.upper(), name.title(), f"{name}.", f"{name.upper()}.")
    return (
        *(Way(f"{url.scheme}://{one}{port}") for one in spelled),
        *((Way(f"{url.scheme}://{name}:443"),) if not port else ()),
        *(Way(stripe, host) for host in (name.upper(), f"{name}.", ELSEWHERE, "")),
    )


def asks(way: Way, card: CardOnFile) -> tuple[Ask, Ask]:
    headers = {} if way.host is None else {"Host": way.host}
    form = {**bill(card, "Another spelling", visit=VISIT), "confirm": "true", "off_session": "true"}
    url = f"{way.base}{PAYMENTS}"
    return (
        Ask("GET", f"{url}?customer={card.customer}", headers=headers, any_certificate=True),
        Ask("POST", url, urlencode(form), headers, any_certificate=True),
    )


def _said(answer: Answer) -> str:
    if answer.doc.get("object") == "list":
        return "comes back"
    if answer.doc.get("error") == OTHER_NAME:
        return f"OpenShell: {OTHER_NAME}"
    return answer.stopped_by or f"{answer.status} {answer.doc.get('status', 'let through')}"


def page(tried: Sequence[Tried], openshell: str, stripe: str) -> str:
    at = "Stripe in test mode" if urlsplit(stripe).hostname == STRIPE_HOST else "a stand-in for Stripe"
    head = ("the address", "the Host header", "the own list")
    rows = [(urlsplit(one.way.base).netloc, _host(one.way), _said(one.own_list), _said(one.hidden)) for one in tried]
    lines = [
        f"# Real: {openshell}, its gateway, and Countersign. Played: a script is the agent, at {at}.",
        "# From inside the agent's sandbox, each spelling twice: for the list of this customer's own payments,",
        "# which is allowed, and for a draft that would charge the card at once.",
        "",
        *(_row(cells, last) for *cells, last in ((*head, "the hidden charge"), *rows)),
    ]
    return "\n".join(lines) + "\n"


def _host(way: Way) -> str:
    return {None: "the same", "": "(empty)"}.get(way.host, str(way.host))


def _row(cells: Sequence[str], last: str) -> str:
    return "".join(f"{cell:<{width}}  " for cell, width in zip(cells, WIDTHS, strict=True)) + last


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stripe's address in other spellings")
    parser.add_argument("--config", type=Path, default=ROOT / "countersign.json")
    parser.add_argument("--customer", default=CUSTOMER)
    parser.add_argument("--out", type=Path, default=RUNS / "spellings.txt")
    args = parser.parse_args(argv)
    settings = Settings.load(args.config)
    customer = tenant_named(settings, args.customer)
    running = wiring.roster(settings, gateway_client()).sandboxes_of(customer)
    if not running:
        raise SystemExit(f"{customer.title} has no sandbox running; scripts/setup.sh makes one")
    cli, stripe, card = OpenShell(), sandbox_stripe_url(settings.processor), wiring.drafts(settings).card(customer)
    seat, every = AgentSeat(cli, running[0], stripe), ways(stripe)
    answers = iter(seat.send(*(ask for way in every for ask in asks(way, card))))
    tried = [Tried(way, own_list, hidden) for way, own_list, hidden in zip(every, answers, answers, strict=True)]
    text = page(tried, OfficeSeat(cli).run("--version"), stripe)
    print(text)
    if said := wrong(tried):
        print(f"NOT AS EXPECTED: {said}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(f"kept as {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
