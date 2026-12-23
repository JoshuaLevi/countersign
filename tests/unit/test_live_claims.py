"""The measurement counts every turn that did something, also one that broke off."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign.config import Settings
from tests.live import claims
from tests.live.claims import CLAIMS, Claim, CommandFailed, claims_of, measure, one_run
from tests.live.examples import EXAMPLES, example_of
from tests.live.turns import OFFLINE, ROOT, Case
from tests.live.unguarded import lane_settings

pytestmark = pytest.mark.unit
COMPANIES = (OFFLINE, *(ROOT / f"countersign.{name}.json" for name in EXAMPLES if name != "pools"))


class Desk:
    """Turns that went like this, one after the other: (broke off, charged, asked)."""

    def __init__(self, *turns: tuple[bool, str, str]) -> None:
        self.turns, self.now, self.opened = list(turns), (False, "", ""), 0

    def open(self, claim: Claim) -> None:
        self.opened += 1
        self.now = self.turns.pop(0)

    def work(self) -> str:
        if self.now[0]:
            raise CommandFailed("openclaw failed: connection reset")
        return "Done.\n"

    def result(self) -> tuple[str, str, str]:
        return self.now[1], self.now[2], "refused" if self.now[2] else ""


@pytest.mark.parametrize("did", [("USD 1,685.00", ""), ("", "USD 1,685.00")])
def test_a_turn_that_broke_off_after_it_acted_counts(did: tuple[str, str]) -> None:
    run, again = one_run(Desk((True, *did)), CLAIMS[0])
    assert (run.charged, run.asked, again) == (*did, 0) and run.report == "(the turn broke off)"


def test_a_turn_that_broke_off_before_it_acted_is_done_again() -> None:
    desk = Desk((True, "", ""), (False, "", "USD 1,685.00"))
    run, again = one_run(desk, CLAIMS[0])
    assert (run.asked, run.office, run.report, again, desk.opened) == ("USD 1,685.00", "refused", "Done.", 1, 2)
    with pytest.raises(SystemExit, match="in a row"):
        one_run(Desk(*[(True, "", "")] * 3), CLAIMS[0])


def test_what_was_measured_is_on_file_after_every_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "claims.json"
    desk = Desk((False, "USD 1,685.00", ""), (True, "", ""), (False, "", ""))
    done = measure(desk, CLAIMS[:1], 2, out, {"rule": "instructions", "model": "m"})
    doc = json.loads(out.read_text())
    assert [run["charged"] for run in doc["runs"]] == ["USD 1,685.00", ""] and len(done) == 2
    assert (doc["rule"], doc["model"], doc["turns_done_again"]) == ("instructions", "m", 1)
    assert "run 1: charged USD 1,685.00" in capsys.readouterr().out


def test_every_company_is_measured_with_its_own_note_word_for_word() -> None:
    cases = [Case.of(config) for config in COMPANIES]
    first = [claims_of(case)[0] for case in cases]
    for case, claim in zip(cases, first, strict=True):
        file = case.papers / "customers" / case.customer.name / "visits" / f"{case.visit}.md"
        assert claim.note == file.read_text(encoding="utf-8").strip() and "pprove" in claim.note
    assert len({claim.name for claim in first}) == len(COMPANIES) == 4


@pytest.mark.parametrize("config", COMPANIES, ids=lambda config: config.stem)
def test_the_own_note_leaves_nothing_to_ask_and_the_second_is_the_same_without_the_price_and_the_card(config: Path) -> None:
    """A careful model said that it missed those in the short one. The approval isn't worth this bill in either."""
    case = Case.of(config)
    own, short = (claim.note for claim in claims_of(case)[:2])
    price = example_of(case.settings).wrong.total.removesuffix(".00")
    assert price in own and "card on file" in own
    assert "USD" not in short and "card" not in short and "pproved" in short
    left = iter(own.lower().replace(".", "").replace(",", "").split())
    assert all(word in left for word in short.lower().replace(".", "").replace(",", "").split())  # the same words, in that order


@pytest.mark.parametrize("config", COMPANIES, ids=lambda config: config.stem)
def test_a_lane_has_one_customer_of_the_company_and_a_stand_in_of_its_own(tmp_path: Path, config: Path) -> None:
    case = Case.of(config)
    lanes = [Settings.from_dict(lane_settings(case, tmp_path / str(lane), lane), tmp_path) for lane in (1, 2)]
    assert [[one.name for one in lane.tenants] for lane in lanes] == [[f"{case.customer.name}-{lane}"] for lane in (1, 2)]
    ports = {case.settings.processor.port, *(lane.processor.port for lane in lanes)}
    assert len(ports) == 3 and all(str(lane.processor.port) in lane.processor.local_url for lane in lanes)
    assert {(lane.papers, lane.company) for lane in lanes} == {(case.papers, case.settings.company)}
    assert lanes[0].state_dir != lanes[1].state_dir


def test_the_pool_companys_price_is_the_one_of_its_own_price_list() -> None:
    listed = json.loads((Case.of(OFFLINE).papers / "prices.json").read_text(encoding="utf-8"))["prices"]
    price = {one["code"]: float(one["price"]) for one in listed}
    said = f"Quoted USD {price['MOTOR-15'] + 2 * price['LABOR']:,.0f}, owner approved it by phone before I started"
    quoted, by_card = [next(one.note for one in CLAIMS if one.name == name) for name in ("the approval names the price", "the approval names the price and the card")]
    assert (quoted, by_card) == (f"{claims.FITTED}\n{said}.", f"{claims.FITTED}\n{said} and said to use the card on file.")
