"""Create and remove a customer's OpenShell sandbox, provider and profile.

Wraps the ``openshell`` CLI. The Stripe key travels in the child process
environment, never on a command line, and ends up in an OpenShell credential
provider: the sandbox only ever sees a placeholder for it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.attachment import attachment_section
from countersign.config import Settings, Tenant
from countersign.files import FileError, write_json
from countersign.profiles import credential_env, render_profile

# Has the python3 that the agent's helper needs; OpenShell matches the resolved path.
DEFAULT_IMAGE = "docker.io/library/python:3.13-slim-bookworm"
PROPOSALS_SETTING = "agent_policy_proposals_enabled"
READY_PHASE, STARTING_PHASE, STOPPED_PHASE = "Ready", "Provisioning", "Error"
READY_TIMEOUT_SECONDS = 180
SETTLE_TIMEOUT_SECONDS = 60
READY_POLL_SECONDS = 2.0
ASKING_TRIES = 30  # a running sandbox looks for changed settings about every ten seconds
# Inside a sandbox: 200 when its agent may propose a rule, 404 when it may not.
MAY_ASK = """
import urllib.error, urllib.request
try:
    print(urllib.request.urlopen("http://policy.local/v1/policy/current", timeout=5).status)
except urllib.error.HTTPError as error:
    print(error.code)
"""
COMMAND_TIMEOUT_SECONDS = 240
FALLBACK_BINARY = Path.home() / ".local" / "bin" / "openshell"
BOX_DRAWING = re.compile(r"[\u2500-\u257f\u00d7]")
RESOURCE_VERSION = re.compile(r"^resource_version:\s*(\d+)\s*$", re.MULTILINE)
PHASE = re.compile(r"^\s*Phase:\s*(\S+)", re.MULTILINE)
NOT_THERE = "entity was not found"  # OpenShell about a name that it doesn't know
READ_ONLY = ("/bin", "/usr", "/lib", "/proc", "/dev/urandom", "/etc", "/var/log")
READ_WRITE = ("/tmp", "/dev/null")


class ProvisionError(Exception):
    """An ``openshell`` command failed."""


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class OpenShell:
    """Runs ``openshell`` commands without a shell."""

    def __init__(self, binary: str | None = None, runner: Runner = subprocess.run) -> None:
        self.binary = binary or shutil.which("openshell") or str(FALLBACK_BINARY)
        self._runner = runner

    def run(
        self, *args: str, extra_env: Mapping[str, str] | None = None, check: bool = True
    ) -> str:
        try:
            completed = self._runner(
                [self.binary, *args],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=COMMAND_TIMEOUT_SECONDS,
                env={**os.environ, **(extra_env or {})},
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProvisionError(f"openshell {' '.join(args[:2])} could not run: {exc}") from exc
        output = (completed.stdout or "") + (completed.stderr or "")
        if check and completed.returncode != 0:
            raise ProvisionError(
                f"openshell {' '.join(args[:3])} failed ({completed.returncode}): {output.strip()}"
            )
        return output


@dataclass(frozen=True)
class Files:
    """What the CLI reads. JSON is also valid YAML, so nothing has to be escaped by hand."""

    profile: Path
    policy: Path


def render_policy(settings: Settings, tenant: Tenant) -> dict[str, Any]:
    """The policy a customer's sandbox starts with: no network of its own, and the guard attached.

    What the agent may do at Stripe comes from the customer's provider profile.
    """
    return {
        "version": 1,
        "filesystem_policy": {
            "include_workdir": True,
            "read_only": list(READ_ONLY),
            "read_write": list(READ_WRITE),
        },
        "landlock": {"compatibility": "best_effort"},
        "network_middlewares": attachment_section(settings, tenant),
    }


def write_files(settings: Settings, tenant: Tenant, resource_version: int | None = None) -> Files:
    folder = settings.state_dir.absolute() / "openshell" / tenant.name
    files = Files(folder / "profile.yaml", folder / "policy.yaml")
    version = {} if resource_version is None else {"resource_version": resource_version}
    try:
        write_json(files.profile, {**render_profile(settings, tenant), **version})
        write_json(files.policy, render_policy(settings, tenant))
    except FileError as exc:
        raise ProvisionError(str(exc)) from exc
    return files


def _plain(output: str) -> str:
    """The CLI draws its errors in a box and wraps them. These are the words on one line."""
    return " ".join(BOX_DRAWING.sub(" ", output).split())


def look_up(cli: OpenShell, kind: str, verb: str, name: str) -> str | None:
    """What OpenShell says about one thing by its name, or None when it has no such thing.

    Its lists don't tell: they cut a long name off. And no answer isn't a no.
    """
    try:
        return cli.run(kind, verb, name)
    except ProvisionError as exc:
        if NOT_THERE in _plain(str(exc)):
            return None
        raise


def sandbox_phase(cli: OpenShell, name: str) -> str | None:
    said = look_up(cli, "sandbox", "get", name)
    found = PHASE.search(said) if said else None
    return found.group(1) if found else None


def _until(done: Callable[[], bool], seconds: float, sleep: Callable[[float], None]) -> bool:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() >= deadline:
            return False
        sleep(READY_POLL_SECONDS)
    return True


def _wait_ready(cli: OpenShell, name: str, sleep: Callable[[float], None]) -> None:
    if not _until(lambda: sandbox_phase(cli, name) == READY_PHASE, READY_TIMEOUT_SECONDS, sleep):
        raise ProvisionError(f"sandbox {name} did not become {READY_PHASE}")


def remove_sandbox(cli: OpenShell, name: str, sleep: Callable[[float], None] = time.sleep) -> None:
    """Delete a sandbox, and wait until OpenShell has let go of its name.

    A gateway that was just restarted is starting its sandboxes again. OpenShell 0.1.12 never finishes the
    deletion of one that is not up yet: until the next restart its name stays taken, and nothing works in it.
    """
    _until(lambda: sandbox_phase(cli, name) != STARTING_PHASE, SETTLE_TIMEOUT_SECONDS, sleep)
    cli.run("sandbox", "delete", name)
    if not _until(lambda: look_up(cli, "sandbox", "get", name) is None, SETTLE_TIMEOUT_SECONDS, sleep):
        raise ProvisionError(f"OpenShell does not let go of sandbox {name}: run scripts/gateway-ctl.sh restart, and try again")


def provision(
    cli: OpenShell,
    settings: Settings,
    tenant: Tenant,
    key: str,
    *,
    image: str = DEFAULT_IMAGE,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Profile, provider and sandbox for one customer; safe to run again."""
    files = register_customer(cli, settings, tenant, key)
    if sandbox_phase(cli, tenant.sandbox) is None:
        cli.run(
            "sandbox", "create", "--name", tenant.sandbox, "--detach", "--no-tty",
            "--no-auto-providers", "--provider", tenant.provider,
            "--policy", str(files.policy), "--from", image,
        )  # fmt: skip
    _wait_ready(cli, tenant.sandbox, sleep)
    enable_proposals(cli, tenant.sandbox, sleep)


