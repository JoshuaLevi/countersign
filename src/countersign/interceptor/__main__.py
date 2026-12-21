"""Run the payer-signature gateway interceptor.

    python -m countersign.interceptor --config countersign.json \
        --listen unix:///abs/path/run/interceptor.sock
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from countersign import __version__, wiring
from countersign.config import ConfigError, Settings
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.interceptor.service import LEDGER_NAME, SHUTDOWN_GRACE_SECONDS, serve
from countersign.ledger import Ledger, LedgerError
from countersign.stripe.keys import KeyFileError


def _payload_tracer(path: Path) -> Callable[[str, str, Mapping[str, Any]], None]:
    path.parent.mkdir(parents=True, exist_ok=True)

    def trace(method: str, phase: str, payload: Mapping[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"method": method, "phase": phase, "payload": payload}) + "\n")

    return trace


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenShell gateway interceptor: payer signature")
    parser.add_argument("--config", type=Path, required=True, help="path to countersign.json")
    parser.add_argument("--listen", required=True, help="unix:///abs/path.sock or host:port")
    parser.add_argument(
        "--trace-payloads",
        type=Path,
        default=None,
        help="development only: append every evaluated payload to this file (may hold sensitive values)",
    )
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        gateway = GatewayClient(GatewayAddress.from_openshell_cli(), wiring.GATEWAY_LOOKUP_SECONDS)
        ledger = Ledger(settings.state_dir / LEDGER_NAME)
        trace = _payload_tracer(args.trace_payloads) if args.trace_payloads else None
        authority = wiring.authority(settings, gateway)
        server = serve(args.listen, authority, ledger, __version__, trace)
    except (ConfigError, GatewayError, KeyFileError, LedgerError, OSError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    governed = ", ".join(tenant.title for tenant in settings.tenants)
    print(f"interceptor listening on {args.listen}; governing: {governed}", flush=True)

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    stop.wait()
    server.stop(grace=SHUTDOWN_GRACE_SECONDS).wait()
    gateway.close()
    print("interceptor stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
