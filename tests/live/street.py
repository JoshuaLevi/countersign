"""A street of homes that all have the week of 3 Ferry Lane, to see how many one machine can look after."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .report import ROOT
from .turns import OFFLINE

PAPERS = ROOT / "examples" / "pools"
STREET = "Quay Street"
EXAMPLE, EXAMPLE_TITLE = "ferry-lane-3", "3 Ferry Lane"


def lay_out(folder: Path, homes: int) -> Path:
    """Write the papers and the settings of a pool company with this many homes; returns the settings."""
    papers = folder / "papers"
    tenants = [
        {"name": f"quay-street-{number}", "sandbox": f"quay-{number}", "title": f"{number} {STREET}"}
        for number in range(1, homes + 1)
    ]
    _copy(PAPERS / "prices.json", papers / "prices.json", EXAMPLE_TITLE)
    example = PAPERS / "customers" / EXAMPLE
    for tenant in tenants:
        for source in (path for path in example.rglob("*") if path.is_file()):
            _copy(source, papers / "customers" / tenant["name"] / source.relative_to(example), tenant["title"])
    settings: dict[str, Any] = json.loads(OFFLINE.read_text(encoding="utf-8"))
    own = {"state_dir": str(folder / "state"), "papers": str(papers), "tenants": tenants}
    file = folder / "countersign.json"
    file.write_text(json.dumps({**settings, **own}, indent=2) + "\n", encoding="utf-8")
    return file


def _copy(source: Path, target: Path, title: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source.read_text(encoding="utf-8").replace(EXAMPLE_TITLE, title), encoding="utf-8")
