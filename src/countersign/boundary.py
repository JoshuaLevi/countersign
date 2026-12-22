"""The boundary a customer signs, and the proof that a sandbox stays inside it.

OpenShell ships a prover: given a boundary policy and a candidate policy it
proves that the candidate allows nothing the boundary does not, or returns a
concrete counterexample. Here the boundary is what the sandbox may do on the
day the customer signs, plus "charge a draft on this card". The candidate is
the sandbox's whole policy plus the one rule a proposal would add. If the agent
was given more access in the meantime, the proof fails and the customer is
asked again.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.attachment import SECTION as GUARD_SECTION
from countersign.canonical import NonCanonicalError, digest_of
from countersign.config import Settings
from countersign.files import FileError, read_json, write_json
from countersign.routes import CONFIRM_METHOD, PAYMENTS_PATH, REST_PROTOCOL, RouteGrant

BOUNDARIES_DIR_NAME = "boundaries"
BOUNDARY_RULE_NAME = "card_charges"
ANY_DRAFT = f"{PAYMENTS_PATH}/*/confirm"
RULES = "network_policies"
# The gateway waits five seconds for the interceptor; stay well inside that,
# so a slow proof is refused here with a reason instead of timing out there.
PROVER_TIMEOUT = "2s"
PROCESS_TIMEOUT_SECONDS = 3
FALLBACK_BIN_DIR = Path.home() / ".local" / "bin"
SANDBOX_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
EFFECTIVE = "effective"
WITHIN = "within_boundary"
EXCEEDS = "exceeds_boundary"
COUNTEREXAMPLE_FIELDS = ("method", "host", "port", "path", "binary")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
Policy = Mapping[str, Any]


class BoundaryError(Exception):
    """A policy could not be composed or read; callers must refuse."""


@dataclass(frozen=True)
class Proof:
    """The prover's answer: inside the boundary, or why not."""

    within: bool
    detail: str
    decided: bool = True  # False: no answer, so this says nothing about the agent


def _with_rule(policy: Policy, name: str, route: RouteGrant, settings: Settings) -> dict[str, Any]:
    """The policy with one more rule. A name that is taken would merge two rules, so it is refused.

    The rule covers every agent binary, not just the ones a proposal names. That
    is a wider claim, so the proof still covers the real rule, and it is the form
    the prover decides in milliseconds instead of seconds.
    """
    rules = policy.get(RULES) or {}
    if not name or name in rules:
        raise BoundaryError(f"the policy already has a rule named {name!r}, or the name is empty")
    endpoint = {
        "host": route.host,
        "port": route.port,
        "protocol": REST_PROTOCOL,
        "enforcement": "enforce",
        "rules": [{"allow": {"method": route.method, "path": route.path}}],
    }
    binaries = [{"path": path} for path in settings.agent_binaries]
    return {**policy, RULES: {**rules, name: {"name": name, "endpoints": [endpoint], "binaries": binaries}}}


def boundary_for(effective: Policy, settings: Settings) -> dict[str, Any]:
    """The widest policy this customer is asked to accept for their agent."""
    processor = settings.processor
    any_draft = RouteGrant(processor.host, processor.port, CONFIRM_METHOD, ANY_DRAFT)
    return _with_rule(effective, BOUNDARY_RULE_NAME, any_draft, settings)


def candidate_for(effective: Policy, name: str, route: RouteGrant, settings: Settings) -> dict[str, Any]:
    """The sandbox's whole policy as it would be after the proposed rule is approved."""
    return _with_rule(effective, name, route, settings)


def boundary_hash(boundary: Policy) -> str:
    try:
        return digest_of(boundary)
    except NonCanonicalError as exc:
        raise BoundaryError(f"this policy cannot be signed: {exc}") from exc


def _file(state_dir: Path, sha256: str) -> Path:
    """Boundaries are stored under their own hash, so a signed one cannot be swapped."""
    if not SHA256_HEX.fullmatch(sha256):
        raise BoundaryError("not a boundary's hash")
    return state_dir / BOUNDARIES_DIR_NAME / f"{sha256}.json"


def save_boundary(state_dir: Path, boundary: Policy) -> str:
    sha256 = boundary_hash(boundary)
    try:
        write_json(_file(state_dir, sha256), boundary)
    except FileError as exc:
        raise BoundaryError(f"the boundary could not be stored: {exc}") from exc
    return sha256


