"""Run the mock parts supplier.

    python -m countersign.supplier --config countersign.json
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from countersign.config import ConfigError, Settings
from countersign.httpkit import make_server
from countersign.secrets_file import SecretsError, load_supplier_keys
from countersign.supplier.app import build_router
from countersign.supplier.catalogue import Catalogue, CatalogueError
from countersign.supplier.store import QuoteStore

MAX_BODY_BYTES = 64 * 1024
ID_BYTES = 6
DEFAULT_CATALOGUE = Path(__file__).resolve().parents[3] / "data" / "catalogue.json"


def _log(entry: Mapping[str, Any]) -> None:
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    print(json.dumps({"ts": stamp, "supplier": "request", **entry}), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mock parts supplier API")
    parser.add_argument("--config", type=Path, required=True, help="path to countersign.json")
    parser.add_argument("--catalogue", type=Path, default=DEFAULT_CATALOGUE)
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        keys = load_supplier_keys(settings.state_dir)
        catalogue = Catalogue.load(args.catalogue)
    except (ConfigError, SecretsError, CatalogueError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    address = urlsplit(settings.tenants[0].supplier.host_side_url())
    store = QuoteStore(
        catalogue,
        ttl_seconds=settings.quote_ttl_seconds,
        clock=lambda: datetime.now(UTC),
        new_id=lambda prefix: f"{prefix}_{secrets.token_hex(ID_BYTES)}",
    )
    server = make_server(
        (address.hostname or "127.0.0.1", address.port or 80),
        build_router(store, keys),
        max_body_bytes=MAX_BODY_BYTES,
        access_log=_log,
    )
    print(f"supplier '{catalogue.supplier}' listening on {address.netloc}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
