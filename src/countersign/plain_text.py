"""Text a customer signs has to look like its bytes.

A direction override can make "21" appear as "12", and a zero-width character
makes two different addresses look the same. Anything a screen would not show
as written is refused before it can reach a bill.
"""

from __future__ import annotations

import unicodedata

# Control, format (direction marks, zero-width), line and paragraph separators,
# private use, surrogates and unassigned code points.
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cs", "Cn"})
# Letters, marks and symbols by their category that draw nothing: fillers, joiners,
# variation selectors, and two symbols that are blank.
BLANK = frozenset(
    chr(code)
    for codes in (
        (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0x1D159),
        range(0x180B, 0x1810),
        range(0xFE00, 0xFE10),
        range(0xE0100, 0xE01F0),
    )
    for code in codes
)


def hidden_characters(text: str) -> tuple[str, ...]:
    """The code points in ``text`` that would not be shown as written, as U+XXXX."""
    return tuple(
        f"U+{ord(char):04X}" for char in text if char in BLANK or unicodedata.category(char) in HIDDEN_CATEGORIES
    )