def load_boundary(state_dir: Path, sha256: str) -> dict[str, Any]:
    try:
        boundary = read_json(_file(state_dir, sha256))
    except FileError as exc:
        raise BoundaryError(f"the boundary on file is unreadable: {exc}") from exc
    if not isinstance(boundary, dict):
        raise BoundaryError("the boundary the customer signed is not on file")
    if boundary_hash(boundary) != sha256:
        raise BoundaryError("the boundary on file is not the one the customer signed")
    return boundary


def _binary(name: str) -> str:
    return shutil.which(name) or str(FALLBACK_BIN_DIR / name)


def _counterexample(doc: object) -> str:
    if not isinstance(doc, dict):
        return "the prover gave no example"
    parts = [f"{name}={doc[name]}" for name in COUNTEREXAMPLE_FIELDS if doc.get(name) not in (None, "")]
    domain = doc.get("domain") or "policy"
    return f"it would also allow ({domain}) " + " ".join(parts) if parts else f"it widens the {domain} policy"


def _provable(policy: Policy) -> str:
    """The prover has no model of middleware; ``attachment`` checks that section instead."""
    return json.dumps({key: value for key, value in policy.items() if key != GUARD_SECTION})


class Prover:
    """Runs ``openshell-prover check``. Anything but a clear "within" is not a proof."""

    def __init__(self, binary: str | None = None, runner: Runner = subprocess.run) -> None:
        self._binary = binary or _binary("openshell-prover")
        self._runner = runner

    def check(self, boundary: Policy, candidate: Policy) -> Proof:
        with tempfile.TemporaryDirectory(prefix="countersign-prover-") as folder:
            # JSON is YAML too, and it leaves no room for a value to change the structure.
            files = {name: Path(folder) / f"{name}.yaml" for name in ("boundary", "candidate")}
            files["boundary"].write_text(_provable(boundary), encoding="utf-8")
            files["candidate"].write_text(_provable(candidate), encoding="utf-8")
            command = [
                self._binary, "check", "--boundary", str(files["boundary"]), str(files["candidate"]),
                "--output", "json", "--timeout", PROVER_TIMEOUT,
            ]  # fmt: skip
            try:
                done = self._runner(
                    command, capture_output=True, text=True, timeout=PROCESS_TIMEOUT_SECONDS, check=False
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return Proof(False, f"the prover could not run: {exc}", decided=False)
        return _read_answer(done)


def _read_answer(done: subprocess.CompletedProcess[str]) -> Proof:
    try:
        doc = json.loads(done.stdout or "")
    except ValueError:
        return Proof(False, f"the prover gave no readable answer (exit {done.returncode})", decided=False)
    result = doc.get("result") if isinstance(doc, dict) else None
    if result == WITHIN and done.returncode == 0:
        return Proof(True, "proven inside the boundary")
    if result == EXCEEDS:
        return Proof(False, _counterexample(doc.get("counterexample")))
    reason = doc.get("reason") if isinstance(doc, dict) else None
    return Proof(False, f"the prover could not decide: {str(reason or result)[:200]}", decided=False)


class PolicyReader:
    """Reads a sandbox's effective policy through the ``openshell`` CLI."""

    def __init__(self, binary: str | None = None, runner: Runner = subprocess.run) -> None:
        self._binary = binary or _binary("openshell")
        self._runner = runner

    def effective_policy(self, sandbox: str) -> dict[str, Any]:
        if not SANDBOX_NAME.match(sandbox):
            raise BoundaryError(f"sandbox name {sandbox!r} is not a plain name")
        try:
            done = self._runner(
                [self._binary, "policy", "get", sandbox, "--full", "-o", "json"],
                capture_output=True, text=True, timeout=PROCESS_TIMEOUT_SECONDS, check=False,
                stdin=subprocess.DEVNULL,
            )  # fmt: skip
            doc = json.loads(done.stdout or "")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise BoundaryError(f"could not read the policy of {sandbox}: {exc}") from exc
        known = isinstance(doc, dict) and (doc.get("sandbox"), doc.get("status")) == (sandbox, EFFECTIVE)
        if done.returncode != 0 or not known or not isinstance(doc.get("policy"), dict):
            raise BoundaryError(f"could not read the effective policy of {sandbox}")
        return doc["policy"]
