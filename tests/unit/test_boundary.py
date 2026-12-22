"""Composing boundary and candidate policies, and reading the prover's answer."""

from __future__ import annotations

import json
import resource
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from countersign import boundary as boundary_module
from countersign.boundary import (
    BoundaryError,
    PolicyReader,
    Prover,
    boundary_for,
    boundary_hash,
    candidate_for,
    load_boundary,
    save_boundary,
)
from countersign.routes import RouteGrant, confirm_path

from .factories import AGENT_BINARIES, PAYMENT_ID, TENANT_A, make_settings
from .worlds import effective_policy

pytestmark = pytest.mark.unit

SETTINGS = make_settings()
EFFECTIVE = effective_policy(SETTINGS, TENANT_A)
CHARGE = RouteGrant("api.stripe.com", 443, "POST", confirm_path(PAYMENT_ID))
PROVER_INSTALLED = bool(shutil.which("openshell-prover")) or (Path.home() / ".local/bin/openshell-prover").exists()


def test_the_boundary_is_todays_policy_plus_charging_a_draft() -> None:
    boundary = boundary_for(EFFECTIVE, SETTINGS)
    added = boundary["network_policies"].pop("card_charges")
    assert boundary == EFFECTIVE
    assert added["endpoints"][0]["rules"] == [{"allow": {"method": "POST", "path": "/v1/payment_intents/*/confirm"}}]
    assert added["binaries"] == [{"path": path} for path in AGENT_BINARIES]


def test_the_candidate_adds_exactly_the_proposed_route() -> None:
    candidate = candidate_for(EFFECTIVE, "charge_1", CHARGE, SETTINGS)
    added = candidate["network_policies"].pop("charge_1")
    assert candidate == EFFECTIVE and added["endpoints"][0]["rules"][0]["allow"]["path"] == CHARGE.path


def test_a_policy_without_network_rules_gets_the_section() -> None:
    assert list(candidate_for({"version": 1}, "charge_1", CHARGE, SETTINGS)["network_policies"]) == ["charge_1"]


@pytest.mark.parametrize("name", ["_provider_stripe", ""])
def test_a_rule_may_not_take_the_name_of_an_existing_rule(name: str) -> None:
    with pytest.raises(BoundaryError, match="already has a rule"):
        candidate_for(EFFECTIVE, name, CHARGE, SETTINGS)


def test_a_stored_boundary_comes_back_only_as_it_was_signed(tmp_path: Path) -> None:
    boundary = boundary_for(EFFECTIVE, SETTINGS)
    sha256 = save_boundary(tmp_path, boundary)
    assert sha256 == boundary_hash(boundary) and load_boundary(tmp_path, sha256) == boundary
    path = tmp_path / "boundaries" / f"{sha256}.json"
    path.write_text(json.dumps({**boundary, "version": 2}))
    with pytest.raises(BoundaryError, match="not the one the customer signed"):
        load_boundary(tmp_path, sha256)
    path.write_text("{broken")
    with pytest.raises(BoundaryError, match="unreadable"):
        load_boundary(tmp_path, sha256)
    for unknown in ("cd" * 32, "../../etc/passwd"):
        with pytest.raises(BoundaryError):
            load_boundary(tmp_path, unknown)


def test_a_policy_with_a_second_reading_cannot_be_signed() -> None:
    with pytest.raises(BoundaryError, match="cannot be signed"):
        boundary_hash({"version": 1.5})


