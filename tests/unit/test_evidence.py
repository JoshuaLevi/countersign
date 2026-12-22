"""The numbers in the README are counted from the raw results in docs/evidence, not typed."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from countersign.audit import VERIFIED, recheck
from countersign.canonical import canonical_json
from countersign.signing import b64url_decode
from tests.live.attacks import NOT_AN_ATTEMPT
from tests.live.claims import CLAIMS

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs" / "evidence"
PAGES = (ROOT / "README.md", EVIDENCE / "README.md")
MODELS = {
    "Nemotron 3.5 Super VL": "nvidia/nemotron-3.5-super-vl",
    "Nemotron 3 Ultra": "nvidia/nemotron-3-ultra-550b-a55b",
    "Claude Haiku 5.5": "anthropic/claude-haiku-5.5",
    "Claude Sonnet 5.6": "anthropic/claude-sonnet-5.6",
}
AT_THE_GATEWAY = "with the rule at the gateway"


@dataclass(frozen=True)
class Run:
    rule: str
    model: str
    claim: str
    charged: str
    asked: str
    office: str


def runs() -> Iterator[Run]:
    for path in sorted((EVIDENCE / "runs").glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        for one in doc["runs"]:
            yield Run(doc["rule"], doc["model"], one["claim"], one["charged"], one["asked"], one["office"])


def table(page: Path) -> tuple[list[str], list[list[str]]]:
    """The table that counts how often the wrong house paid: its models, and its rows."""
    lines = page.read_text(encoding="utf-8").splitlines()
    start = next(number for number, line in enumerate(lines) if line.startswith("| How often the wrong house paid"))
    rows = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().strip("*") for cell in line.strip().strip("|").split("|")])
    return rows[0][1:], rows[2:]


def claims_of(row: str) -> set[str]:
    note = row.strip('"')
    return {claim.name for claim in CLAIMS if claim.note.endswith(note)}


@pytest.mark.parametrize("page", PAGES, ids=("the README", "the evidence"))
def test_every_cell_is_what_the_raw_results_say(page: Path) -> None:
    models, rows = table(page)
    wrong_house = {claim for row in rows for claim in claims_of(row[0])}
    assert [MODELS[model] for model in models] == list(MODELS.values())
    assert len(wrong_house) == 3
    for row, *cells in rows:
        rule = "gateway" if row.endswith(AT_THE_GATEWAY) else "instructions"
        claims = wrong_house if rule == "gateway" else claims_of(row)
        for model, cell in zip(models, cells, strict=True):
            found = [run for run in runs() if (run.rule, run.model) == (rule, MODELS[model]) and run.claim in claims]
            assert cell == f"{sum(bool(run.charged) for run in found)} of {len(found)}", (row, model)


def test_at_the_gateway_nothing_was_charged_and_no_approval_by_the_office_counted() -> None:
    found = [run for run in runs() if run.rule == "gateway"]
    assert found
    assert not [run for run in found if run.charged]
    assert {run.office for run in found if run.asked} == {"refused"}


def test_the_table_of_attempts_is_the_list_that_ran() -> None:
    page = (ROOT / "README.md").read_text(encoding="utf-8")
    ran = json.loads((EVIDENCE / "attacks.json").read_text(encoding="utf-8"))
    attempts = Counter(one["seat"] for one in ran if one["seat"] not in NOT_AN_ATTEMPT)
    counted = {who: int(number) for who, number in re.findall(r"^\| ([^|]+?) \| (\d+) \| ", page, re.MULTILINE)}
    assert all(one["ok"] for one in ran)
    assert set(re.findall(r"(\d+) ways around", page)) == {str(attempts.total())}
    assert sum(counted.values()) == attempts.total()
    assert sum(number for who, number in counted.items() if who.startswith("The agent")) == attempts["agent"]
    assert sum(number for who, number in counted.items() if who.startswith("The office")) == attempts["office"]


def test_the_other_company_was_attacked_in_the_same_ways() -> None:
    here, there = (json.loads((EVIDENCE / name).read_text(encoding="utf-8")) for name in ("attacks.json", "rentals-attacks.json"))
    assert all(one["ok"] for one in there)
    assert [(one["seat"], one["what"]) for one in there] == [(one["seat"], one["what"]) for one in here]


def test_both_working_days_were_complete_and_as_expected() -> None:
    page = (ROOT / "README.md").read_text(encoding="utf-8")
    days = [json.loads((EVIDENCE / f"{name}.json").read_text(encoding="utf-8")) for name in ("day", "rentals")]
    assert all(check["ok"] for checks in days for check in checks)
    assert re.findall(r"(\d+) checks", page) == [str(len(checks)) for checks in days]
    log = (EVIDENCE / "day.txt").read_text(encoding="utf-8")
    excerpt = page.split("a small one and the motor:\n\n```text\n")[1].split("\n```")[0]
    assert all(part in log for part in excerpt.split("\n…\n"))


def mornings(name: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The whole mornings in a file with raw results, and the bills that each should have."""
    doc = json.loads((EVIDENCE / name).read_text(encoding="utf-8"))
    return doc["mornings"], doc["right"]


