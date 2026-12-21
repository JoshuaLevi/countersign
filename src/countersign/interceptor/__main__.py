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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from countersign import __version__
from countersign.config import ConfigError, Settings
from countersign.decisions import Authority
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.interceptor.service import SHUTDOWN_GRACE_SECONDS, serve
from countersign.ledger import Ledger
from countersign.mandate_decisions import MandateGate, build_gate
from countersign.scope import GatewayScope
from countersign.secrets_file import SecretsError, load_supplier_keys
from countersign.storage import PayerKeyStore, SignatureStore
from countersign.supplier.client import SupplierClient

# Must stay below the interceptor timeout configured in the gateway TOML, so a
# slow lookup becomes our own clear refusal instead of a gateway timeout.
CHUNK_LOOKUP_TIMEOUT_SECONDS = 3.0
GATEWAY_LEDGER_NAME = "ledger-gateway.jsonl"


def _now() -> datetime:
    return datetime.now(UTC)


def _mandate_gate(settings: Settings) -> MandateGate | None:
    """Standing permissions need the order behind a route, read from the supplier."""
    try:
        keys = load_supplier_keys(settings.state_dir)
    except SecretsError as exc:
        print(f"standing permissions are off (every order needs a signature): {exc}", flush=True)
        return None
    return build_gate(settings, SupplierClient(settings.supplier.host_side_url(), keys), _now)


def build_authority(settings: Settings, chunks: GatewayClient) -> Authority:
    state = settings.state_dir
    return Authority(
        settings=settings,
        keys=PayerKeyStore(state / "payers"),
        signatures=SignatureStore(state / "signatures"),
        chunks=chunks,
        scope=GatewayScope(settings, chunks),
        clock=_now,
        mandates=_mandate_gate(settings),
    )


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
        gateway = GatewayClient(
            GatewayAddress.from_openshell_cli(), timeout_seconds=CHUNK_LOOKUP_TIMEOUT_SECONDS
        )
    except (ConfigError, GatewayError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    ledger = Ledger(settings.state_dir / GATEWAY_LEDGER_NAME)
    try:
        trace = _payload_tracer(args.trace_payloads) if args.trace_payloads else None
        server = serve(args.listen, build_authority(settings, gateway), ledger, __version__, trace)
    except OSError as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    governed = ", ".join(f"{t.sandbox} ({t.title})" for t in settings.tenants)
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
