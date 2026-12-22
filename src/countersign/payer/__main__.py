"""Run the customer page.

    python -m countersign.payer --config countersign.json

Listens on localhost only; put an HTTPS address in front of it to reach a
customer's phone. Browsers only offer signing keys over HTTPS (or on localhost).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from countersign import wiring
from countersign.boundary import BoundaryError, PolicyReader
from countersign.config import ConfigError, Settings
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.httpkit import make_server
from countersign.ledger import LedgerError
from countersign.links import LINKS_FILE_NAME, LinkStore
from countersign.payer.app import CustomerPage, redact
from countersign.payer.background import Clerk, RouteCloser, leftover_routes
from countersign.scope import GatewayScope, ScopeError
from countersign.stripe.keys import KeyFileError

MAX_BODY_BYTES = 64 * 1024
LISTEN_HOST = "127.0.0.1"


def _log(entry: Mapping[str, Any]) -> None:
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    safe = {**entry, "path": redact(str(entry.get("path", "")))}
    print(json.dumps({"ts": stamp, "payer": "request", **safe}), flush=True)


def _say(text: str) -> None:
    print(text, flush=True)


def _close_leftovers(settings: Settings, gateway: GatewayClient, close: RouteCloser) -> None:
    """An earlier run may have stopped between opening a route and closing it."""
    scope, policies = GatewayScope(settings, gateway), PolicyReader()
    for tenant in settings.tenants:
        try:
            for approved in leftover_routes(settings, policies, scope.sandboxes_of(tenant)):
                close(tenant, approved)
        except (ScopeError, BoundaryError) as exc:
            _say(f"open routes of {tenant.title} could not be checked: {exc}")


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Customer page: people approve charges on their card here")
    parser.add_argument("--config", type=Path, required=True, help="path to countersign.json")
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        gateway = GatewayClient(GatewayAddress.from_openshell_cli())
        page, close = customer_page(settings, gateway)
        address = (LISTEN_HOST, settings.payer_port)
        server = make_server(address, page.router(), max_body_bytes=MAX_BODY_BYTES, access_log=_log)
    except (ConfigError, GatewayError, KeyFileError, LedgerError, OSError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    _close_leftovers(settings, gateway, close)
    stop = threading.Event()
    clerk = Clerk(page.office, settings.tenants, close, _say)
    threading.Thread(target=clerk.run, args=(stop,), daemon=True).start()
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
