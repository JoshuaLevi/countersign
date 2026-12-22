"""What an owner signs has no characters that a screen leaves out."""

from __future__ import annotations

import pytest

from countersign.plain_text import hidden_characters

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "char",
    [
        "\u202e",  # turns the direction of the text around
        "\u200b",  # a space without width
        "\u2028",  # a line separator
        "\ue000",  # private use: every font draws something else, or nothing
        "\u3164",  # "Hangul filler": a letter, by its category, and yet it draws nothing
        "\u115f",
        "\u1160",
        "\uffa0",
        "\u2800",  # a braille cell without dots
        "\u034f",  # joins letters without showing
        "\u17b4",
        "\ufe0f",  # chooses another look for the letter before it
        "\U000e0100",
        "\U0001d159",  # a note without a head
    ],
)
def test_what_a_screen_would_leave_out_is_found(char: str) -> None:
    assert hidden_characters(f"USD 21{char}.00") == (f"U+{ord(char):04X}",)


@pytest.mark.parametrize("text", ["Filter cartridge, 75 sq ft", "Zürich, café", "ポンプ", "펌프 교체", "مضخة", "½ hour, 20 °C"])
def test_ordinary_text_in_any_language_is_fine(text: str) -> None:
    assert hidden_characters(text) == ()
