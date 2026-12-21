"""Sandbox provisioning through the openshell CLI, with a fake runner."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from countersign.provision import (
    CREDENTIAL_ENV,
    OpenShell,
    ProvisionError,
    provision,
    render_profile,
    sandbox_phase,
    teardown,
)

from .factories import AGENT_BINARIES, TENANT_A

pytestmark = pytest.mark.unit

SECRET = "not-a-real-key-0123456789"


class FakeRunner:
    """Records calls; answers list commands from a small in-memory world."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.profiles: set[str] = set()
        self.providers: set[str] = set()
        self.sandboxes: dict[str, str] = {}
        self.fail_on: str | None = None
        self.settings_answer = ""

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        args = argv[1:]
        self.calls.append((args, kwargs["env"]))
        if self.fail_on and self.fail_on in " ".join(args):
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        out = ""
        match args[:2]:
            case ["profile", "list"]:
                out = "ID  NAME\n" + "".join(f"{p}  x\n" for p in self.profiles)
            case ["profile", "import"] | ["profile", "update"]:
                self.profiles.add(TENANT_A.profile)
            case ["settings", "set"] if self.settings_answer:
                return subprocess.CompletedProcess(argv, 1, "", self.settings_answer)
            case ["profile", "export"]:
                out = f"id: {args[2]}\nresource_version: 7\ndisplay_name: x\n"
            case ["provider", "list"]:
                out = "NAME  TYPE\n" + "".join(f"{p}  x\n" for p in self.providers)
            case ["provider", "create"]:
                self.providers.add(args[args.index("--name") + 1])
            case ["sandbox", "list"]:
                out = "NAME  CREATED  PHASE\n" + "".join(f"{n}  now  {p}\n" for n, p in self.sandboxes.items())
            case ["sandbox", "create"]:
                self.sandboxes[args[args.index("--name") + 1]] = "Ready"
            case ["sandbox", "delete"]:
                self.sandboxes.pop(args[2], None)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def commands(self) -> list[str]:
        return [" ".join(args[:2]) for args, _ in self.calls]


def run_provision(runner: FakeRunner, tmp_path: Path, image: str | None = None) -> None:
    cli = OpenShell(binary="openshell", runner=runner)
    provision(cli, TENANT_A, SECRET, AGENT_BINARIES, tmp_path, image=image, sleep=lambda _: None)


def test_profile_holds_only_baseline_routes() -> None:
    text = render_profile(TENANT_A, AGENT_BINARIES)
    assert "id: parts-supplier-acct-a" in text
    assert 'path: "/accounts/acct-a/quotes"' in text and "method: POST" in text
    assert "/orders" not in text
    assert "host: host.docker.internal" in text and "port: 18990" in text
    assert "enforcement: enforce" in text


def test_fresh_provision_creates_profile_provider_and_sandbox(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    commands = runner.commands()
    assert "profile lint" in commands and "profile import" in commands
    assert "provider create" in commands and "sandbox create" in commands
    assert commands[-1] == "settings set"
    assert (tmp_path / "parts-supplier-acct-a.yaml").exists()
    create = next(args for args, _ in runner.calls if args[:2] == ["sandbox", "create"])
    assert "--no-auto-providers" in create and TENANT_A.provider in create


def test_the_key_travels_in_the_environment_never_on_the_command_line(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    for args, env in runner.calls:
        assert SECRET not in " ".join(args)
        if args[:2] == ["provider", "create"]:
            assert env[CREDENTIAL_ENV] == SECRET and CREDENTIAL_ENV in args
        else:
            assert env.get(CREDENTIAL_ENV) != SECRET
    assert SECRET not in (tmp_path / "parts-supplier-acct-a.yaml").read_text()


def test_provision_is_safe_to_repeat(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    runner.calls.clear()
    run_provision(runner, tmp_path, image="example/image:1")
    commands = runner.commands()
    assert "profile update" in commands and "profile import" not in commands
    # Lint rejects a changed file whose id already exists, so an update must not lint first.
    assert "profile lint" not in commands
    # The update names the version it replaces, as the gateway requires.
    assert "resource_version: 7" in (tmp_path / "parts-supplier-acct-a.yaml").read_text()
    update = next(args for args, _ in runner.calls if args[:2] == ["profile", "update"])
    assert update[-1] == "parts-supplier-acct-a"  # the CLI requires the profile id
    assert "provider create" not in commands and "sandbox create" not in commands


def test_fresh_profile_carries_no_version(tmp_path: Path) -> None:
    run_provision(FakeRunner(), tmp_path)
    assert "resource_version" not in (tmp_path / "parts-supplier-acct-a.yaml").read_text()


def test_update_without_a_readable_version_is_an_error(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    runner.fail_on = "profile export"
    with pytest.raises(ProvisionError):
        run_provision(runner, tmp_path)


def test_gateway_wide_proposal_setting_is_accepted(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.settings_answer = "Error:   \u00d7 setting is managed\n  \u2502 globally; delete the global setting first"
    run_provision(runner, tmp_path)
    runner.settings_answer = "Error: sandbox not found"
    with pytest.raises(ProvisionError, match="could not enable proposals"):
        run_provision(runner, tmp_path)


def test_custom_image_is_passed_on(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path, image="example/image:1")
    create = next(args for args, _ in runner.calls if args[:2] == ["sandbox", "create"])
    assert create[create.index("--from") + 1] == "example/image:1"


def test_failed_command_raises_with_its_output(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.fail_on = "profile lint"
    with pytest.raises(ProvisionError, match="boom"):
        run_provision(runner, tmp_path)


def test_sandbox_that_never_becomes_ready_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    runner.sandboxes["job-a"] = "Error"
    monkeypatch.setattr("countersign.provision.READY_TIMEOUT_SECONDS", 0)
    with pytest.raises(ProvisionError, match="did not become Ready"):
        run_provision(runner, tmp_path)


def test_phase_lookup_and_teardown(tmp_path: Path) -> None:
    runner = FakeRunner()
    cli = OpenShell(binary="openshell", runner=runner)
    assert sandbox_phase(cli, "job-a") is None
    run_provision(runner, tmp_path)
    assert sandbox_phase(cli, "job-a") == "Ready"
    teardown(cli, TENANT_A)
    assert sandbox_phase(cli, "job-a") is None


def test_missing_binary_is_reported() -> None:
    def broken(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("openshell")

    with pytest.raises(ProvisionError, match="could not run"):
        OpenShell(binary="openshell", runner=broken).run("sandbox", "list")
