"""Run the payer page.

    python -m countersign.payer --config countersign.json

Listens on localhost only; put an HTTPS tunnel in front of it to reach a
customer's phone. Browsers only offer the signing key API over HTTPS (or on
localhost).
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

from countersign.approvals import ApprovalError, ApprovalService, Approved
from countersign.cli import build_service
from countersign.cli_mandate import build_office
from countersign.config import ConfigError, Settings, Tenant
from countersign.gateway import GatewayError
from countersign.httpkit import make_server
from countersign.links import LINKS_FILE_NAME, LinkStore
from countersign.mandate_office import MandateOffice
from countersign.payer.app import build_router, redact
from countersign.secrets_file import SecretsError
from countersign.storage import PayerKeyStore

MAX_BODY_BYTES = 64 * 1024
LISTEN_HOST = "127.0.0.1"
CLERK_INTERVAL_SECONDS = 2.0


def _log(entry: Mapping[str, Any]) -> None:
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    safe = {**entry, "path": redact(str(entry.get("path", "")))}
    print(json.dumps({"ts": stamp, "payer": "request", **safe}), flush=True)


def _background_closer(service: ApprovalService) -> Any:
    """Close each route in its own thread, after first use or at the time limit."""

    def close(tenant: Tenant, approved: Approved, digest: str) -> None:
        def run() -> None:
            try:
                outcome = service.close_route(tenant, approved, digest)
                print(f"route {approved.rule_name} closed ({outcome})", flush=True)
            except ApprovalError as exc:
                print(f"route {approved.rule_name} NOT closed: {exc}", file=sys.stderr, flush=True)

        threading.Thread(target=run, daemon=True).start()

    return close


def _start_clerk(office: MandateOffice, settings: Settings, close: Any) -> None:
    """Every few seconds, ask the gateway to approve waiting orders that fit a standing permission."""

    def run() -> None:
        pause = threading.Event()
        while not pause.wait(CLERK_INTERVAL_SECONDS):
            for tenant in settings.tenants:
                try:
                    for approved, digest in office.approve_inside(tenant):
                        print(f"order {approved.rule_name} approved inside {tenant.name}'s standing permission", flush=True)
                        close(tenant, approved, digest)
                except Exception as exc:  # noqa: BLE001 - the clerk must survive any one failure
                    print(f"clerk: {tenant.name}: {exc}", file=sys.stderr, flush=True)

    threading.Thread(target=run, daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Payer page: customers sign orders here")
    parser.add_argument("--config", type=Path, required=True, help="path to countersign.json")
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        service = build_service(settings)
        office = build_office(settings, service)
    except (ConfigError, SecretsError, GatewayError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    closer = _background_closer(service)
    router = build_router(
        service=service,
        settings=settings,
        links=LinkStore(settings.state_dir / LINKS_FILE_NAME),
        keys=PayerKeyStore(settings.state_dir / "payers"),
        close_route=closer,
        office=office,
    )
    _start_clerk(office, settings, closer)
    server = make_server(
        (LISTEN_HOST, settings.payer_port), router, max_body_bytes=MAX_BODY_BYTES, access_log=_log
    )
    print(f"payer page listening on http://{LISTEN_HOST}:{settings.payer_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
