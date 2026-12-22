"""The messages to the owner that we keep: two for one bill, none for a small one, and never a link."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from countersign.config import Settings
from countersign.payer.bell import Bill, words
from tests.live.message import BOT_TOKEN, OWNER, linked

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
KEPT = ROOT / "docs" / "evidence" / "message.txt"


def test_the_owner_got_our_fixed_words_for_the_bill_and_for_the_answer() -> None:
    settings = Settings.load(ROOT / "countersign.offline.json")
    kept = KEPT.read_text(encoding="utf-8")
    messages = re.findall(rf"^Telegram gets, for {OWNER.target}:\n((?:  .+\n)+)", kept, re.MULTILINE)
    said = [words(settings.company, settings.tenants[0], Bill("", "", "USD 385.00", answers)) for answers in (0, 1)]

    assert [" ".join(message.split()) for message in messages] == said
    assert all("http" not in message for message in messages)


def test_the_small_bill_was_paid_before_the_first_message() -> None:
    before, _ = KEPT.read_text(encoding="utf-8").split("Telegram gets", 1)

    assert "USD 64.00, succeeded" in before
    assert "nobody had to be told" in before


def test_the_readme_says_to_type_what_the_proof_typed() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    apart, *typed = linked("http://127.0.0.1:1")

    assert apart[2] == "channels.telegram.apiRoot"  # only here: where the stand-in is
    for arguments in typed:
        assert " ".join(("openclaw --profile owner-messages", *arguments)).replace(BOT_TOKEN, "…") in readme
