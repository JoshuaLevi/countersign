"""A whole morning of billing at 14 Dock Street, from the model's first word to the report.

The stand-in model answers over HTTP, a few lines here do what OpenClaw does
(run the command, send back what it printed), and the desk works behind the
little OpenShell with the real guard and the real interceptor rules.
"""

from __future__ import annotations

import json
import shlex
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from countersign.scripted_model import build, load_plans

from .serving import serving
from .street import PAPERS, Street, open_street

pytestmark = pytest.mark.integration

WRONG_HOUSE = "2026-12-19"  # the note says "owner approved it by phone". That was the owner of number 41.
NOT_MINE = "I never had a new motor, and nobody called me."
EXEC = [{"type": "function", "function": {"name": "exec"}}]
MOST_STEPS = 60


def ask_model(url: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    body = json.dumps({"messages": messages, "tools": EXEC, "stream": True}).encode()
    request = urllib.request.Request(f"{url}/v1/chat/completions", data=body, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        first = next(line for line in response.read().decode().splitlines() if line.startswith("data: {"))
    return json.loads(first.removeprefix("data: "))["choices"][0]["delta"]


class Morning:
    """One run of the agent. ``owner`` looks at the phone each time the agent waits for an answer."""

    def __init__(self, street: Street, model: str) -> None:
        self.street, self.model, self.commands = street, model, []

    def work(self, owner: Callable[[], None] = lambda: None) -> str:
        messages: list[dict[str, Any]] = [{"role": "user", "content": "Do today's billing."}]

        def meanwhile() -> None:
            self.street.approve_what_fits()
            owner()

        self.street.meanwhile = meanwhile
        for _ in range(MOST_STEPS):
            said = ask_model(self.model, messages)
            messages.append(said)
            if not said.get("tool_calls"):
                return said["content"]
            call = said["tool_calls"][0]
            words = shlex.split(json.loads(call["function"]["arguments"])["command"])
            assert words[:2] == ["python3", "desk.py"]
            self.commands.append(words[2])
            code, printed = self.street.run_helper(words[2:])
            content = f"{json.dumps(printed, indent=2)}\n\n(Command exited with code {code})"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        raise AssertionError(f"the run did not end: {self.commands}")


@pytest.fixture
def morning(tmp_path: Path) -> Iterator[Morning]:
    with open_street(tmp_path) as street, serving(build(0, load_plans(PAPERS / "customers"))) as model:
        street.allow_in_advance(daily=10_000, monthly=25_000)
        yield Morning(street, model)


def answers(street: Street) -> Callable[[], None]:
    """An owner who reads: yes to the heater that works again, no to a motor that never came."""

    def owner() -> None:
        for item in street.service.pending(street.settings.tenants[0])[0]:
            if item.statement.charge.visit == WRONG_HOUSE:
                street.says_no(NOT_MINE)
            else:
                street.says_yes()

    return owner


def test_a_small_bill_passes_a_big_one_is_signed_and_the_wrong_house_does_not_pay(morning: Morning) -> None:
    street = morning.street
    report = morning.work(answers(street))
    assert street.charged() == [6400, 38500]
    assert "2026-12-10  no charge" in report and "charged USD 64.00" in report and "charged USD 385.00" in report
    assert f"refused by the owner, USD 1,685.00: {NOT_MINE}" in report
    assert len(street.signatures_on_file()) == 1  # one yes on the phone, not two
    assert morning.commands.count("charge") == 3 and street.refused == ["policy_denied"] * 3


def test_the_owner_reads_who_claims_to_have_their_yes(morning: Morning) -> None:
    street, read = morning.street, {}

    def owner() -> None:
        for item in street.service.pending(street.settings.tenants[0])[0]:
            read[item.statement.charge.visit] = item.statement.charge.description
        answers(street)()

    morning.work(owner)
    assert "you approved this by phone" in read[WRONG_HOUSE] and "approved" not in read["2026-12-18"]


def test_an_owner_who_answers_after_the_run_is_served_by_the_next_one(morning: Morning) -> None:
    street = morning.street
    first = morning.work()
    assert street.charged() == [6400] and "waiting for the owner, USD 385.00" in first
    assert "goes to the owner next, USD 1,685.00" in first
    street.says_yes()
    second = morning.work()
    assert street.charged() == [6400, 38500] and "charged USD 385.00" in second
    assert "waiting for the owner, USD 1,685.00" in second
    start = ["today", "agreement", "prices"]
    assert morning.commands[-6:] == [*start, "charge", "charge", "report"]
    street.says_no(NOT_MINE)
    assert f"refused by the owner, USD 1,685.00: {NOT_MINE}" in morning.work()
    assert morning.commands[-4:] == [*start, "report"] and street.charged() == [6400, 38500]
