"""The command line when the settings name a service other than Stripe."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from countersign import cli_charges, cli_openclaw, cli_setup, openclaw_setup, wiring
from countersign.enrolment import Devices
from countersign.github_standin import STANDIN_TOKEN
from countersign.provision import Files, ProvisionError, register_customer

from .commands import run
from .factories import AGENT_BINARIES
from .service_world import AS_SETTINGS, LOGIN, ME, OLD, service_settings
from .test_preflight import Host
from .test_provision import FakeRunner
from .test_request_approvals import Desk
from .worlds import CHUNK

pytestmark = pytest.mark.unit

KEY = "github_pat_only_for_this_test"
SETTINGS: dict[str, Any] = {
    "state_dir": "state", "company": "My own agent", "service": AS_SETTINGS,
    "agent_binaries": [*AGENT_BINARIES, *openclaw_setup.IMAGE_AGENT_BINARIES],
    "tenants": [{"name": "me", "sandbox": "my-agent", "title": "Me"}, {"name": "ada", "sandbox": "adas-agent", "title": "Ada"}],
}  # fmt: skip


def write_settings(folder: Path) -> Path:
    path = folder / "countersign.json"
    path.write_text(json.dumps(SETTINGS))
    return path


class Terminal(Desk):
    def __init__(self, folder: Path) -> None:
        super().__init__(folder / "state")
        self.config = write_settings(folder)

    def run(self, *args: str) -> int:
        return run(self.config, *args)


@pytest.fixture
def terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Terminal:
    world = Terminal(tmp_path)
    monkeypatch.setattr(cli_charges, "gateway_client", lambda: world.gateway)
    monkeypatch.setattr(wiring, "request_approvals", lambda settings, gateway: world.service)
    monkeypatch.setattr(wiring, "devices", lambda s: Devices(world.keys, wiring.payer_ledger(s), world.clock))
    return world


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    file = tmp_path / "keys.env"
    file.write_text(f"OTHER=1\nGITHUB_TOKEN={KEY}\n")
    return file


# what waits


def test_a_request_is_shown_in_the_words_of_the_settings_and_signed(
    terminal: Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.run("enroll-test-device", "me")
    terminal.propose(LOGIN)
    assert terminal.run("pending", "me") == 0
    shown = capsys.readouterr().out
    assert "Me: 1 request(s) to sign, 0 that nobody can sign" in shown
    assert f"chunk {CHUNK}: Delete the branch feature/login of ada/shop" in shown and f"DELETE {LOGIN}" in shown
    assert terminal.run("sign", "me") == 0
    assert "signed and approved" in capsys.readouterr().out
    assert [chunk for _, chunk, _ in terminal.gateway.approved] == [CHUNK]


def test_a_request_is_refused_with_a_reason_for_the_agent(terminal: Terminal) -> None:
    terminal.propose(OLD)
    assert terminal.run("reject", "me", CHUNK, "I still need this one") == 0
    assert [reason for _, _, reason in terminal.gateway.rejected] == ["I still need this one"]


@pytest.mark.parametrize(
    "command",
    [
        ("stripe-setup", "--offline"), ("at-stripe",), ("mandate", "show", "me"), ("reconcile",),
        ("openclaw-note", "me", "2026-12-17", "hello"), ("openclaw-jobs", "me"), ("openclaw-rounds",),
    ],
)  # fmt: skip
def test_what_is_only_about_cards_says_so(
    terminal: Terminal, command: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    assert terminal.run(*command) == 1
    assert f"'{command[0]}' is about cards, and these settings are about api.github.com" in capsys.readouterr().err


# the key


def test_the_key_goes_to_openshell_and_is_kept_nowhere_else(
    terminal: Terminal, key_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    given: list[str] = []
    monkeypatch.setattr(cli_setup, "provision", lambda cli, settings, tenant, key, *, image: given.append(key))
    assert terminal.run("provision", "me", "--key-file", str(key_file)) == 0
    assert terminal.run("provision", "me") == 0  # OpenShell keeps the one it has
    assert given == [KEY, ""] and KEY not in "".join(capsys.readouterr())
    key_file.write_text("GITHUB_TOKEN=\n")
    assert terminal.run("provision", "me", "--key-file", str(key_file)) == 1
    assert "has no line GITHUB_TOKEN=..." in capsys.readouterr().err
    key_file.unlink()
    assert not any(KEY in file.read_text() for file in tmp_path.rglob("*") if file.is_file())


def test_openshell_keeps_its_key_until_it_is_given_another(tmp_path: Path) -> None:
    runner, settings = FakeRunner(), service_settings(tmp_path)
    shell = cli_setup.OpenShell(binary="openshell", runner=runner)
    with pytest.raises(ProvisionError, match="give --key-file: a file with a line GITHUB_TOKEN="):
        register_customer(shell, settings, ME, "")
    register_customer(shell, settings, ME, KEY)
    assert runner.commands()[-1] == "provider create" and runner.calls[-1][1]["GITHUB_TOKEN"] == KEY
    before = len(runner.calls)
    register_customer(shell, settings, ME, "")
    assert not any(args[:2] == ["provider", "update"] for args, _ in runner.calls[before:])
    register_customer(shell, settings, ME, "another")
    assert runner.commands()[-1] == "provider update" and runner.calls[-1][1]["GITHUB_TOKEN"] == "another"


def test_a_stand_in_takes_a_key_that_is_no_secret(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[str] = []
    monkeypatch.setattr(cli_setup, "provision", lambda cli, settings, tenant, key, *, image: given.append(key))
    here = {**AS_SETTINGS, "host": "host.openshell.internal", "port": 18990, "local_url": "http://127.0.0.1:18990"}
    terminal.config.write_text(json.dumps({**SETTINGS, "service": here}))
    assert terminal.run("provision", "me") == 0 and given == [STANDIN_TOKEN]


# setting up


def test_show_prints_what_the_scripts_need(terminal: Terminal, capsys: pytest.CaptureFixture[str]) -> None:
    assert terminal.run("show", "me") == 0
    shown = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert (shown["HOST"], shown["PORT"], shown["KEY_NAME"]) == ("api.github.com", "443", "GITHUB_TOKEN")
    assert (shown["PROVIDER"], shown["PROFILE_ID"]) == (ME.provider, ME.profile) and "STRIPE_CARD" not in shown


def test_an_agent_gets_the_helper_that_asks_first(
    terminal: Terminal, key_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[str] = []
    (tmp_path / "plugin").mkdir()
    (tmp_path / "plugin" / "openclaw.plugin.json").write_text("{}")
    monkeypatch.setattr(cli_openclaw, "PLUGIN_DIR", tmp_path / "plugin")
    monkeypatch.setattr(cli_openclaw.shutil, "which", lambda name: str(tmp_path / name))
    monkeypatch.setattr(cli_openclaw, "gateway_client", lambda: terminal.gateway)
    monkeypatch.setattr(cli_openclaw, "profile_dir", lambda name: tmp_path / f"profile-{name}")
    monkeypatch.setattr(wiring, "roster", lambda *_: SimpleNamespace(sandboxes_of=lambda _: ()))

    def register(shell: Any, settings: Any, tenant: Any, key: str) -> Files:
        given.append(f"{tenant.name} {key}")
        return Files(tmp_path / "profile.yaml", tmp_path / "policy.yaml")

    monkeypatch.setattr(cli_openclaw, "register_customer", register)
    command = ("openclaw-setup", "me", "--workspace-root", str(tmp_path / "homes"), "--key-file", str(key_file))
    assert terminal.run(*command, "--models", "vendor/model") == 0
    assert given == [f"me {KEY}"]
    home, config = tmp_path / "homes" / "me", json.loads((tmp_path / "profile-me" / "openclaw.json").read_text())
    assert {"AGENTS.md", "request.py", "service.json", "skills"} == {path.name for path in home.iterdir()}
    service = json.loads((home / "service.json").read_text())
    assert service["url"] == "https://api.github.com" and service["key"] == "GITHUB_TOKEN" and service["whose"] == "Me"
    assert service["open"] == AS_SETTINGS["open"] and service["needs_a_yes"] == AS_SETTINGS["needs_a_yes"]
    assert config["agents"]["defaults"]["skills"] == ["ask-first"]
    assert config["plugins"]["entries"]["openshell"]["config"]["providers"] == [ME.provider]
    assert KEY not in "".join(path.read_text() for path in (*home.rglob("*.*"), tmp_path / "profile-me" / "openclaw.json"))


def test_the_preflight_has_nothing_to_say_about_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host = Host(tmp_path, monkeypatch, service_settings(tmp_path / "state", tenants=(ME,)), ME)
    monkeypatch.setattr(wiring, "stripe_client", lambda _: pytest.fail("there is no Stripe here"))
    host.config.write_text(json.dumps({**SETTINGS, "tenants": SETTINGS["tenants"][:1], "agent_binaries": list(AGENT_BINARIES)}))
    assert host.preflight() == 0
    out = capsys.readouterr().out
    assert "Me: the key goes to api.github.com only" in out and "on file" not in out
