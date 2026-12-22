"""The street of homes with which the live check of the rounds works."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign.config import Settings
from tests.live.footprint import recorded
from tests.live.street import lay_out

pytestmark = pytest.mark.unit


def test_every_home_in_the_street_has_papers_of_its_own(tmp_path: Path) -> None:
    settings = Settings.load(lay_out(tmp_path, 3))
    assert [home.title for home in settings.tenants] == ["1 Quay Street", "2 Quay Street", "3 Quay Street"]
    assert len({home.sandbox for home in settings.tenants}) == 3
    for home in settings.tenants:
        papers = settings.papers / "customers" / home.name
        assert home.title in (papers / "agreement.md").read_text(encoding="utf-8")
        assert json.loads((papers / "stand-in.json").read_text(encoding="utf-8"))["customer"] == home.title
        assert len(list((papers / "visits").glob("*.md"))) == 2
        assert "Ferry Lane" not in "".join(p.read_text(encoding="utf-8") for p in papers.rglob("*") if p.is_file())


def test_a_service_that_was_never_started_has_no_process(tmp_path: Path) -> None:
    (tmp_path / "guard.pid").write_text("4242\n")
    assert (recorded("guard", tmp_path), recorded("rounds", tmp_path)) == (4242, 0)
