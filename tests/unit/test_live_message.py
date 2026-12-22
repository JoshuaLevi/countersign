"""The messages to the owner that we keep: our fixed words, about two bills and a charge by hand, and never a link."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from countersign.config import Settings
from countersign.history import NOBODY, STANDING, Line
from countersign.payer.bell import Bill, about_bill, about_charge, words
from tests.live.message import BOT_TOKEN, OWNER, linked

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
KEPT = ROOT / "docs" / "evidence" / "message.txt"


def charged(total: str, yes: str) -> Line:
    return Line("", "", total, "", "", (), yes, "")


def test_the_owner_got_our_fixed_words() -> None:
    settings = Settings.load(ROOT / "countersign.offline.json")
    home, kept = settings.tenants[0], KEPT.read_text(encoding="utf-8")
    messages = re.findall(rf"^Telegram gets, for {OWNER.target}:\n((?:  .+\n)+)", kept, re.MULTILINE)
    news = (
        about_charge(home, charged("USD 64.00", STANDING)),
        about_bill(home, Bill("", "", "USD 385.00", answers=0)),
        about_bill(home, Bill("", "", "USD 385.00", answers=1)),
        about_charge(home, charged("USD 1,485.00", NOBODY)),
    )

    assert [" ".join(message.split()) for message in messages] == [words(settings.company, one) for one in news]
    assert all("http" not in message for message in messages)


def test_the_small_bill_was_paid_before_the_first_message() -> None:
    before, _ = KEPT.read_text(encoding="utf-8").split("Telegram gets", 1)

    assert "USD 64.00, succeeded" in before
    assert "nobody had to be asked" in before


def test_the_readme_says_to_type_what_the_proof_typed() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    apart, *typed = linked("http://127.0.0.1:1")

    assert apart[2] == "channels.telegram.apiRoot"  # only here: where the stand-in is
    for arguments in typed:
        assert " ".join(("openclaw --profile owner-messages", *arguments)).replace(BOT_TOKEN, "…") in readme
