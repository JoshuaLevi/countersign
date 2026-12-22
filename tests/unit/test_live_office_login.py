"""The office's login: how the live check reads OpenClaw's answers, and what the page that we keep says."""

from __future__ import annotations

from typing import Any

import pytest

from tests.live.office_login import on_the_desk, outcome, spoken

pytestmark = pytest.mark.unit

ASKED, RAN = ("office", "What is on the desk?"), ("runs", "python3 desk.py today")
DESK = ("", '{\n  "ok": true,\n  "customer": "14 Dock Street",\n  "visits": []\n}')


@pytest.mark.parametrize(
    ("answer", "how"),
    [
        ({"ok": True, "payload": {}}, "answers"),
        ({"ok": False, "error": {"message": "missing scope: operator.admin"}}, "may not"),
        ({"ok": False, "error": {"message": "invalid config.get params: must have key"}}, "wants more"),
        ({"ok": False, "error": {}}, "wants more"),
    ],
)
def test_a_call_answers_may_not_be_made_or_wants_more(answer: dict[str, Any], how: str) -> None:
    assert outcome(answer) == how


def test_a_chat_is_who_said_what_and_what_the_agent_ran() -> None:
    chat = [
        {"role": "user", "content": "What is on the desk?"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "..."},
            {"type": "text", "text": " I'll look. "},
            {"type": "toolCall", "arguments": {"command": "python3 desk.py today"}},
            {"type": "toolCall", "arguments": {"path": "SKILL.md"}},
        ]},
        {"role": "toolResult", "content": [{"type": "text", "text": '{"ok": true}'}, {"type": "text", "text": " "}]},
    ]  # fmt: skip

    assert spoken(chat) == [
        ("office", "What is on the desk?"),
        ("agent", "I'll look."),
        ("runs", "python3 desk.py today"),
        ("", '{"ok": true}'),
    ]


@pytest.mark.parametrize(
    ("answer", "good"),
    [
        ((DESK, ("agent", "4 visits on the desk.")), True),
        ((("", "python3: can't open file '/sandbox/workspace/desk.py'"), ("agent", "4 visits.")), False),
        ((DESK, ("agent", "Stopped: {}")), False),
        ((DESK, ("", "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The request took too long.")), False),
        ((DESK,), False),
    ],
)
def test_an_answer_counts_when_it_comes_from_the_desk_of_this_customer(answer: tuple[tuple[str, str], ...], good: bool) -> None:
    """An earlier check only looked for an answer. The desk was not even there."""
    assert on_the_desk((ASKED, RAN, *answer), "14 Dock Street") is good
    assert not on_the_desk((ASKED, RAN, *answer), "3 Ferry Lane")
