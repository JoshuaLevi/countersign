"""The two made-up companies that come with the project: their papers add up, and only they know what each one does."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from countersign.config import Settings
from countersign.openclaw_setup import HOMES_DIR_NAME, PRICES_FILE_NAME
from countersign.scripted_model import load_plans
from tests.live.examples import EXAMPLES, Example, example_of

from .factories import make_settings

pytestmark = pytest.mark.unit

PROJECT = Path(__file__).resolve().parents[2]
SETTINGS = {
    "countersign.json": "pools", "countersign.offline.json": "pools", "countersign.rentals.json": "rentals",
}  # fmt: skip
SHARED = ("src/countersign", "openclaw")


@pytest.fixture(params=SETTINGS)
def settings(request: pytest.FixtureRequest) -> Settings:
    return Settings.load(PROJECT / request.param)


def dollars(text: str) -> Decimal:
    return Decimal(text.removeprefix("USD ").replace(",", ""))


def test_every_home_has_its_papers_and_the_stand_in_a_plan_for_every_visit(settings: Settings) -> None:
    homes = settings.papers / HOMES_DIR_NAME
    plans = load_plans(homes)
    assert set(plans) == {tenant.title for tenant in settings.tenants}
    assert {folder.name for folder in homes.iterdir()} == {tenant.name for tenant in settings.tenants}
    for tenant in settings.tenants:
        agreement = (homes / tenant.name / "agreement.md").read_text(encoding="utf-8")
        assert f"Between {settings.company} and the owner of {tenant.title}." in agreement
        assert set(plans[tenant.title].bills) == {path.stem for path in (homes / tenant.name / "visits").glob("*.md")}


def test_the_live_day_expects_what_the_papers_add_up_to(settings: Settings) -> None:
    listed = json.loads((settings.papers / PRICES_FILE_NAME).read_text(encoding="utf-8"))["prices"]
    price = {one["code"]: Decimal(one["price"]) for one in listed}
    plans = load_plans(settings.papers / HOMES_DIR_NAME)
    (home, other), day = settings.tenants, example_of(settings)
    expected = {home.title: (day.small, day.large, day.wrong), other.title: (day.other,)}
    for title, bills in expected.items():
        billed = {visit: bill.lines for visit, bill in plans[title].bills.items() if bill.lines}
        totals = {
            visit: sum(price[code] * Decimal(count) for code, count in (line.split(":") for line in lines))
            for visit, lines in billed.items()
        }
        assert totals == {bill.visit: dollars(bill.total) for bill in bills}


@pytest.mark.parametrize("day", EXAMPLES.values(), ids=list(EXAMPLES))
def test_only_the_small_bill_fits_the_limits_the_owner_signs(day: Example) -> None:
    assert dollars(day.small.total) <= day.daily <= day.monthly
    assert day.daily < dollars(day.large.total) < dollars(day.wrong.total)


def test_every_company_has_settings_and_a_day_of_its_own() -> None:
    companies = {folder.name for folder in (PROJECT / "examples").iterdir() if folder.is_dir()}
    assert companies == set(EXAMPLES) == set(SETTINGS.values())
    assert len({Settings.load(PROJECT / name).state_dir for name in SETTINGS}) == len(SETTINGS)
    with pytest.raises(SystemExit, match="pools, rentals"):
        example_of(make_settings())


def test_the_agent_and_the_checks_know_nothing_about_either_company() -> None:
    """Another company needs other papers and other settings, and no other code."""
    words = r"\bpools?\b|\brental|\brenter|blue heron|paper lantern|dock.street|ferry.lane|mill.road|elm.court"
    files = [
        file for folder in SHARED for file in (PROJECT / folder).rglob("*") if file.suffix in {".py", ".md", ".js"}
    ]
    texts = {str(file.relative_to(PROJECT)): file.read_text(encoding="utf-8") for file in files}
    assert texts and [name for name, text in texts.items() if re.search(words, text, re.IGNORECASE)] == []
