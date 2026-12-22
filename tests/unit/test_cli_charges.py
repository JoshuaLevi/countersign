"""Seeing, signing and refusing charges from the terminal, with a software test device."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign import cli_charges, cli_mandate, wiring
from countersign.enrolment import Devices

from .commands import run, write_settings
from .factories import (
    FILTER,
    OTHER_PAYMENT_ID,
    PAYMENT_ID,
    TENANT_A,
    TENANT_B,
    charge_rule,
    endpoint,
    make_charge,
)
from .test_mandate_office import Office
from .worlds import CHUNK

pytestmark = pytest.mark.unit

A, B = TENANT_A.name, TENANT_B.name


class Terminal(Office):
    """The world behind the commands: a gateway, Stripe and the customers' devices, all in memory."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder / "state")
        self.config = write_settings(folder)
        self.charged_while_waiting = ""

    def run(self, *args: str) -> int:
        return run(self.config, *args)

    def pause(self, seconds: float) -> None:
        super().pause(seconds)
        if self.charged_while_waiting:
            self.let_through = self.now.isoformat()
            self.payments.charge(self.charged_while_waiting)


@pytest.fixture
def terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Terminal:
    world = Terminal(tmp_path)
    for module in (cli_charges, cli_mandate):
        monkeypatch.setattr(module, "gateway_client", lambda: world.gateway)
    monkeypatch.setattr(wiring, "approvals", lambda settings, gateway: world.service)
    monkeypatch.setattr(wiring, "mandate_office", lambda settings, gateway: world.office)
    monkeypatch.setattr(wiring, "roster", lambda settings, gateway: world)
    monkeypatch.setattr(wiring, "devices", lambda s: Devices(world.keys, wiring.payer_ledger(s), world.clock))
    return world


def test_a_charge_is_shown_signed_with_the_test_device_and_opened(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    assert terminal.run("sign", A) == 1  # no device yet
    assert terminal.run("enroll-test-device", A) == 0
    assert terminal.run("enroll-test-device", A) == 1  # one is enough
    terminal.propose(make_charge())
    assert terminal.run("pending", A) == 0
    shown = capsys.readouterr().out
    assert "USD 385.00 on Visa ending 4242, visit 2026-12-18" in shown and "Labor, 2 hours" in shown
    assert terminal.run("sign", A) == 0
    assert "signed and approved" in capsys.readouterr().out
    assert [chunk for _, chunk, _ in terminal.gateway.approved] == [CHUNK]


def test_the_device_of_another_customer_opens_nothing(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.propose(make_charge())
    terminal.run("enroll-test-device", B)
    assert terminal.run("sign", A, "--device", B) == 1
    assert terminal.gateway.approved == [] and "error:" in capsys.readouterr().err


def test_with_more_than_one_charge_waiting_the_chunk_has_to_be_named(terminal: Terminal) -> None:
    terminal.run("enroll-test-device", A)
    terminal.propose(make_charge())
    second = make_charge(FILTER, payment_id=OTHER_PAYMENT_ID, visit="2026-12-17")
    terminal.propose(second, chunk_id="chunk-2", program="/usr/bin/curl")
    assert terminal.run("sign", A) == 1
    assert terminal.run("sign", A, "--chunk", "chunk-2") == 0
    assert [chunk for _, chunk, _ in terminal.gateway.approved] == ["chunk-2"]


def test_signing_can_wait_for_the_charge_and_close_the_route(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.run("enroll-test-device", A)
    terminal.propose(make_charge())
    terminal.charged_while_waiting = PAYMENT_ID
    assert terminal.run("sign", A, "--close") == 0
    assert "closed (used)" in capsys.readouterr().out and terminal.gateway.removed


def test_requests_nobody_can_sign_are_shown_as_refused(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    wide = {**charge_rule(), "endpoints": [endpoint("POST", "/v1/payment_intents/*/confirm")]}
    terminal.ask(wide)
    assert terminal.run("pending", A) == 0
    assert "REFUSED" in capsys.readouterr().out
    assert terminal.run("pending", A, "--json") == 0
    views = json.loads(capsys.readouterr().out)
    assert views["payable"] == [] and len(views["unpayable"]) == 1


def test_while_stripe_is_away_the_terminal_says_so(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.propose(make_charge())
    terminal.payments.down = True
    assert terminal.run("pending", A) == 1
    assert "error: Stripe could not be read" in capsys.readouterr().err


def test_a_refusal_reaches_the_gateway_with_its_reason(terminal: Terminal) -> None:
    terminal.propose(make_charge())
    assert terminal.run("reject", A, CHUNK, "I never agreed to this") == 0
    ((_, chunk, reason),) = terminal.gateway.rejected
    assert chunk == CHUNK and "I never agreed to this" in reason


# --- the standing permission ---------------------------------------------------


def test_a_standing_permission_is_drafted_signed_used_and_withdrawn(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.run("enroll-test-device", A)
    assert terminal.run("mandate", "sign", A) == 1  # nothing drafted
    assert terminal.run("mandate", "draft", A, "--daily", "100", "--monthly", "250.00") == 0
    assert terminal.run("mandate", "sign", A) == 0
    assert "in force until" in capsys.readouterr().out
    terminal.propose(make_charge(FILTER))
    assert terminal.run("mandate", "tick", A) == 0
    assert "approved inside the standing permission: 1 charge(s)" in capsys.readouterr().out
    assert terminal.run("mandate", "show", A) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["draft"] is None and shown["active"]["daily"] == "USD 100.00"
    assert terminal.run("mandate", "withdraw", A) == 0
    assert terminal.run("mandate", "withdraw", A) == 0
    assert "no standing permission was in force" in capsys.readouterr().out


@pytest.mark.parametrize("amount", ["0", "-5", "12.345", "a lot", "NaN"])
def test_amounts_that_are_not_amounts_are_refused(
    terminal: Terminal, amount: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert terminal.run("mandate", "draft", A, f"--daily={amount}", "--monthly", "250") == 1
    assert "error:" in capsys.readouterr().err


def test_scripts_can_ask_which_sandboxes_a_customer_has(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    assert terminal.run("sandboxes", A) == 0
    assert capsys.readouterr().out.split() == list(terminal.sandboxes_of(TENANT_A))
