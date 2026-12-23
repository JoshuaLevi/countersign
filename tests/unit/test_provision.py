"""Sandbox provisioning through the openshell CLI, with a fake runner."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from countersign.attachment import attachment_problem
from countersign.config import Tenant
from countersign.profiles import CREDENTIAL_ENV, profile_problem
from countersign.provision import (
    DEFAULT_IMAGE,
    OpenShell,
    ProvisionError,
    provision,
    remove_sandbox,
    render_policy,
    sandbox_phase,
    teardown,
    write_files,
)

from .factories import TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

SECRET = "not-a-real-key-0123456789"
WIDTH = 32  # of a name in OpenShell's lists


def cut(name: str) -> str:
    return name if len(name) <= WIDTH else f"{name[:WIDTH - 3]}..."


def unknown(what: str) -> str:
    """OpenShell's own words for a name it does not know, drawn and wrapped as it does."""
    return f"Error:   \u00d7 code: 'Some requested entity was not found', message: \"{what}\n  \u2502 not found\"\n"


class FakeRunner:
    """Records calls; answers list commands from a small in-memory world."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.profiles: set[str] = set()
        self.providers: set[str] = set()
        self.sandboxes: dict[str, str] = {}
        self.fail_on: str | None = None
        self.settings_answer = ""
        self.may_ask = ["200"]  # what a sandbox answers when its agent looks whether it may ask; the last one stays
        self.starting = 0  # so many more looks until a sandbox is up again after a restart of the gateway

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        args = argv[1:]
        self.calls.append((args, kwargs["env"]))
        assert kwargs["stdin"] == subprocess.DEVNULL  # the CLI must never wait for a person
        if self.fail_on and self.fail_on in " ".join(args):
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        out = ""
        match args[:2]:
            case ["profile", "list"]:
                out = "ID  NAME\n" + "".join(f"{cut(p)}  x\n" for p in self.profiles)
            case ["profile", "import"]:
                self.profiles.add(json.loads(Path(args[args.index("--file") + 1]).read_text())["id"])
            case ["profile", "lint"] if json.loads(Path(args[args.index("--file") + 1]).read_text())["id"] in self.profiles:
                return subprocess.CompletedProcess(argv, 1, "", "custom provider profile already exists")
            case ["profile", "export"] if args[2] not in self.profiles:
                return subprocess.CompletedProcess(argv, 1, "", unknown("provider profile"))
            case ["settings", "set"] if self.settings_answer:
                return subprocess.CompletedProcess(argv, 1, "", self.settings_answer)
            case ["profile", "export"]:
                out = f"id: {args[2]}\nresource_version: 7\ndisplay_name: x\n"
            case ["provider", "list"]:
                out = "NAME  TYPE\n" + "".join(f"{cut(p)}  x\n" for p in self.providers)
            case ["provider", "get"] if args[2] not in self.providers:
                return subprocess.CompletedProcess(argv, 1, "", unknown("provider"))
            case ["provider", "create"]:
                self.providers.add(args[args.index("--name") + 1])
            case ["sandbox", "list"]:
                out = "NAME  CREATED  PHASE\n" + "".join(f"{cut(n)}  now  {p}\n" for n, p in self.sandboxes.items())
            case ["sandbox", "get"]:
                if args[2] not in self.sandboxes:
                    return subprocess.CompletedProcess(argv, 1, "", unknown("sandbox"))
                if self.sandboxes[args[2]] == "Provisioning":
                    self.starting -= 1
                    self.sandboxes[args[2]] = "Provisioning" if self.starting else "Ready"
                out = f"Sandbox:\n\n  Id: 1\n  Name: {args[2]}\n  Phase: {self.sandboxes[args[2]]}\n  Restart policy: never\n"
            case ["sandbox", "create"]:
                self.sandboxes[args[args.index("--name") + 1]] = "Ready"
            case ["sandbox", "delete"] if self.sandboxes.get(args[2]) == "Provisioning":
                self.sandboxes[args[2]] = "Deleting"  # and it stays that way, as with OpenShell 0.1.12
            case ["sandbox", "delete"]:
                self.sandboxes.pop(args[2], None)
            case ["sandbox", "exec"]:
                out = f"{self.may_ask[0]}\n"
                self.may_ask = self.may_ask[1:] or self.may_ask
        return subprocess.CompletedProcess(argv, 0, out, "")

    def commands(self) -> list[str]:
        return [" ".join(args[:2]) for args, _ in self.calls]

    def call(self, *command: str) -> list[str]:
        return next(args for args, _ in self.calls if args[: len(command)] == list(command))


def run_provision(runner: FakeRunner, state: Path, tenant: Tenant = TENANT_A, **options: Any) -> None:
    cli = OpenShell(binary="openshell", runner=runner)
    provision(cli, make_settings(state), tenant, SECRET, **{"sleep": lambda _: None, **options})


def test_the_starting_policy_opens_nothing_and_carries_the_guard() -> None:
    settings = make_settings()
    policy = render_policy(settings, TENANT_A)
    assert set(policy) == {"version", "filesystem_policy", "landlock", "network_middlewares"}
    assert attachment_problem(policy, settings, TENANT_A) == ""
    assert attachment_problem(policy, settings, TENANT_B) != ""


def test_the_files_hold_the_registered_profile_and_the_policy_and_no_key(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    files = write_files(settings, TENANT_A)
    assert profile_problem(json.loads(files.profile.read_text()), settings) == ""
    assert json.loads(files.policy.read_text()) == render_policy(settings, TENANT_A)
    assert files.policy.is_absolute()  # OpenClaw starts the CLI from another folder


def test_a_fresh_customer_gets_a_profile_a_provider_and_a_guarded_sandbox(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    commands = runner.commands()
    order = [commands.index(c) for c in ("profile lint", "profile import", "provider create", "sandbox create")]
    assert order == sorted(order) and commands[-2:] == ["settings set", "sandbox exec"]
    create = runner.call("sandbox", "create")
    assert create[create.index("--provider") + 1] == TENANT_A.provider and "--no-auto-providers" in create
    assert create[create.index("--from") + 1] == DEFAULT_IMAGE
    policy = json.loads(Path(create[create.index("--policy") + 1]).read_text())
    assert attachment_problem(policy, make_settings(tmp_path), TENANT_A) == ""


def test_the_key_travels_in_the_environment_never_on_the_command_line(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    for args, env in runner.calls:
        assert SECRET not in " ".join(args)
        if args[0] == "provider" and args[1] in ("create", "update"):
            assert env[CREDENTIAL_ENV] == SECRET and CREDENTIAL_ENV in args
        else:
            assert env.get(CREDENTIAL_ENV) != SECRET
    assert all(SECRET not in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_provision_is_safe_to_repeat(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    runner.calls.clear()
    run_provision(runner, tmp_path, image="example/image:1")
    commands = runner.commands()
    assert "profile update" in commands and "profile import" not in commands
    # Lint rejects a changed file whose id already exists, so an update must not lint first.
    assert "profile lint" not in commands
    update = runner.call("profile", "update")
    assert update[-1] == TENANT_A.profile  # the CLI requires the profile id
    # The update names the version it replaces, as the gateway requires.
    assert json.loads(Path(update[update.index("--file") + 1]).read_text())["resource_version"] == 7
    assert "provider create" not in commands and "sandbox create" not in commands


def test_a_customer_with_a_long_name_is_no_new_one_the_second_time(tmp_path: Path) -> None:
    """OpenShell's lists cut a name off, so this one was never found in them."""
    bakery = Tenant(name="kettle-street-bakery-and-coffee-house", sandbox="kettle-street-bakery-and-coffee-house", title="Bakery")
    assert min(len(name) for name in (bakery.profile, bakery.provider, bakery.sandbox)) > WIDTH
    runner = FakeRunner()
    run_provision(runner, tmp_path, bakery)
    runner.calls.clear()
    run_provision(runner, tmp_path, bakery)
    changed = {"profile import", "provider create", "sandbox create"} & set(runner.commands())
    assert not changed and {"profile update", "provider update"} <= set(runner.commands())


