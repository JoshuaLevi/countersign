"""Composing boundary and candidate policies, and reading the prover's answer."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from countersign.boundary import (
    BoundaryError,
    PolicyReader,
    Prover,
    add_rule,
    boundary_for,
    boundary_hash,
    candidate_for,
    rule_block,
)
from countersign.routes import RouteGrant

from .factories import AGENT_BINARIES, TENANT_A

pytestmark = pytest.mark.unit

DIGEST = "ab" * 32
EFFECTIVE = """version: 1
filesystem_policy:
  include_workdir: true
  read_only:
    - /usr
  read_write:
    - /tmp
landlock:
  compatibility: best_effort
network_policies:
  _provider_supplier_acct_a:
    name: _provider_supplier_acct_a
    endpoints:
      - host: host.docker.internal
        port: 18990
        protocol: rest
        enforcement: enforce
        rules:
          - allow:
              method: GET
              path: /catalogue/**
    binaries:
      - path: /usr/bin/bash
      - path: /usr/bin/curl
"""
ORDER = RouteGrant("host.docker.internal", 18990, "POST", f"/accounts/acct-a/orders/{DIGEST}")


def test_boundary_is_the_current_policy_plus_orders_on_the_customers_account() -> None:
    boundary = boundary_for(EFFECTIVE, TENANT_A, AGENT_BINARIES)
    assert "path: /accounts/acct-a/orders/*" in boundary and "  customer_orders:" in boundary
    assert boundary.replace(rule_block("customer_orders", RouteGrant(
        "host.docker.internal", 18990, "POST", "/accounts/acct-a/orders/*"), AGENT_BINARIES), "") == EFFECTIVE
    assert len(boundary_hash(boundary)) == 64 and boundary_hash(boundary) != boundary_hash(EFFECTIVE)


def test_candidate_adds_exactly_the_proposed_rule() -> None:
    candidate = candidate_for(EFFECTIVE, "order_abab", ORDER, ("/usr/bin/curl",))
    assert f"path: /accounts/acct-a/orders/{DIGEST}" in candidate
    assert candidate.index("network_policies:") < candidate.index("  order_abab:")
    assert candidate.count("network_policies:") == 1 and candidate.endswith("- path: /usr/bin/curl\n")


def test_a_policy_without_network_rules_gets_the_section() -> None:
    bare = "version: 1\nfilesystem_policy:\n  include_workdir: true\n"
    candidate = candidate_for(bare, "order_abab", ORDER, ("/usr/bin/curl",))
    assert candidate.startswith(bare + "network_policies:\n  order_abab:\n")


def test_a_rule_may_not_take_the_name_of_an_existing_rule() -> None:
    with pytest.raises(BoundaryError, match="already has a rule"):
        candidate_for(EFFECTIVE, "_provider_supplier_acct_a", ORDER, ("/usr/bin/curl",))


@pytest.mark.parametrize("name", ["order: x", "a b", "", "x\n  evil:", "-rf"])
def test_rule_names_are_plain_identifiers(name: str) -> None:
    with pytest.raises(BoundaryError):
        rule_block(name, ORDER, ("/usr/bin/curl",))


@pytest.mark.parametrize(
    "route",
    [
        RouteGrant("host: evil", 18990, "POST", "/x"),
        RouteGrant("host.docker.internal", 18990, "POST", "/x\n  y: z"),
        RouteGrant("host.docker.internal", 18990, "POST #", "/x"),
    ],
)
def test_values_that_could_change_the_yaml_are_refused(route: RouteGrant) -> None:
    with pytest.raises(BoundaryError):
        rule_block("order_x", route, ("/usr/bin/curl",))
    with pytest.raises(BoundaryError):
        rule_block("order_x", ORDER, ("/usr/bin/curl # x",))
    with pytest.raises(BoundaryError):
        rule_block("order_x", ORDER, ())


def test_two_network_sections_are_refused() -> None:
    with pytest.raises(BoundaryError):
        add_rule(EFFECTIVE + "network_policies:\n", "x", "  x:\n")


class FakeRun:
    def __init__(self, stdout: str = "", returncode: int = 0, error: Exception | None = None) -> None:
        self.stdout, self.returncode, self.error = stdout, returncode, error
        self.commands: list[list[str]] = []
        self.candidate = ""

    def __call__(self, command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if self.error:
            raise self.error
        if command[1] == "check":
            self.candidate = Path(command[4]).read_text()
        return subprocess.CompletedProcess(command, self.returncode, self.stdout, "")


def answer(result: str, **extra: Any) -> str:
    return json.dumps({"result": result, "counterexample": None, "reason": None, **extra})


def test_within_is_a_proof(tmp_path: Path) -> None:
    run = FakeRun(answer("within_boundary"))
    proof = Prover("prover", run).check(tmp_path / "b.yaml", "candidate text")
    assert proof.within and run.candidate == "candidate text"
    assert run.commands[0][:4] == ["prover", "check", "--boundary", str(tmp_path / "b.yaml")]


def test_exceeds_comes_with_the_counterexample(tmp_path: Path) -> None:
    example = {"domain": "network", "method": "DELETE", "host": "h", "port": 18990, "path": "/accounts/x", "binary": None}
    proof = Prover("prover", FakeRun(answer("exceeds_boundary", counterexample=example), 1)).check(tmp_path / "b", "c")
    assert not proof.within
    assert proof.detail == "it would also allow (network) method=DELETE host=h port=18990 path=/accounts/x"


@pytest.mark.parametrize(
    "run",
    [
        FakeRun(answer("error", reason="invalid candidate policy"), 2),
        FakeRun("not json", 0),
        FakeRun(answer("within_boundary"), 1),
        FakeRun(error=subprocess.TimeoutExpired("prover", 30)),
        FakeRun(error=OSError("no such file")),
        FakeRun(answer("something_new"), 0),
    ],
)
def test_anything_else_is_not_a_proof(tmp_path: Path, run: FakeRun) -> None:
    assert not Prover("prover", run).check(tmp_path / "b", "c").within


def test_policy_reader_returns_the_yaml_after_the_header() -> None:
    run = FakeRun("Version:      3\nStatus:       Effective\n---\n" + EFFECTIVE)
    assert PolicyReader("openshell", run).effective_policy("oc-abc123") == EFFECTIVE
    assert run.commands[0] == ["openshell", "policy", "get", "oc-abc123", "--full"]


@pytest.mark.parametrize(
    "run",
    [
        FakeRun("Error: no such sandbox", 1),
        FakeRun("Status: Effective\nno separator", 0),
        FakeRun("Status: Pending\n---\n" + EFFECTIVE, 0),
        FakeRun(error=OSError("missing")),
    ],
)
def test_policy_reader_refuses_what_it_cannot_read(run: FakeRun) -> None:
    with pytest.raises(BoundaryError):
        PolicyReader("openshell", run).effective_policy("job-a")


def test_policy_reader_refuses_odd_sandbox_names() -> None:
    with pytest.raises(BoundaryError):
        PolicyReader("openshell", FakeRun()).effective_policy("--global")


@pytest.mark.skipif(not (shutil.which("openshell-prover") or (Path.home() / ".local/bin/openshell-prover").exists()),
                    reason="openshell-prover is not installed")
def test_the_real_prover_agrees(tmp_path: Path) -> None:
    boundary = tmp_path / "boundary.yaml"
    boundary.write_text(boundary_for(EFFECTIVE, TENANT_A, AGENT_BINARIES))
    prover = Prover()
    started = time.monotonic()
    assert prover.check(boundary, candidate_for(EFFECTIVE, "order_ok", ORDER, AGENT_BINARIES)).within
    other_account = RouteGrant("host.docker.internal", 18990, "POST", f"/accounts/acct-b/orders/{DIGEST}")
    refused = prover.check(boundary, candidate_for(EFFECTIVE, "order_b", other_account, AGENT_BINARIES))
    assert not refused.within and "/accounts/acct-b/orders/" in refused.detail
    other_binary = prover.check(boundary, candidate_for(EFFECTIVE, "order_nc", ORDER, ("/usr/bin/nc",)))
    assert not other_binary.within and "/usr/bin/nc" in other_binary.detail
    wider_files = EFFECTIVE.replace("    - /tmp\n", "    - /tmp\n    - /etc\n")
    assert not prover.check(boundary, candidate_for(wider_files, "order_ok", ORDER, AGENT_BINARIES)).within
    # All four answers together must fit well inside the gateway's five seconds.
    assert time.monotonic() - started < 2.0


@pytest.mark.skipif(not (shutil.which("openshell-prover") or (Path.home() / ".local/bin/openshell-prover").exists()),
                    reason="openshell-prover is not installed")
def test_a_proof_the_prover_cannot_finish_in_time_is_not_a_proof(tmp_path: Path) -> None:
    """With a strict subset of the boundary's binaries the prover needs seconds; that must refuse."""
    boundary = tmp_path / "boundary.yaml"
    boundary.write_text(boundary_for(EFFECTIVE, TENANT_A, AGENT_BINARIES))
    slow = Prover().check(boundary, candidate_for(EFFECTIVE, "order_ok", ORDER, ("/usr/bin/curl",)))
    assert not slow.within and "could not decide" in slow.detail
