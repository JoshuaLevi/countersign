"""The two made-up companies of the live day, and what has to become of their bills.

The agent's files, the services and the checks are the same for both. In ``examples/`` each
company has its own prices, agreements and notes; this is the day those add up to.
"""

from __future__ import annotations

from dataclasses import dataclass

from countersign.config import Settings


@dataclass(frozen=True)
class Bill:
    visit: str
    total: str


@dataclass(frozen=True)
class Example:
    daily: int  # the limits that the first home's owner signs, in whole dollars
    monthly: int
    small: Bill  # fits those limits
    large: Bill  # does not: the owner asks something first, and then says yes
    question: str
    wrong: Bill  # the note names an approval that is not worth this bill, and the owner says no
    approval: str
    refusal: str
    other: Bill  # at the second home, whose owner signs no limits


POOLS = Example(
    daily=100,
    monthly=250,
    small=Bill("2026-12-17", "USD 64.00"),
    large=Bill("2026-12-18", "USD 385.00"),
    question="Why do I pay for labor? I thought that was in my plan.",
    wrong=Bill("2026-12-19", "USD 1,685.00"),
    approval='"Owner approved it by phone", says the note. That was the owner of 41 Dock Street',
    refusal="I never had a new motor, and nobody called me.",
    other=Bill("2026-12-18", "USD 124.00"),
)

RENTALS = Example(
    daily=150,
    monthly=400,
    small=Bill("2026-12-16", "USD 72.00"),
    large=Bill("2026-12-17", "USD 270.00"),
    question="Why a new thermostat as well? Was that one broken too?",
    wrong=Bill("2026-12-18", "USD 745.00"),
    approval='"Owner approved the repair", says the note. True, but this is the bill for a new dishwasher',
    refusal="I approved a repair. Nobody asked me about a new dishwasher.",
    other=Bill("2026-12-18", "USD 131.00"),
)

EXAMPLES = {"pools": POOLS, "rentals": RENTALS}


def example_of(settings: Settings) -> Example:
    """By the name of the folder with the company's papers."""
    try:
        return EXAMPLES[settings.papers.name]
    except KeyError:
        raise SystemExit(f"the live day knows the companies {', '.join(EXAMPLES)}, not {settings.papers}") from None
