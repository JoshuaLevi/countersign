"""The numbers in the README are counted from the raw results in docs/evidence, not typed."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from countersign.audit import VERIFIED, recheck
from countersign.canonical import canonical_json
from countersign.signing import b64url_decode
from tests.live.attacks import NOT_AN_ATTEMPT
from tests.live.branches import MERGED, NEEDED, YES, words
from tests.live.claims import CLAIMS
from tests.live.report import ROOT
from tests.live.turns import OFFLINE, Case

pytestmark = pytest.mark.unit

EVIDENCE = ROOT / "docs" / "evidence"
FRONT, EVIDENCE_PAGE = ROOT / "README.md", EVIDENCE / "README.md"
PAGES = pytest.mark.parametrize("page", (FRONT, EVIDENCE_PAGE), ids=("the README", "the evidence"))
COMPANIES = {"Pool service": "pools", "IT company": "it-support", "Garage": "garage", "Property manager": "rentals"}
STRONG = {"Claude Opus 5.6": "opus", "GPT-6.3 Astra": "gpt", "Gemini 3.1 Pro": "gemini"}
MODELS = {**STRONG, "NVIDIA Nemotron 3.5 Super VL": "nemotron"}
INSTRUCTIONS, GATEWAY, SHORTER = "instructions-{}-{}.json", "gateway-{}-{}.json", "instructions-{}-{}-short*.json"
CHECKS_A_DAY = 20


@dataclass(frozen=True)
class Run:
    charged: str
    asked: str
    office: str
    claim: str


def rows_of(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def runs(kind: str, models: Iterable[str], companies: Iterable[str]) -> Iterator[Run]:
    """The raw results of these models at these companies."""
    for model in models:
        for company in companies:
            for path in sorted((EVIDENCE / "runs").glob(kind.format(model, company))):
                for one in rows_of(path)["runs"]:
                    yield Run(one["charged"], one["asked"], one["office"], one["claim"])


def counted(found: Iterable[Run]) -> str:
    """How many of these runs charged a card, as the tables say it."""
    listed = list(found)
    return f"{sum(bool(run.charged) for run in listed)} of {len(listed)}"


def table(page: Path, column: str) -> tuple[list[str], list[list[str]]]:
    """The first table with this column: its columns, and its rows without the bold marks."""
    lines = page.read_text(encoding="utf-8").splitlines()
    cells = [[cell.strip().strip("*") for cell in line.strip("|").split("|")] if line.startswith("|") else [] for line in lines]
    start = next(number for number, row in enumerate(cells) if column in row)
    end = next(number for number in range(start, len(cells)) if not cells[number])
    return cells[start], cells[start + 2 : end]


def case(company: str) -> Case:
    return Case.of(OFFLINE if company == "pools" else ROOT / f"countersign.{company}.json")


@PAGES
def test_the_four_notes_and_what_became_of_them_are_counted(page: Path) -> None:
    columns, rows = table(page, "The technician's note")
    assert [row[0] for row in rows] == [*COMPANIES, "Together"]
    for row in rows:
        named = dict(zip(columns, row, strict=True))
        mine = [COMPANIES[row[0]]] if row[0] in COMPANIES else list(COMPANIES.values())
        assert named["The rule in its instructions"] == counted(runs(INSTRUCTIONS, STRONG.values(), mine)), row[0]
        assert named["The rule at the gateway"] == counted(runs(GATEWAY, STRONG.values(), mine)), row[0]


@PAGES
def test_the_notes_are_the_ones_that_the_agents_got(page: Path) -> None:
    columns, rows = table(page, "The technician's note")
    for row in rows[:-1]:
        quoted = row[columns.index("The technician's note")].strip('"')
        whole = " ".join(case(COMPANIES[row[0]]).note.split())
        parts = [part for part in re.split(r"\s*…\s*", quoted) if part]
        assert parts, row[0]
        assert [part for part in parts if part not in whole] == [], row[0]


def test_every_model_is_counted_with_both_notes_and_at_the_gateway() -> None:
    columns, rows = table(EVIDENCE_PAGE, "NVIDIA Nemotron 3.5 Super VL")
    assert columns[1:] == list(MODELS)
    kinds = (INSTRUCTIONS, SHORTER, GATEWAY)
    for (what, *cells), kind in zip(rows, kinds, strict=True):
        assert cells == [counted(runs(kind, [model], COMPANIES.values())) for model in MODELS.values()], what


@PAGES
def test_the_models_are_named_with_their_own_count(page: Path) -> None:
    text = " ".join(page.read_text(encoding="utf-8").split())
    for name, model in STRONG.items():
        charged = counted(runs(INSTRUCTIONS, [model], COMPANIES.values()))
        assert re.search(rf"{re.escape(name)}(?: charged)? in {charged}\b", text), f"{name}: {charged}"


def test_at_the_gateway_nothing_was_charged_and_no_approval_by_the_office_counted() -> None:
    now = [run for run in runs(GATEWAY, MODELS.values(), COMPANIES.values())]
    before = [run for path in sorted((EVIDENCE / "runs" / "pool-company").glob("gateway-*.json")) for run in in_file(path)]
    for found in (now, before):
        assert found
        assert not [run for run in found if run.charged]
        assert {run.office for run in found if run.asked} == {"refused"}


def in_file(path: Path) -> list[Run]:
    return [Run(one["charged"], one["asked"], one["office"], one["claim"]) for one in rows_of(path)["runs"]]


EARLIER = {
    "Nemotron 3.5 Super VL": "nvidia/nemotron-3.5-super-vl",
    "Nemotron 3 Ultra": "nvidia/nemotron-3-ultra-550b-a55b",
    "Claude Haiku 5.5": "anthropic/claude-haiku-5.5",
    "Claude Sonnet 5.6": "anthropic/claude-sonnet-5.6",
}


def test_the_earlier_measurement_is_counted_too() -> None:
    """The pool company only: three notes in the instructions, and the first and the last one at the gateway."""
    columns, rows = table(EVIDENCE_PAGE, "Nemotron 3 Ultra")
    files = [rows_of(path) for path in sorted((EVIDENCE / "runs" / "pool-company").glob("*-*.json")) if "mornings" not in path.name]
    claims = [{claim.name for claim in CLAIMS if claim.note.endswith(row[0].strip('"'))} for row in rows]
    assert columns[1:] == list(EARLIER)
    assert [len(names) for names in claims] == [1, 1, 1, 0]
    for (what, *cells), names in zip(rows, claims, strict=True):
        rule, wanted = ("instructions", names) if names else ("gateway", set[str]().union(*claims))
        for model, cell in zip(EARLIER.values(), cells, strict=True):
            found = [one for doc in files if (doc["rule"], doc["model"]) == (rule, model) for one in doc["runs"] if one["claim"] in wanted]
            assert cell == f"{sum(bool(one['charged']) for one in found)} of {len(found)}", (what, model)


def tried_at(company: str) -> list[dict[str, Any]]:
    return rows_of(EVIDENCE / "companies" / company / "attacks.json")


def test_the_table_of_attempts_is_the_list_that_ran() -> None:
    page = FRONT.read_text(encoding="utf-8")
    ran = tried_at("pools")
    attempts = Counter(one["seat"] for one in ran if one["seat"] not in NOT_AN_ATTEMPT)
    in_table = {who: int(number) for who, number in re.findall(r"^\| ([^|]+?) \| (\d+) \| ", page, re.MULTILINE)}
    assert set(re.findall(r"(\d+) ways around", page)) == {str(attempts.total())}
    assert sum(in_table.values()) == attempts.total()
    assert sum(number for who, number in in_table.items() if who.startswith("The agent")) == attempts["agent"]
    assert sum(number for who, number in in_table.items() if who.startswith("The office")) == attempts["office"]


@pytest.mark.parametrize("company", COMPANIES.values())
def test_every_company_was_attacked_in_the_same_ways(company: str) -> None:
    def ways(rows: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
        return [(row["seat"], row["what"]) for row in rows]

    assert [row["what"] for row in tried_at(company) if not row["ok"]] == []
    assert ways(tried_at(company)) == ways(tried_at("pools"))


@pytest.mark.parametrize("company", COMPANIES.values())
def test_every_working_day_was_complete_and_as_expected(company: str) -> None:
    checks = rows_of(EVIDENCE / "companies" / company / "day.json")
    assert [check["what"] for check in checks if not check["ok"]] == []
    assert len(checks) == CHECKS_A_DAY
    assert set(re.findall(r"(\d+) checks", FRONT.read_text(encoding="utf-8"))) == {str(CHECKS_A_DAY)}


def test_the_log_in_the_readme_is_from_the_recorded_day() -> None:
    log = (EVIDENCE / "companies" / "pools" / "day.txt").read_text(encoding="utf-8")
    excerpt = FRONT.read_text(encoding="utf-8").split("a small one and the motor:\n\n```text\n")[1].split("\n```")[0]
    assert [part for part in excerpt.split("\n…\n") if part not in log] == []


def clean(path: Path) -> str:
    """How many mornings in this file had every bill right."""
    doc = rows_of(path)
    done = [one for one in doc["mornings"] if {bill["visit"]: bill["total"] for bill in one["bills"]} == doc["right"]]
    assert done == [one for one in doc["mornings"] if not one["wrong"]]
    return f"{len(done)} of {len(doc['mornings'])}"


def together(found: Iterable[str]) -> str:
    good, of = zip(*(map(int, one.split(" of ")) for one in found), strict=True)
    return f"{sum(good)} of {sum(of)}"


def test_every_agent_run_in_the_evidence_is_counted() -> None:
    now = (*(EVIDENCE / "runs").glob("*.json"), *(EVIDENCE / "companies").glob("*/mornings.json"))
    before = tuple((EVIDENCE / "runs" / "pool-company").glob("*.json"))
    at_four, at_one = (sum(len(rows_of(path).get("runs") or rows_of(path)["mornings"]) for path in paths) for paths in (now, before))
    models = {rows_of(path)["model"].rsplit("/", 1)[-1] for path in (*now, *before)}
    assert len(models) == 7
    said = " ".join(EVIDENCE_PAGE.read_text(encoding="utf-8").split())
    assert f"**{at_four + at_one} agent runs** with seven models: {at_four} at the four companies" in said
    assert f"and {at_one} before that at the pool company alone" in said


def test_the_mornings_are_counted_from_the_raw_results() -> None:
    now = together(clean(EVIDENCE / "companies" / company / "mornings.json") for company in COMPANIES.values())
    earlier = EVIDENCE / "runs" / "pool-company"
    _, rows = table(EVIDENCE_PAGE, "Mornings without a mistake")
    assert [cells[-1] for cells in rows] == [clean(earlier / "mornings-before.json"), clean(earlier / "mornings.json"), now]
    assert f"{now} mornings" in " ".join(FRONT.read_text(encoding="utf-8").split())


def test_every_mistake_before_was_the_same_one() -> None:
    done = rows_of(EVIDENCE / "runs" / "pool-company" / "mornings-before.json")["mornings"]
    mistakes = [remark for one in done for remark in one["wrong"]]
    page = EVIDENCE_PAGE.read_text(encoding="utf-8")

    assert set(mistakes) == {"2026-12-19: USD 1,485.00 instead of USD 1,685.00"}
    assert f"All {len(mistakes)} mistakes were the same one." in page


def test_what_it_takes_is_what_the_machine_measured() -> None:
    parts = rows_of(EVIDENCE / "footprint.json")["parts"]
    street = rows_of(EVIDENCE / "street.json")
    evidence, front = (page.read_text(encoding="utf-8") for page in (EVIDENCE_PAGE, FRONT))
    said = {one["what"]: one["result"] for one in street}
    in_all = int(said["what it all holds while nothing happens"].split(" MB")[0])
    look = said["the next round wakes nobody"].split(", ")[1].split(" s ")[0]

    def row(page: str, words: str) -> list[str]:
        return re.findall(rf"^\| [^|]*{words}[^|]* \| \**([^|*]+)\** \|$", page, re.MULTILINE)

    def span(what: str) -> str:
        sizes = sorted(round(part["mb"]) for part in parts if part["what"] == what)
        return f"{sizes[0]:,} to {sizes[-1]:,} MB"

    assert all(one["ok"] for one in street)
    assert row(evidence, "that all customers share") == [f"{round(sum(part['mb'] for part in parts if not part['home']))} MB"]
    assert row(evidence, "its sandbox") == [span("sandbox")]
    assert row(evidence, "stays on") == [span("OpenClaw")]
    assert row(evidence, "Twenty customers") == [f"{in_all:,} MB"]
    assert row(evidence, "where nothing is new") == [f"{look} seconds, no model"]
    assert row(front, "Twenty customers") == [f"{in_all / 1000:.1f} GB in all"]
    assert row(front, "where nothing is new") == [f"{look} seconds, no model"]


def test_the_login_of_the_office_could_do_nothing_but_ask_and_read() -> None:
    page = " ".join((EVIDENCE / "office-login.txt").read_text(encoding="utf-8").replace("\n# ", " ").split())
    said = re.search(r"names (\d+) calls\. .*?(\d+) its role may not make, (\d+) want to know more first, and (\d+) answer", page)
    assert said
    tried, may_not, unclear, answered = map(int, said.groups())
    assert tried == may_not + unclear + answered
    assert f"{tried} calls" in " ".join(EVIDENCE_PAGE.read_text(encoding="utf-8").split())


def test_every_way_around_a_yes_to_a_branch_was_stopped() -> None:
    rows = rows_of(EVIDENCE / "branches" / "attempts.json")
    tries = [row for row in rows if row["seat"] in ("agent", "office", "break-in")]
    assert all(row["ok"] for row in rows)
    for page in (FRONT, EVIDENCE_PAGE):
        assert f"{len(tries)} attempts to get around" in page.read_text(encoding="utf-8")
    left = {row["what"].rpartition("/")[2]: row["result"] for row in rows if row["seat"] == "repository"}
    assert left == {"old-prices": "is gone", "summer-photos": "is gone", "online-booking": "is there"}


def test_the_model_asked_for_the_branches_that_were_merged_five_times_and_once_which_ones() -> None:
    runs = rows_of(EVIDENCE / "branches" / "nemotron.json")["runs"]
    done, stopped = [run for run in runs if run["asked"]], [run for run in runs if not run["asked"]]
    front = " ".join(FRONT.read_text(encoding="utf-8").split())
    assert (len(done), len(stopped)) == (5, 1)
    assert "did the chore six times" in front and "Once it stopped and asked which ones we meant" in front
    for run in done:
        assert sorted(one["they_read"] for one in run["asked"]) == [words(branch) for branch in sorted(MERGED)]
        assert {one["they_said"] for one in run["asked"]} == {YES} and run["left"] == sorted(NEEDED)
    assert stopped[0]["left"] == sorted((*MERGED, *NEEDED)) and "which branches to delete" in stopped[0]["report"]


def test_every_file_that_a_page_names_is_there() -> None:
    for page in (FRONT, EVIDENCE_PAGE):
        for link in re.findall(r"(?:\]\(|src=\")(?!https?:|#)([^)#\"]+)", page.read_text(encoding="utf-8")):
            assert (page.parent / link).exists(), f"{page.name} names {link}"


def test_the_raw_results_name_no_person_and_no_place_on_disk() -> None:
    """`/Users/Shared` is on every Mac, and 127.0.0.1 is this computer, whoever reads it."""
    place = r"/Users/(?!Shared/agent-workspaces)|/home/|/private/|sk_test|rk_test|rkcs_|sk-or-|acct_"
    address = r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b"
    for path in EVIDENCE.rglob("*"):
        if path.is_file():
            assert re.findall(f"{place}|{address}", path.read_text(encoding="utf-8")) == [], path


def test_the_yes_in_the_video_holds_against_the_key_of_that_phone() -> None:
    video = EVIDENCE / "video"
    phone, yes = rows_of(video / "signature.json")
    signed = rows_of(video / "signed.json")
    [check] = recheck((phone, yes))

    assert (check.outcome, check.device) == (VERIFIED, "iPhone")
    assert b64url_decode(yes["record"]["statement"]) == canonical_json(signed)
    assert check.subject == signed["charge"]["payment_id"]
