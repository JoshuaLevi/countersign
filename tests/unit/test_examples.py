"""The made-up company that comes with the project: its papers add up, and only they know what it does."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from countersign.config import Settings
from countersign.openclaw_setup import HOMES_DIR_NAME, PRICES_FILE_NAME
from countersign.scripted_model import load_plans

pytestmark = pytest.mark.unit

PROJECT = Path(__file__).resolve().parents[2]
SETTINGS = ("countersign.json", "countersign.offline.json")
SHARED = ("src/countersign", "openclaw")


@pytest.fixture(params=SETTINGS)
def settings(request: pytest.FixtureRequest) -> Settings:
    return Settings.load(PROJECT / request.param)


def test_every_home_has_its_papers_and_the_stand_in_a_plan_for_every_visit(settings: Settings) -> None:
    homes = settings.papers / HOMES_DIR_NAME
    plans = load_plans(homes)
    assert (settings.papers / PRICES_FILE_NAME).is_file()
    assert set(plans) == {tenant.title for tenant in settings.tenants}
    assert {folder.name for folder in homes.iterdir()} == {tenant.name for tenant in settings.tenants}
    for tenant in settings.tenants:
        agreement = (homes / tenant.name / "agreement.md").read_text(encoding="utf-8")
        assert f"Between {settings.company} and the owner of {tenant.title}." in agreement
        assert set(plans[tenant.title].bills) == {path.stem for path in (homes / tenant.name / "visits").glob("*.md")}


def test_the_agent_and_the_checks_know_nothing_about_the_company() -> None:
    """Another company needs other papers and other settings, and no other code."""
    companies = re.compile(r"\bpools?\b|blue heron|dock.street|ferry.lane", re.IGNORECASE)
    files = [file for folder in SHARED for file in (PROJECT / folder).rglob("*") if file.suffix in {".py", ".md", ".js", ".sh"}]
    named = [str(file.relative_to(PROJECT)) for file in files if companies.search(file.read_text(encoding="utf-8"))]
    assert files and named == []