@pytest.mark.parametrize("look", ["profile export", "provider get", "sandbox get"])
def test_a_gateway_that_does_not_answer_does_not_make_a_known_customer_new(tmp_path: Path, look: str) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    runner.calls.clear()
    runner.fail_on = look
    with pytest.raises(ProvisionError, match="boom"):
        run_provision(runner, tmp_path)
    assert not {"profile import", "provider create", "sandbox create"} & set(runner.commands())


def test_a_new_key_on_file_replaces_the_one_the_gateway_holds(tmp_path: Path) -> None:
    """Test keys expire, and the offline stand-in has a key of its own."""
    runner = FakeRunner()
    run_provision(runner, tmp_path)
    assert "provider update" not in runner.commands()
    run_provision(runner, tmp_path)
    update = runner.call("provider", "update")
    assert update[2:] == [TENANT_A.provider, "--credential", CREDENTIAL_ENV, "--wait"]
    assert [env[CREDENTIAL_ENV] for args, env in runner.calls if args[:2] == ["provider", "update"]] == [SECRET]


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


def test_the_agent_may_ask_when_its_own_sandbox_says_so(tmp_path: Path) -> None:
    """A running sandbox needs about ten seconds to notice a changed setting."""
    runner, slept = FakeRunner(), []
    runner.may_ask = ["404", "404", "200"]
    run_provision(runner, tmp_path, sleep=slept.append)
    assert len(slept) == 2 and runner.commands()[-3:] == ["sandbox exec"] * 3
    assert runner.commands().index("settings set") < runner.commands().index("sandbox exec")


