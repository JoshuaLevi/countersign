"""The boundary a customer signs, and the proof that a sandbox stays inside it.

OpenShell ships a prover: given a boundary policy and a candidate policy it
proves that the candidate allows nothing the boundary does not, or returns a
concrete counterexample. Here the boundary is the sandbox's baseline plus
"orders on this customer's account"; the candidate is the sandbox's whole
effective policy plus the one rule a proposal would add. So a proposal is only
approved when the sandbox as a whole, not just the new rule, is still inside
what the customer agreed to.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from countersign.canonical import sha256_hex
from countersign.config import Tenant
from countersign.routes import RouteGrant

BOUNDARY_RULE_NAME = "customer_orders"
NETWORK_SECTION = "network_policies:"
# The gateway waits five seconds for the interceptor; stay well inside that,
# so a slow proof is refused here with a reason instead of timing out there.
PROVER_TIMEOUT = "2s"
PROCESS_TIMEOUT_SECONDS = 3
FALLBACK_BIN_DIR = Path.home() / ".local" / "bin"
RULE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
SANDBOX_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PLAIN_VALUE = re.compile(r"^[A-Za-z0-9._/*-]+$")
WITHIN = "within_boundary"
EXCEEDS = "exceeds_boundary"
COUNTEREXAMPLE_FIELDS = ("method", "host", "port", "path", "binary")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class BoundaryError(Exception):
    """A policy could not be composed or read; callers must refuse."""


@dataclass(frozen=True)
class Proof:
    """The prover's answer: inside the boundary, or why not."""

    within: bool
    detail: str


def _plain(value: str, what: str) -> str:
    if not PLAIN_VALUE.match(value):
        raise BoundaryError(f"{what} {value!r} cannot be written into a policy safely")
    return value


def rule_block(name: str, route: RouteGrant, binaries: Sequence[str]) -> str:
    """One network rule as it appears under ``network_policies``."""
    if not RULE_NAME.match(name):
        raise BoundaryError(f"rule name {name!r} is not a plain identifier")
    if not binaries:
        raise BoundaryError("a rule needs at least one binary")
    lines = [
        f"  {name}:",
        f"    name: {name}",
        "    endpoints:",
        f"      - host: {_plain(route.host, 'host')}",
        f"        port: {int(route.port)}",
        "        protocol: rest",
        "        enforcement: enforce",
        "        rules:",
        "          - allow:",
        f"              method: {_plain(route.method, 'method')}",
        f"              path: {_plain(route.path, 'path')}",
        "    binaries:",
        *[f"      - path: {_plain(binary, 'binary')}" for binary in binaries],
    ]
    return "\n".join(lines) + "\n"


def add_rule(policy_yaml: str, name: str, block: str) -> str:
    """The policy with one more network rule. Refuses to shadow an existing rule."""
    lines = policy_yaml.rstrip("\n").split("\n")
    if any(line.rstrip() == f"  {name}:" for line in lines):
        raise BoundaryError(f"the policy already has a rule named {name}")
    sections = [index for index, line in enumerate(lines) if line.rstrip() == NETWORK_SECTION]
    if len(sections) > 1:
        raise BoundaryError("the policy has more than one network section")
    if not sections:
        return "\n".join([*lines, NETWORK_SECTION]) + "\n" + block
    at = sections[0] + 1
    return "\n".join([*lines[:at], block.rstrip("\n"), *lines[at:]]) + "\n"


def boundary_for(effective_yaml: str, tenant: Tenant, binaries: Sequence[str]) -> str:
    """The widest policy this customer is asked to accept for their job's sandbox:
    what it may do today, plus placing orders on the customer's own account."""
    supplier = tenant.supplier
    orders = RouteGrant(supplier.host, supplier.port, "POST", f"/accounts/{tenant.account}/orders/*")
    return add_rule(effective_yaml, BOUNDARY_RULE_NAME, rule_block(BOUNDARY_RULE_NAME, orders, binaries))


def candidate_for(effective_yaml: str, name: str, route: RouteGrant, binaries: Sequence[str]) -> str:
    """The sandbox's whole policy as it would be after the proposed rule is approved."""
    return add_rule(effective_yaml, name, rule_block(name, route, binaries))


def boundary_hash(boundary_yaml: str) -> str:
    return sha256_hex(boundary_yaml.encode("utf-8"))


def _binary(name: str) -> str:
    return shutil.which(name) or str(FALLBACK_BIN_DIR / name)


def _counterexample(doc: object) -> str:
    if not isinstance(doc, dict):
        return "the prover gave no example"
    parts = [f"{name}={doc[name]}" for name in COUNTEREXAMPLE_FIELDS if doc.get(name) not in (None, "")]
    domain = doc.get("domain") or "policy"
    return f"it would also allow ({domain}) " + " ".join(parts) if parts else f"it widens the {domain} policy"


class Prover:
    """Runs ``openshell-prover check``. Anything but a clear "within" is not a proof."""

    def __init__(self, binary: str | None = None, runner: Runner = subprocess.run) -> None:
        self._binary = binary or _binary("openshell-prover")
        self._runner = runner

    def check(self, boundary_file: Path, candidate_yaml: str) -> Proof:
        with tempfile.TemporaryDirectory(prefix="countersign-prover-") as folder:
            candidate = Path(folder) / "candidate.yaml"
            candidate.write_text(candidate_yaml, encoding="utf-8")
            command = [
                self._binary, "check", "--boundary", str(boundary_file), str(candidate),
                "--output", "json", "--timeout", PROVER_TIMEOUT,
            ]  # fmt: skip
            try:
                done = self._runner(
                    command, capture_output=True, text=True, timeout=PROCESS_TIMEOUT_SECONDS, check=False
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return Proof(False, f"the prover could not run: {exc}")
        try:
            doc = json.loads(done.stdout or "")
        except ValueError:
            return Proof(False, f"the prover gave no readable answer (exit {done.returncode})")
        result = doc.get("result") if isinstance(doc, dict) else None
        if result == WITHIN and done.returncode == 0:
            return Proof(True, "proven inside the boundary")
        if result == EXCEEDS:
            return Proof(False, _counterexample(doc.get("counterexample")))
        reason = doc.get("reason") if isinstance(doc, dict) else None
        return Proof(False, f"the prover could not decide: {str(reason or result)[:200]}")


class PolicyReader:
    """Reads a sandbox's effective policy through the ``openshell`` CLI."""

    def __init__(self, binary: str | None = None, runner: Runner = subprocess.run) -> None:
        self._binary = binary or _binary("openshell")
        self._runner = runner

    def effective_policy(self, sandbox: str) -> str:
        if not SANDBOX_NAME.match(sandbox):
            raise BoundaryError(f"sandbox name {sandbox!r} is not a plain name")
        try:
            done = self._runner(
                [self._binary, "policy", "get", sandbox, "--full"],
                capture_output=True, text=True, timeout=PROCESS_TIMEOUT_SECONDS, check=False,
                stdin=subprocess.DEVNULL,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BoundaryError(f"could not read the policy of {sandbox}: {exc}") from exc
        header, separator, body = (done.stdout or "").partition("\n---\n")
        if done.returncode != 0 or not separator or "Effective" not in header or not body.strip():
            raise BoundaryError(f"could not read the effective policy of {sandbox}")
        return body.rstrip("\n") + "\n"