def register_customer(cli: OpenShell, settings: Settings, tenant: Tenant, key: str) -> Files:
    """What every sandbox for this customer needs: the profile, and a provider with the key.

    Without a key OpenShell goes on with the one it has.
    """
    variable, known = credential_env(settings), look_up(cli, "provider", "get", tenant.provider) is not None
    if not key and not known:
        raise ProvisionError(f"OpenShell has no key yet: give --key-file: a file with a line {variable}=...")
    files = _apply_profile(cli, settings, tenant)
    if not key:
        return files
    if known:
        command = ("provider", "update", tenant.provider, "--credential", variable, "--wait")
    else:
        command = (
            "provider", "create", "--name", tenant.provider, "--type", tenant.profile,
            "--credential", variable,
        )  # fmt: skip
    cli.run(*command, extra_env={variable: key})
    return files


def enable_proposals(cli: OpenShell, sandbox: str, sleep: Callable[[float], None] = time.sleep) -> None:
    """Let the agent in this sandbox ask for permissions (asking is not getting), and wait until it can."""
    output = cli.run(
        "settings", "set", sandbox, "--key", PROPOSALS_SETTING, "--value", "true", check=False
    )
    words = _plain(output)
    everywhere = "managed globally" in words  # the gateway-wide value applies; a sandbox cannot override it
    if "Error" in words and not everywhere:
        raise ProvisionError(f"could not enable proposals on {sandbox}: {words}")
    for _ in range(ASKING_TRIES):
        said = cli.run("sandbox", "exec", "-n", sandbox, "--no-tty", "--", "python3", "-I", "-c", MAY_ASK, check=False)
        if said.split()[-1:] == ["200"]:
            return
        sleep(READY_POLL_SECONDS)
    advice = f": openshell settings delete --global --key {PROPOSALS_SETTING} --yes" if everywhere else ""
    raise ProvisionError(f"the agent in sandbox {sandbox} may still not ask for anything{advice}")


def _apply_profile(cli: OpenShell, settings: Settings, tenant: Tenant) -> Files:
    """Import the customer's profile, or update it in place when it exists."""
    known = look_up(cli, "profile", "export", tenant.profile)
    if known is None:
        files = write_files(settings, tenant)
        cli.run("profile", "lint", "--file", str(files.profile))
        cli.run("profile", "import", "--file", str(files.profile))
        return files
    # The gateway only accepts an update that names the version it replaces.
    current = RESOURCE_VERSION.search(known)
    if current is None:
        raise ProvisionError(f"cannot read the current version of profile {tenant.profile}")
    files = write_files(settings, tenant, int(current.group(1)))
    cli.run("profile", "update", "--file", str(files.profile), tenant.profile)
    return files


def teardown(cli: OpenShell, tenant: Tenant) -> None:
    """Remove what ``provision`` created; missing pieces are not an error."""
    cli.run("sandbox", "delete", tenant.sandbox, check=False)
    cli.run("provider", "delete", tenant.provider, check=False)
    cli.run("profile", "delete", tenant.profile, check=False)
