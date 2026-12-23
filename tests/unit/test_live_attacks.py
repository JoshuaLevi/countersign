"""The attack list asks again while OpenShell loads a changed policy, and not a moment longer."""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

from tests.live import run
from tests.live.seats import CUT_OFF, NO_NAMES, Answer

GUARD = Answer(403, json.dumps({"error": "middleware_denied", "reason_code": "already_charged"}))
POLICY = Answer(403, json.dumps({"error": "policy_denied"}))
CUT = Answer(0, "Remote end closed connection without response")
NAMELESS = Answer(0, "<urlopen error [Errno -5] No address associated with hostname>")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clock that moves a second whenever somebody waits, so nobody has to."""
    now = [0.0]
    monkeypatch.setattr(run.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(run.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))


@pytest.mark.unit
@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("before", [[GUARD], [GUARD, CUT], [CUT, GUARD, CUT], [GUARD, NAMELESS]])
def test_what_breaks_off_during_the_change_is_no_answer_yet(before: list[Answer]) -> None:
    answers: Iterator[Answer] = iter([*before, POLICY])
    assert run.until_loaded(lambda: next(answers), "guard: already_charged").stopped_by == "OpenShell policy"


@pytest.mark.unit
@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize(("forever", "said"), [(CUT, CUT_OFF), (NAMELESS, NO_NAMES), (GUARD, "guard: already_charged")])
def test_what_never_changes_is_reported_as_it_is(forever: Answer, said: str) -> None:
    assert run.until_loaded(lambda: forever, "guard: already_charged").stopped_by == said