class FakeRun:
    def __init__(self, stdout: str = "", returncode: int = 0, error: Exception | None = None) -> None:
        self.stdout, self.returncode, self.error = stdout, returncode, error
        self.commands: list[list[str]] = []
        self.files: list[Any] = []

    def __call__(self, command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if self.error:
            raise self.error
        if command[1] == "check":
            self.files = [json.loads(Path(command[index]).read_text()) for index in (3, 4)]
        return subprocess.CompletedProcess(command, self.returncode, self.stdout, "")


def answer(result: str, **extra: Any) -> str:
    return json.dumps({"result": result, "counterexample": None, "reason": None, **extra})


def test_the_prover_gets_both_policies_without_the_guard_section() -> None:
    run = FakeRun(answer("within_boundary"))
    boundary = boundary_for(EFFECTIVE, SETTINGS)
    candidate = candidate_for(EFFECTIVE, "charge_1", CHARGE, SETTINGS)
    assert Prover("prover", run).check(boundary, candidate).within
    assert run.commands[0][:3] == ["prover", "check", "--boundary"]
    for sent, original in zip(run.files, (boundary, candidate), strict=True):
        assert sent == {key: value for key, value in original.items() if key != "network_middlewares"}


def test_exceeds_comes_with_the_counterexample() -> None:
    example = {"domain": "network", "method": "GET", "host": "pypi.org", "port": 443, "path": "/x", "binary": None}
    proof = Prover("prover", FakeRun(answer("exceeds_boundary", counterexample=example), 1)).check({}, {})
    assert not proof.within and proof.decided
    assert proof.detail == "it would also allow (network) method=GET host=pypi.org port=443 path=/x"


@pytest.mark.parametrize(
    "run",
    [
        FakeRun(answer("error", reason="invalid candidate policy"), 2),
        FakeRun("not json", 0),
        FakeRun("[]", 0),
        FakeRun(answer("within_boundary"), 1),
        FakeRun(error=subprocess.TimeoutExpired("prover", 30)),
        FakeRun(error=OSError("no such file")),
        FakeRun(answer("something_new"), 0),
    ],
)
def test_anything_else_is_not_a_proof_and_says_nothing_about_the_agent(run: FakeRun) -> None:
    proof = Prover("prover", run).check({}, {})
    assert (proof.within, proof.decided) == (False, False)


def report(**overrides: Any) -> str:
    return json.dumps({"sandbox": "oc-abc123", "status": "effective", "policy": EFFECTIVE, **overrides})


def test_the_policy_reader_returns_the_effective_policy() -> None:
    run = FakeRun(report())
    assert PolicyReader("openshell", run).effective_policy("oc-abc123") == EFFECTIVE
    assert run.commands[0] == ["openshell", "policy", "get", "oc-abc123", "--full", "-o", "json"]


@pytest.mark.parametrize(
    "run",
    [
        FakeRun("Error: no such sandbox", 1),
        FakeRun(report(), 1),
        FakeRun(report(status="pending")),
        FakeRun(report(sandbox="another-one")),
        FakeRun(report(policy=None)),
        FakeRun("[]"),
        FakeRun(error=OSError("missing")),
        FakeRun(error=subprocess.TimeoutExpired("openshell", 3)),
    ],
)
def test_the_policy_reader_refuses_what_it_cannot_read(run: FakeRun) -> None:
    with pytest.raises(BoundaryError):
        PolicyReader("openshell", run).effective_policy("oc-abc123")


def test_the_policy_reader_refuses_odd_sandbox_names() -> None:
    with pytest.raises(BoundaryError):
        PolicyReader("openshell", FakeRun()).effective_policy("--global")


@pytest.mark.skipif(not PROVER_INSTALLED, reason="openshell-prover is not installed")
def test_the_real_prover_agrees(monkeypatch: pytest.MonkeyPatch) -> None:
    # This is about its answers and how much work they are, not about how busy this computer is.
    monkeypatch.setattr(boundary_module, "PROVER_TIMEOUT", "60s")
    monkeypatch.setattr(boundary_module, "PROCESS_TIMEOUT_SECONDS", 90)
    boundary, prover = boundary_for(EFFECTIVE, SETTINGS), Prover()
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert prover.check(boundary, candidate_for(EFFECTIVE, "charge_1", CHARGE, SETTINGS)).within
    refund = RouteGrant("api.stripe.com", 443, "POST", "/v1/refunds")
    refused = prover.check(boundary, candidate_for(EFFECTIVE, "refund", refund, SETTINGS))
    assert not refused.within and "/v1/refunds" in refused.detail
    elsewhere = RouteGrant("pypi.org", 443, "GET", "/simple/**")
    wider = candidate_for(EFFECTIVE, "python", elsewhere, SETTINGS)
    more_access = prover.check(boundary, candidate_for(wider, "charge_1", CHARGE, SETTINGS))
    assert not more_access.within and "pypi.org" in more_access.detail
    files = {**EFFECTIVE["filesystem_policy"], "read_write": ["/tmp", "/etc"]}
    more_files = candidate_for({**EFFECTIVE, "filesystem_policy": files}, "charge_1", CHARGE, SETTINGS)
    assert not prover.check(boundary, more_files).within
    # The gateway waits five seconds for one answer, so four of them together must be far less work than that.
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime) < 2.0
