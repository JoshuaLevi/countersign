"""`countersign watch`: OpenShell's log and ours, on one screen."""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from countersign import cli_watch, wiring
from countersign.cli_watch import following, seconds
from countersign.config import Settings
from countersign.interceptor.service import LEDGER_NAME
from countersign.ledger import Ledger
from countersign.watch import in_order

from .commands import run, write_settings
from .factories import PAYMENT_ID, TENANT_A

pytestmark = pytest.mark.unit

SANDBOX = "oc-home-a"
DENIED = f"HTTP:POST [MED] DENIED POST https://api.stripe.com/v1/payment_intents/{PAYMENT_ID}/confirm [policy:-]"


class Roster:
    def sandboxes_of(self, _: object) -> tuple[str, ...]:
        return (SANDBOX,)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Settings, and an `openshell` that shows one denied charge of a moment ago."""
    program = tmp_path / "bin" / "openshell"
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\necho \"$@\" >>{tmp_path}/asked\necho '[{time.time() - 5:.3f}] [sandbox] [OCSF ] [ocsf] {DENIED}'\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cli_watch, "gateway_client", lambda: None)
    monkeypatch.setattr(wiring, "roster", lambda settings, gateway: Roster())
    return write_settings(tmp_path)


def test_looking_back_shows_both_logs_in_order(config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger(tmp_path / "state" / LEDGER_NAME, lambda: datetime.now(UTC))
    refused = {"method": "ApproveDraftChunk", "operation": {"sandbox": SANDBOX}, "allowed": False}
    ledger.append("decision", {**refused, "reason": "customer has not signed"})
    assert run(config, "watch", TENANT_A.name, "--since", "10m", "--once") == 0
    first, second = capsys.readouterr().out.splitlines()
    assert "OpenShell    DENIED POST" in first and "interceptor  customer has not signed" in second
    assert (tmp_path / "asked").read_text().split() == ["logs", SANDBOX, "-n", "2000"]
    assert run(config, "watch", TENANT_A.name, "--once") == 0
    assert "DENIED" not in capsys.readouterr().out  # that was before it started looking


def test_looking_back_further_than_openshell_remembers_says_so(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_watch, "MOST_LINES", 1)
    assert run(config, "watch", TENANT_A.name, "--since", "10m", "--once") == 0
    first, second = capsys.readouterr().out.splitlines()
    assert "OpenShell    keeps the last 1 lines of its log, and they begin here" in first and "DENIED POST" in second
    assert run(config, "watch", TENANT_A.name, "--since", "3s", "--once") == 0
    assert capsys.readouterr().out == ""  # its log goes back further than that, so nothing is missing


def test_logs_are_read_while_they_are_written_and_asked_for_at_the_end(config: Path, tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "state" / LEDGER_NAME, lambda: datetime.now(UTC))
    refused = {"method": "ApproveDraftChunk", "operation": {"sandbox": SANDBOX}, "allowed": False}
    with following(Settings.load(config), TENANT_A, since=60) as logs:
        ledger.append("decision", {**refused, "reason": "customer has not signed"})
        deadline = time.monotonic() + 10
        while not (tmp_path / "asked").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)  # what the program printed is on its way
        found = list(in_order(logs, time.time() - 60, time.time, time.sleep, once=True))
    assert [event.who for event in found] == ["OpenShell", "interceptor"]
    assert "--tail" in (tmp_path / "asked").read_text()


def test_a_live_log_is_read_while_it_is_written() -> None:
    line = f"[{time.time():.3f}] [sandbox] [OCSF ] [ocsf] {DENIED}"
    script = f"import time\nprint({line!r}, flush=True)\ntime.sleep(60)"
    with cli_watch._streams([(sys.executable, "-c", script)]) as new:
        event = next(in_order([new], 0.0, time.time, time.sleep))
    assert event.what.startswith("DENIED POST") and event.allowed is False


def test_ctrl_c_is_the_way_to_stop(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stopped(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_watch, "in_order", stopped)
    assert run(config, "watch", TENANT_A.name) == 0


def test_a_time_has_a_unit() -> None:
    assert (seconds("30s"), seconds("10m"), seconds("2h")) == (30, 600, 7200)
    with pytest.raises(argparse.ArgumentTypeError, match="such as 30s"):
        seconds("10")