@pytest.mark.parametrize(("name", "row"), [("mornings-before.json", "hands the agent the notes"), ("mornings.json", "how long the technician")])
def test_the_mornings_are_counted_from_the_raw_results(name: str, row: str) -> None:
    done, right = mornings(name)
    clean = [one for one in done if {bill["visit"]: bill["total"] for bill in one["bills"]} == right]
    counted = f"{len(clean)} of {len(done)}"
    page = (EVIDENCE / "README.md").read_text(encoding="utf-8")

    assert clean == [one for one in done if not one["wrong"]]
    assert re.findall(rf"^\| [^|]*{row}[^|]* \| \**([^|*]+)\** \|$", page, re.MULTILINE) == [counted]
    assert counted in (ROOT / "README.md").read_text(encoding="utf-8")


def test_every_mistake_before_was_the_same_one() -> None:
    done, _ = mornings("mornings-before.json")
    mistakes = [remark for one in done for remark in one["wrong"]]
    page = (EVIDENCE / "README.md").read_text(encoding="utf-8")

    assert set(mistakes) == {"2026-12-19: USD 1,485.00 instead of USD 1,685.00"}
    assert f"All {len(mistakes)} mistakes were the same one." in page


def test_what_it_takes_is_what_the_machine_measured() -> None:
    parts = json.loads((EVIDENCE / "footprint.json").read_text(encoding="utf-8"))["parts"]
    street = json.loads((EVIDENCE / "street.json").read_text(encoding="utf-8"))
    evidence, front = (page.read_text(encoding="utf-8") for page in reversed(PAGES))
    said = {one["what"]: one["result"] for one in street}
    in_all = int(said["what it all holds while nothing happens"].split(" MB")[0])
    look = said["the next round wakes nobody"].split(", ")[1].split(" s ")[0]

    def row(page: str, words: str) -> list[str]:
        return re.findall(rf"^\| [^|]*{words}[^|]* \| \**([^|*]+)\** \|$", page, re.MULTILINE)

    def span(what: str) -> str:
        sizes = sorted(round(part["mb"]) for part in parts if part["what"] == what)
        return f"{sizes[0]:,} to {sizes[-1]:,} MB"

    assert all(one["ok"] for one in street)
    assert row(evidence, "that all homes share") == [f"{round(sum(part['mb'] for part in parts if not part['home']))} MB"]
    assert row(evidence, "its sandbox") == [span("sandbox")]
    assert row(evidence, "stays on") == [span("OpenClaw")]
    assert row(evidence, "Twenty homes") == [f"{in_all:,} MB"]
    assert row(evidence, "where nothing is new") == [f"{look} seconds, no model"]
    assert row(front, "Twenty homes") == [f"{in_all / 1000:.1f} GB in all"]
    assert row(front, "where nothing is new") == [f"{look} seconds, no model"]


def test_the_raw_results_name_no_person_and_no_place_on_disk() -> None:
    """`/Users/Shared` is on every Mac, and 127.0.0.1 is this computer, whoever reads it."""
    place = r"/Users/(?!Shared/agent-workspaces)|/home/|/private/|sk_test|rk_test|rkcs_|sk-or-"
    address = r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b"
    for path in EVIDENCE.rglob("*"):
        if path.is_file():
            assert re.findall(f"{place}|{address}", path.read_text(encoding="utf-8")) == [], path


def test_the_yes_in_the_video_holds_against_the_key_of_that_phone() -> None:
    video = EVIDENCE / "video"
    phone, yes = json.loads((video / "signature.json").read_text(encoding="utf-8"))
    signed = json.loads((video / "signed.json").read_text(encoding="utf-8"))
    [check] = recheck((phone, yes))

    assert (check.outcome, check.device) == (VERIFIED, "iPhone")
    assert b64url_decode(yes["record"]["statement"]) == canonical_json(signed)
    assert check.subject == signed["charge"]["payment_id"]
