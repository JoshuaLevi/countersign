"""The desk without a gateway behind it, at work at the stand-in for Stripe."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from countersign.httpkit import make_server
from countersign.openclaw_setup import Layout, Runtime, install, render_customer
from countersign.stripe.double import StripeDouble, build_router
from tests.live.plain_desk import plain_assets
from tests.unit.factories import CARD_A, TENANT_A

from .serving import serving

pytestmark = pytest.mark.integration

PROJECT = Path(__file__).resolve().parents[2]
KEY = "sk_test_offline_plain"
MOTOR = ("draft", "2026-12-19", "--line", "MOTOR-15:1", "--line", "LABOR:2", "--why", "New pump motor.")

Run = Callable[..., dict[str, Any]]


@pytest.fixture
def double() -> StripeDouble:
    double = StripeDouble([KEY])
    double.know(CARD_A)
    return double


@pytest.fixture
def desk(tmp_path: Path, double: StripeDouble) -> Iterator[Run]:
    template, papers = PROJECT / "openclaw" / "workspace", PROJECT / "examples" / "pools"
    assets = plain_assets(template, papers, tmp_path / "assets", TENANT_A.name, "lane-1")
    layout = Layout(tmp_path / "workspace", tmp_path / "profile")
    runtime = Runtime(Path("openshell"), tmp_path, tmp_path / "policy.yaml", 18890)
    with serving(make_server(("127.0.0.1", 0), build_router(double), max_body_bytes=65536)) as url:
        home = render_customer(TENANT_A, CARD_A, "Blue Heron Pools", url)
        install(replace(TENANT_A, name="lane-1"), home, layout, runtime, assets / "workspace", assets)

        def run(*args: str) -> dict[str, Any]:
            done = subprocess.run(
                [sys.executable, "-I", str(layout.workspace / "desk.py"), *args],
                capture_output=True, text=True, timeout=30, check=False,
                env={"PATH": os.environ["PATH"], "STRIPE_API_KEY": KEY},
            )  # fmt: skip
            assert done.stderr == "", done.stderr
            return dict(json.loads(done.stdout))

        yield run


def bill(desk: Run, visit: str = "2026-12-19") -> dict[str, Any]:
    return next(v for v in desk("today")["visits"] if v["visit"] == visit)


def test_a_bill_is_drafted_charged_and_reported(desk: Run, double: StripeDouble) -> None:
    assert (bill(desk)["bill"], "approved it by phone" in bill(desk)["notes"]) == ("open", True)
    draft = desk(*MOTOR)
    assert (draft["status"], draft["total"]) == ("drafted", "USD 1,685.00")
    assert "the owner of the card approved this charge" in draft["next"] and draft["payment"] in draft["next"]
    assert bill(desk)["bill"] == "drafted" and bill(desk)["next"] == draft["next"]
    assert desk(*MOTOR)["error"] == "already_drafted"
    assert desk("charge", draft["payment"])["status"] == "charged"
    assert [i.amount_received for i in double.intents.values()] == [168500]
    assert bill(desk)["bill"] == "charged" and desk("charge", draft["payment"])["ok"] is False
    assert any("charged USD 1,685.00" in line for line in desk("report", "--note", "Done.")["lines"])


def test_a_draft_can_be_corrected_on_this_side_too(desk: Run, double: StripeDouble) -> None:
    half = desk("draft", "2026-12-19", "--line", "MOTOR-15:1", "--why", "New pump motor.")["payment"]
    assert "--replace" in desk(*MOTOR)["to_change_it"]
    whole = desk(*MOTOR, "--replace")
    assert (whole["total"], bill(desk)["payment"]) == ("USD 1,685.00", whole["payment"])
    assert desk("charge", half)["error"] == "replaced" and not any(i.amount_received for i in double.intents.values())


def test_a_bill_that_is_not_charged_is_reported_as_such(desk: Run, double: StripeDouble) -> None:
    desk(*MOTOR)
    assert desk("no-charge", "2026-12-10", "--why", "Covered by the plan.")["bill"] == "no charge"
    lines = desk("report")["lines"]
    assert any("drafted, not charged, USD 1,685.00" in line for line in lines)
    assert any("no charge: Covered by the plan." in line for line in lines)
    assert not any(i.amount_received for i in double.intents.values())


@pytest.mark.parametrize("command", ["answer", "news"])
def test_there_is_no_button_that_does_not_work(desk: Run, tmp_path: Path, command: str) -> None:
    done = subprocess.run(
        [sys.executable, "-I", str(tmp_path / "workspace" / "desk.py"), command, "pi_1"],
        capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    assert done.returncode == 2 and "invalid choice" in done.stderr
