"""Runs the command line on a settings file, the way a person at the terminal would."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from countersign import cli
from countersign.cards import CardStore

from .factories import AGENT_BINARIES, CARD_A, CARD_B, STRIPE, TENANT_A, TENANT_B

SETTINGS: dict[str, Any] = {
    "state_dir": "state",
    "company": "Blue Heron Pools",
    "processor": {"host": STRIPE.host, "port": STRIPE.port},
    "agent_binaries": list(AGENT_BINARIES),
    "tenants": [{"name": t.name, "sandbox": t.sandbox, "title": t.title} for t in (TENANT_A, TENANT_B)],
}


def write_settings(folder: Path, **changes: Any) -> Path:
    path = folder / "countersign.json"
    path.write_text(json.dumps({**SETTINGS, **changes}))
    return path


def cards_on_file(folder: Path) -> None:
    CardStore(folder / "state").save((CARD_A, CARD_B))


def run(config: Path, *args: str) -> int:
    return cli.main(["--config", str(config), *args])
