"""Create and remove a customer's OpenShell sandbox, provider and profile.

Wraps the ``openshell`` CLI. The supplier key travels in the child process
environment, never on a command line, and ends up in an OpenShell credential
provider: the sandbox only ever sees a placeholder for it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from countersign.config import Tenant

CREDENTIAL_ENV = "SUPPLIER_API_KEY"
PROPOSALS_SETTING = "agent_policy_proposals_enabled"
READY_PHASE = "Ready"
READY_TIMEOUT_SECONDS = 180
READY_POLL_SECONDS = 2.0
COMMAND_TIMEOUT_SECONDS = 240
FALLBACK_BINARY = Path.home() / ".local" / "bin" / "openshell"
BOX_DRAWING = re.compile(r"[\u2500-\u257f\u00d7]")
RESOURCE_VERSION = re.compile(r"^resource_version:\s*(\d+)\s*$", re.MULTILINE)


class ProvisionError(Exception):
    """An ``openshell`` command failed."""


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class OpenShell:
    """Runs ``openshell`` commands without a shell."""

    def __init__(self, binary: str | None = None, runner: Runner = subprocess.run) -> None:
        self._binary = binary or shutil.which("openshell") or str(FALLBACK_BINARY)
        self._runner = runner

    def run(
        self, *args: str, extra_env: Mapping[str, str] | None = None, check: bool = True
    ) -> str:
        try:
            completed = self._runner(
                [self._binary, *args],
                capture_output=True,
                text=True,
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


def render_profile(
    tenant: Tenant, binaries: Sequence[str], resource_version: int | None = None
) -> str:
    """Provider profile: the key plus the baseline routes (reads and quotes).

    Tenant names are validated by the settings loader, so they are safe to
    place in YAML here. An update must name the version it replaces.
    """
    supplier, account = tenant.supplier, tenant.account
    binary_list = ", ".join(binaries)
    version = "" if resource_version is None else f"resource_version: {resource_version}\n"
    return f"""id: {tenant.profile}
{version}display_name: Parts supplier ({account})
category: other
credentials:
  - name: api_key
    env_vars: [{CREDENTIAL_ENV}]
    required: true
    auth_style: bearer
    header_name: authorization
endpoints:
  - host: {supplier.host}
    port: {supplier.port}
    protocol: rest
    enforcement: enforce
    rules:
      - allow: {{ method: GET, path: "/catalogue/**" }}
      - allow: {{ method: GET, path: "/accounts/{account}/quotes/*" }}
      - allow: {{ method: POST, path: "/accounts/{account}/quotes" }}
binaries: [{binary_list}]
"""


def _listed(output: str, name: str) -> bool:
    return any(line.split()[:1] == [name] for line in output.splitlines())


def sandbox_phase(cli: OpenShell, name: str) -> str | None:
    for line in cli.run("sandbox", "list", check=False).splitlines():
        fields = line.split()
        if fields[:1] == [name]:
            return fields[-1]
    return None


def _wait_ready(cli: OpenShell, name: str, sleep: Callable[[float], None]) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if sandbox_phase(cli, name) == READY_PHASE:
            return
        sleep(READY_POLL_SECONDS)
    raise ProvisionError(f"sandbox {name} did not become {READY_PHASE}")


def provision(
    cli: OpenShell,
    tenant: Tenant,
    key: str,
    binaries: Sequence[str],
    profile_dir: Path,
    *,
    image: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Profile, provider and sandbox for one customer; safe to run again."""
    _apply_profile(cli, tenant, binaries, profile_dir)
    if not _listed(cli.run("provider", "list", check=False), tenant.provider):
        cli.run(
            "provider", "create", "--name", tenant.provider, "--type", tenant.profile,
            "--credential", CREDENTIAL_ENV, extra_env={CREDENTIAL_ENV: key},
        )  # fmt: skip
    if sandbox_phase(cli, tenant.sandbox) is None:
        source = ["--from", image] if image else []
        cli.run(
            "sandbox", "create", "--name", tenant.sandbox, "--detach", "--no-tty",
            "--no-auto-providers", "--provider", tenant.provider, *source,
        )  # fmt: skip
    _wait_ready(cli, tenant.sandbox, sleep)
    enable_proposals(cli, tenant.sandbox)


def enable_proposals(cli: OpenShell, sandbox: str) -> None:
    """Let the agent in this sandbox ask for permissions (asking is not getting)."""
    output = cli.run(
        "settings", "set", sandbox, "--key", PROPOSALS_SETTING, "--value", "true", check=False
    )
    # The CLI draws errors in a box and wraps them; compare on the plain words.
    words = " ".join(BOX_DRAWING.sub(" ", output).split())
    if "managed globally" in words:
        return  # the gateway-wide value of this setting applies; a sandbox cannot override it
    if "Error" in words:
        raise ProvisionError(f"could not enable proposals on {sandbox}: {words}")


def _apply_profile(
    cli: OpenShell, tenant: Tenant, binaries: Sequence[str], profile_dir: Path
) -> None:
    """Import the customer's profile, or update it in place when it exists."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    profile_file = profile_dir / f"{tenant.profile}.yaml"
    if not _listed(cli.run("profile", "list", check=False), tenant.profile):
        profile_file.write_text(render_profile(tenant, binaries), encoding="utf-8")
        cli.run("profile", "lint", "--file", str(profile_file))
        cli.run("profile", "import", "--file", str(profile_file))
        return
    # The gateway only accepts an update that names the version it replaces.
    current = RESOURCE_VERSION.search(cli.run("profile", "export", tenant.profile))
    if current is None:
        raise ProvisionError(f"cannot read the current version of profile {tenant.profile}")
    text = render_profile(tenant, binaries, int(current.group(1)))
    profile_file.write_text(text, encoding="utf-8")
    cli.run("profile", "update", "--file", str(profile_file), tenant.profile)


def teardown(cli: OpenShell, tenant: Tenant) -> None:
    """Remove what ``provision`` created; missing pieces are not an error."""
    cli.run("sandbox", "delete", tenant.sandbox, check=False)
    cli.run("provider", "delete", tenant.provider, check=False)
    cli.run("profile", "delete", tenant.profile, check=False)
