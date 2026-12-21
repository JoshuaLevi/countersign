"""Text a customer signs has to look like its bytes.

A direction override can make "21" appear as "12", and a zero-width character
makes two different addresses look the same. Anything a screen would not show
as written is refused before it can reach an order slip.
"""

from __future__ import annotations

import unicodedata

# Control, format (direction marks, zero-width), line and paragraph separators,
# private use, surrogates and unassigned code points.
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cs", "Cn"})


def hidden_characters(text: str) -> tuple[str, ...]:
    """The code points in ``text`` that would not be shown as written, as U+XXXX."""
    return tuple(f"U+{ord(char):04X}" for char in text if unicodedata.category(char) in HIDDEN_CATEGORIES)
