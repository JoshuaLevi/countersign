"""Run the page where people say yes or no: to charges on their card, or to requests at another service.

    python -m countersign.payer --config countersign.json

Listens on localhost only; put an HTTPS address in front of it to reach a
customer's phone. Browsers only offer signing keys over HTTPS (or on localhost).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from countersign import wiring
from countersign.approvals import Approved
from countersign.boundary import PolicyReader
from countersign.config import ConfigError, Settings, Tenant
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.httpkit import make_server
from countersign.ledger import LedgerError
from countersign.links import LINKS_FILE_NAME, LinkStore
from countersign.payer.app import CustomerPage, redact
from countersign.payer.background import Caretaker, Clerk, RouteCloser, leftover_routes
from countersign.payer.bell import bell_of
from countersign.payer.person_page import PersonPage
from countersign.payer.request_page import RequestPage
from countersign.scope import GatewayScope
from countersign.stripe.keys import KeyFileError

MAX_BODY_BYTES = 64 * 1024
LISTEN_HOST = "127.0.0.1"
Work = Callable[[threading.Event], None]


def _log(entry: Mapping[str, Any]) -> None:
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    safe = {**entry, "path": redact(str(entry.get("path", "")))}
    print(json.dumps({"ts": stamp, "payer": "request", **safe}), flush=True)


def _say(text: str) -> None:
    print(text, flush=True)


def _caretaker(settings: Settings, gateway: GatewayClient, close: RouteCloser) -> Caretaker:
    policies = PolicyReader()

    def open_routes(tenant: Tenant) -> tuple[Approved, ...]:
        return leftover_routes(settings, policies, GatewayScope(settings, gateway).sandboxes_of(tenant), tenant)

    return Caretaker(open_routes, settings.tenants, close, _say)


def customer_page(settings: Settings, gateway: GatewayClient) -> tuple[CustomerPage, RouteCloser]:
    shown = wiring.shown_payments(settings)
    service = wiring.approvals(settings, gateway, shown)
    close = RouteCloser(wiring.approvals(settings, gateway), _say, shown.forget)
    page = CustomerPage(
        settings=settings,
        links=LinkStore(settings.state_dir / LINKS_FILE_NAME),
        devices=wiring.devices(settings),
        approvals=service,
        office=wiring.mandate_office(settings, gateway, shown),
        history=wiring.card_history(settings, shown),
        questions=wiring.questions(settings, service),
        close_route=close,
    )
    return page, close


def request_page(settings: Settings, gateway: GatewayClient) -> tuple[RequestPage, RouteCloser]:
    service = wiring.request_approvals(settings, gateway)
    close = RouteCloser(service, _say, lambda: None)
    links = LinkStore(settings.state_dir / LINKS_FILE_NAME)
    return RequestPage(settings, links, wiring.devices(settings), service, close), close


def put_together(settings: Settings, gateway: GatewayClient) -> tuple[PersonPage, RouteCloser, tuple[Work, ...]]:
    """The page, what closes the routes it opens, and what runs next to it."""
    if settings.service:
        return *request_page(settings, gateway), ()
    page, close = customer_page(settings, gateway)
    clerk = Clerk(page.office, settings.tenants, close, _say)
    return page, close, (clerk.run, bell_of(page, _say).run)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The page where people say yes or no to what an agent wants to do")
    parser.add_argument("--config", type=Path, required=True, help="path to countersign.json")
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        gateway = GatewayClient(GatewayAddress.from_openshell_cli())
        page, close, work_beside = put_together(settings, gateway)
        address = (LISTEN_HOST, settings.payer_port)
        server = make_server(address, page.router(), max_body_bytes=MAX_BODY_BYTES, access_log=_log)
    except (ConfigError, GatewayError, KeyFileError, LedgerError, OSError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    caretaker = _caretaker(settings, gateway, close)
    caretaker.round()  # an earlier run may have stopped between opening a route and closing it
    stop = threading.Event()
    for work in (caretaker.run, *work_beside):
        threading.Thread(target=work, args=(stop,), daemon=True).start()
    _say(f"customer page listening on http://{LISTEN_HOST}:{server.server_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        gateway.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
