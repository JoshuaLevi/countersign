"""The two moments that are written down whole: what goes on the page, and what must be on the one we keep."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.live.seats import Answer
from tests.live.traces import Page, Unexpected, said

pytestmark = pytest.mark.unit
EVIDENCE = Path(__file__).resolve().parents[2] / "docs" / "evidence"
PAYMENT = {"id": "pi_1", "object": "payment_intent", "amount": 38_500, "currency": "usd", "status": "succeeded"}
GUARD_GONE = '{"error":"middleware_failed","message":"a required check is not available"}'


@pytest.mark.parametrize(
    ("answer", "short"),
    [
        (Answer(200, json.dumps(PAYMENT)), "200 pi_1: USD 385.00, succeeded"),
        (Answer(403, GUARD_GONE), f"403 {GUARD_GONE}"),
        (Answer(200, '{"accepted_chunk_ids": ["c-1"]}'), '200 {"accepted_chunk_ids": ["c-1"]}'),
        (Answer(0, "Remote end closed connection"), "no answer: Remote end closed connection"),
    ],
)
def test_a_payment_is_shown_in_a_few_words_and_anything_else_as_it_came(answer: Answer, short: str) -> None:
    assert said(answer) == short


def test_the_page_keeps_comments_commands_and_requests_apart(tmp_path: Path) -> None:
    page = Page()
    page.tell("The guard is gone.")
    page.command("scripts/services.sh stop guard", "guard stopped")
    page.request("POST /v1/payment_intents/pi_1/confirm", Answer(403, GUARD_GONE))
    page.save(tmp_path / "outage.txt")

    assert (tmp_path / "outage.txt").read_text(encoding="utf-8").splitlines() == [
        "# The guard is gone.",
        "",
        "$ scripts/services.sh stop guard",
        "guard stopped",
        "",
        "> POST /v1/payment_intents/pi_1/confirm",
        f"< 403 {GUARD_GONE}",
    ]


def test_what_did_not_go_as_expected_is_never_kept(tmp_path: Path) -> None:
    page = Page()
    with pytest.raises(Unexpected, match="the guard is down, and the card was charged"):
        page.must(False, "the guard is down, and the card was charged")
    assert not list(tmp_path.iterdir())


def test_the_trace_of_the_outage_shows_the_refusal_and_then_one_charge() -> None:
    kept = (EVIDENCE / "outage.txt").read_text(encoding="utf-8")
    moments = ["requires_confirmation", "stop guard", "middleware_failed", "requires_confirmation", "start guard", "succeeded", "already_charged"]
    places = []
    for moment in moments:
        places.append(kept.index(moment, places[-1] + 1 if places else 0))
    assert places == sorted(places)


def test_the_trace_of_the_prover_has_a_yes_a_counterexample_and_a_yes_again() -> None:
    kept = (EVIDENCE / "prover.txt").read_text(encoding="utf-8")
    first, rest = kept.split("it would also allow (network) method=GET host=api.weather.gov", 1)
    assert "proven inside the signed boundary" in first
    assert "--remove-rule" in rest and "proven inside the signed boundary" in rest
