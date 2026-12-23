"""The office's terminal in the live checks: when OpenShell wants a second look, that is no answer yet."""

from __future__ import annotations

from typing import Any, cast

import pytest

from countersign.provision import OpenShell
from tests.live.seats import OfficeSeat

pytestmark = pytest.mark.unit
APPROVE = ("rule", "approve", "oc-1", "--chunk-id", "c-1")
LOOK_AGAIN = (
    "Error:   \u00d7 the sandbox policy or its inputs changed after this rule was fetched, so the\n"
    "  \u2502 gateway re-evaluated it\n"
    "  help: review it with `openshell rule get oc-1 --status pending`, then approve\n        again\n"
)
REFUSED = "Error: payer-signature: customer has not signed"


class Terminal:
    """OpenShell's command line with the answers it gives, one after the other; the last one stays."""

    def __init__(self, *answers: str) -> None:
        self.answers, self.typed = list(answers), 0

    def run(self, *command: str, check: bool = True) -> str:
        assert (command, check) == (APPROVE, False)
        self.typed += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def office(terminal: Terminal) -> OfficeSeat:
    return OfficeSeat(cast(OpenShell, cast(Any, terminal)))


@pytest.mark.parametrize("final", [REFUSED, "OK Chunk approved"])
def test_a_rule_that_changed_in_between_is_approved_again(final: str) -> None:
    terminal = Terminal(LOOK_AGAIN, LOOK_AGAIN, final)
    assert office(terminal).run(*APPROVE) == final
    assert terminal.typed == 3


def test_any_other_answer_counts_at_once() -> None:
    terminal = Terminal(REFUSED, "OK Chunk approved")
    assert office(terminal).run(*APPROVE) == REFUSED
    assert terminal.typed == 1


def test_a_rule_that_never_stops_changing_is_reported_as_it_is() -> None:
    terminal = Terminal(LOOK_AGAIN)
    assert "changed after this rule was fetched" in office(terminal).run(*APPROVE)
    assert terminal.typed == 4