@pytest.mark.parametrize(
    ("said", "why"),
    [("", "may still not ask"), ("Error: setting is managed globally", "settings delete --global")],
)
def test_a_sandbox_that_never_lets_its_agent_ask_is_an_error(tmp_path: Path, said: str, why: str) -> None:
    runner = FakeRunner()
    runner.settings_answer, runner.may_ask = said, ["404"]
    with pytest.raises(ProvisionError, match=why):
        run_provision(runner, tmp_path)


def test_custom_image_is_passed_on(tmp_path: Path) -> None:
    runner = FakeRunner()
    run_provision(runner, tmp_path, image="example/image:1")
    create = runner.call("sandbox", "create")
    assert create[create.index("--from") + 1] == "example/image:1"


def test_failed_command_raises_with_its_output(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.fail_on = "profile lint"
    with pytest.raises(ProvisionError, match="boom"):
        run_provision(runner, tmp_path)


def test_sandbox_that_never_becomes_ready_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    runner.sandboxes[TENANT_A.sandbox] = "Error"
    monkeypatch.setattr("countersign.provision.READY_TIMEOUT_SECONDS", 0)
    with pytest.raises(ProvisionError, match="did not become Ready"):
        run_provision(runner, tmp_path)


def test_phase_lookup_and_teardown(tmp_path: Path) -> None:
    runner = FakeRunner()
    cli = OpenShell(binary="openshell", runner=runner)
    assert sandbox_phase(cli, TENANT_A.sandbox) is None
    run_provision(runner, tmp_path)
    assert sandbox_phase(cli, TENANT_A.sandbox) == "Ready"
    teardown(cli, TENANT_A)
    assert sandbox_phase(cli, TENANT_A.sandbox) is None


def test_a_sandbox_that_is_starting_again_is_removed_once_it_is_up() -> None:
    runner, waited = FakeRunner(), []
    runner.sandboxes, runner.starting = {"oc-1": "Provisioning"}, 3
    remove_sandbox(OpenShell(binary="openshell", runner=runner), "oc-1", waited.append)
    assert runner.sandboxes == {} and len(waited) == 2


def test_a_sandbox_that_openshell_does_not_let_go_of_is_reported_with_the_cure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("countersign.provision.SETTLE_TIMEOUT_SECONDS", 0)
    stuck = OpenShell(binary="openshell", runner=lambda argv, **_: subprocess.CompletedProcess(argv, 0, "  Phase: Deleting\n", ""))
    with pytest.raises(ProvisionError, match="oc-1.*gateway-ctl.sh restart"):
        remove_sandbox(stuck, "oc-1", lambda _: None)


def test_missing_binary_is_reported() -> None:
    def broken(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("openshell")

    with pytest.raises(ProvisionError, match="could not run"):
        OpenShell(binary="openshell", runner=broken).run("sandbox", "list")
