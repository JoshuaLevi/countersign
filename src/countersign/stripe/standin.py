"""Run the offline stand-in for Stripe, for a demo without an account or a network.

    python -m countersign.stripe.standin --config countersign.offline.json

It knows the cards that ``countersign stripe-setup --offline`` put on file and
forgets its payments when it stops.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from countersign.cards import CardError, CardStore
from countersign.config import ConfigError, Settings
from countersign.httpkit import make_server
from countersign.moments import now_utc
from countersign.stripe.double import StripeDouble, build_router
from countersign.stripe.keys import OFFLINE_PREFIX, KeyFileError, load_key

MAX_BODY_BYTES = 64 * 1024


def _log(entry: Mapping[str, Any]) -> None:
    print(json.dumps({"ts": now_utc().strftime("%H:%M:%S"), "stripe-stand-in": "request", **entry}), flush=True)


def build(settings: Settings) -> ThreadingHTTPServer:
    """The stand-in at the address in the settings, with every card on file already known."""
    if not settings.processor.local_url:
        raise ConfigError("the stand-in needs processor.local_url in the settings")
    key = load_key(settings.state_dir)
    if not key.startswith(OFFLINE_PREFIX):
        raise KeyFileError("this state folder holds a real test key; the stand-in only takes its own")
    double = StripeDouble([key])
    store = CardStore(settings.state_dir)
    for tenant in settings.tenants:
        double.know(store.card(tenant.name))
    address = urlsplit(settings.processor.local_url)
    return make_server(
        (address.hostname or "127.0.0.1", address.port or 80),
        build_router(double), max_body_bytes=MAX_BODY_BYTES, access_log=_log,
    )  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline stand-in for Stripe")
    parser.add_argument("--config", type=Path, required=True, help="path to the offline settings")
    args = parser.parse_args(argv)
    try:
        server = build(Settings.load(args.config))
    except (ConfigError, KeyFileError, CardError, OSError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    print(f"stand-in for Stripe listening on port {server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
