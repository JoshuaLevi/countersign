"""Run the guard.

    python -m countersign.guard --config countersign.json

Listens on the address chosen by ``countersign guard-setup``, which must be one
that both the gateway and its containers can reach.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path

from countersign import __version__, wiring
from countersign.config import ConfigError, Settings
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.guard.auth import TokenCheck
from countersign.guard.service import LEDGER_NAME, GuardService, serve
from countersign.guard.setup import GuardSetupError, current
from countersign.guard.trust import TrustError, load_trust
from countersign.ledger import Ledger, LedgerError
from countersign.scope import GatewayScope
from countersign.stripe.keys import KeyFileError

SHUTDOWN_GRACE_SECONDS = 2
START_ERRORS = (
    ConfigError, GatewayError, GuardSetupError, TrustError, KeyFileError, LedgerError, OSError,
)  # fmt: skip


def _service(settings: Settings, gateway: GatewayClient) -> GuardService:
    return GuardService(
        settings,
        wiring.charge_guard(settings),
        GatewayScope(settings, gateway),
        TokenCheck(load_trust(settings.state_dir), settings.guard.name),
        Ledger(settings.state_dir / LEDGER_NAME),
        __version__,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenShell supervisor middleware: the charge guard")
    parser.add_argument("--config", type=Path, required=True, help="path to countersign.json")
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        setup = current(settings)
        gateway = GatewayClient(GatewayAddress.from_openshell_cli(), wiring.GATEWAY_LOOKUP_SECONDS)
        host = f"[{setup.address}]" if ":" in setup.address else setup.address
        server, port = serve(f"{host}:{settings.guard.port}", _service(settings, gateway), setup.tls)
    except START_ERRORS as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    print(f"{settings.guard.name} listening on https://{host}:{port}", flush=True)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    stop.wait()
    server.stop(grace=SHUTDOWN_GRACE_SECONDS).wait()
    gateway.close()
    print(f"{settings.guard.name} stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
