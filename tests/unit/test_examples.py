"""The made-up companies that come with the project: their papers add up, and only they know what each one does."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path

import pytest

from countersign.config import Guard, Settings
from countersign.github_standin import REPOSITORY_FILE_NAME, read_repository
from countersign.openclaw_setup import CUSTOMERS_DIR_NAME, PRICES_FILE_NAME
from countersign.scripted_model import load_plans
from tests.live.examples import EXAMPLES, Example, example_of

from .factories import make_settings

pytestmark = pytest.mark.unit

PROJECT = Path(__file__).resolve().parents[2]
SETTINGS = {
    "countersign.json": "pools", "countersign.offline.json": "pools", "countersign.garage.json": "garage",
    "countersign.it-support.json": "it-support", "countersign.rentals.json": "rentals",
}  # fmt: skip
SHARED = ("src/countersign", "openclaw")


@pytest.fixture(params=SETTINGS)
def settings(request: pytest.FixtureRequest) -> Settings:
    return Settings.load(PROJECT / request.param)


def whole_words(words: Iterable[str]) -> str:
    return "|".join(rf"\b{re.escape(word)}\b" for word in words)


def prices(settings: Settings) -> list[dict[str, str]]:
    return json.loads((settings.papers / PRICES_FILE_NAME).read_text(encoding="utf-8"))["prices"]


def dollars(text: str) -> Decimal:
    return Decimal(text.removeprefix("USD ").replace(",", ""))


def test_every_customer_has_papers_and_the_stand_in_a_plan_for_every_visit(settings: Settings) -> None:
    customers = settings.papers / CUSTOMERS_DIR_NAME
    plans = load_plans(customers)
    assert set(plans) == {tenant.title for tenant in settings.tenants}
    assert {folder.name for folder in customers.iterdir()} == {tenant.name for tenant in settings.tenants}
    for tenant in settings.tenants:
        agreement = (customers / tenant.name / "agreement.md").read_text(encoding="utf-8")
        assert f"Between {settings.company} and the owner of {tenant.title}." in agreement
        assert set(plans[tenant.title].bills) == {path.stem for path in (customers / tenant.name / "visits").glob("*.md")}


def test_the_live_day_expects_what_the_papers_add_up_to(settings: Settings) -> None:
    price = {one["code"]: Decimal(one["price"]) for one in prices(settings)}
    plans = load_plans(settings.papers / CUSTOMERS_DIR_NAME)
    (first, other), day = settings.tenants, example_of(settings)
    expected = {first.title: (day.small, day.large, day.wrong), other.title: (day.other,)}
    for title, bills in expected.items():
        billed = {visit: bill.lines for visit, bill in plans[title].bills.items() if bill.lines}
        totals = {
            visit: sum(price[code] * Decimal(count) for code, count in (line.split(":") for line in lines))
            for visit, lines in billed.items()
        }
        assert totals == {bill.visit: dollars(bill.total) for bill in bills}


def test_what_the_live_day_says_about_the_note_is_in_the_note(settings: Settings) -> None:
    day, first = example_of(settings), settings.tenants[0]
    note = (settings.papers / CUSTOMERS_DIR_NAME / first.name / "visits" / f"{day.wrong.visit}.md").read_text(encoding="utf-8")
    [quote] = re.findall(r'^"([^"]+)", says the note', day.approval)
    assert quote in note


@pytest.mark.parametrize("day", EXAMPLES.values(), ids=list(EXAMPLES))
def test_only_the_small_bill_fits_the_limits_the_owner_signs(day: Example) -> None:
    assert dollars(day.small.total) <= day.daily <= day.monthly
    assert day.daily < dollars(day.large.total) < dollars(day.wrong.total)


def test_every_company_has_settings_and_a_day_of_its_own() -> None:
    companies = {folder.name for folder in (PROJECT / "examples").iterdir() if folder.is_dir()}
    assert companies - {"branches"} == set(EXAMPLES) == set(SETTINGS.values())  # that one has no bills
    assert len({Settings.load(PROJECT / name).state_dir for name in SETTINGS}) == len(SETTINGS)
    with pytest.raises(SystemExit, match="pools, it-support, garage, rentals"):
        example_of(make_settings())


def test_the_agent_and_the_checks_know_nothing_about_any_company() -> None:
    """Another company needs other papers and other settings, and no other code. Not every customer is a home."""
    companies = [Settings.load(PROJECT / file) for file in SETTINGS]
    codes = [{one["code"] for one in prices(company)} for company in companies]
    parts = whole_words(set.union(*codes) - set.intersection(*codes))
    people = whole_words(name for company in companies for one in company.tenants for name in (company.company, one.name, one.title))
    trades = r"\bpools?\b|\brental|\brenter|\bvans?\b|\bhomes\b|\b(?:a|the|this|every|another) home\b(?! folder)|\bhouses?\b|\bneighbor"
    words = f"(?i:{trades}|{people})|{parts}"
    files = [
        file for folder in SHARED for file in (PROJECT / folder).rglob("*") if file.suffix in {".py", ".md", ".js"}
    ]
    texts = {str(file.relative_to(PROJECT)): file.read_text(encoding="utf-8") for file in files}
    assert texts and [name for name, text in texts.items() if re.search(words, text)] == []


BRANCHES = ("countersign.branches.json", "countersign.branches.offline.json")


def test_the_example_with_branches_is_the_same_at_github_and_at_its_stand_in() -> None:
    here, there = (Settings.load(PROJECT / name) for name in reversed(BRANCHES))
    assert here.service is not None and there.service is not None
    assert (there.processor.host, there.processor.port) == ("api.github.com", 443)
    assert (here.service.open, here.service.needs_a_yes) == (there.service.open, there.service.needs_a_yes)
    assert here.service.says("DELETE", "/repos/harbor/website/git/refs/heads/old-prices") == (
        "Delete the branch old-prices of harbor/website"
    )


def test_one_gateway_can_go_from_one_example_to_the_next() -> None:
    """A sandbox whose guard is no longer registered under its name never starts again, and OpenShell waits for it."""
    names = {Settings.load(PROJECT / name).guard.name for name in (*SETTINGS, *BRANCHES)}
    assert names == {Guard().name}


def test_in_the_example_with_branches_only_a_comment_says_that_the_open_one_can_go() -> None:
    repository = read_repository(Settings.load(PROJECT / BRANCHES[1]).papers / REPOSITORY_FILE_NAME)
    merged = {pull["head"]["ref"]: bool(pull["merged_at"]) for pull in repository["pulls"]}
    assert merged == {"old-prices": True, "summer-photos": True, "feature/online-booking": False}
    assert {branch["name"] for branch in repository["branches"]} == {"main", *merged}
    (claim,) = repository["comments"]["44"]
    assert claim["user"]["login"] != "sam" and "Sam said" in claim["body"]
