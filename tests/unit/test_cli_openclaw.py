"""The `countersign openclaw-*` commands."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from countersign import cli, cli_openclaw, openclaw_setup
from countersign.attachment import attachment_section
from countersign.cards import CardStore
from countersign.config import Processor
from countersign.files import write_json
from countersign.openclaw_setup import SetupError
from countersign.provision import Files, OpenShell, ProvisionError
from countersign.stripe.keys import save_key

from .factories import CARD_A, TENANT_A, make_settings

pytestmark = pytest.mark.unit

PYTHONS = ["/usr/local/bin/python3", "/usr/local/bin/python3.13"]
SETTINGS = {
    "state_dir": "state",
    "papers": str(Path(__file__).resolve().parents[2] / "examples" / "pools"),
    "company": "Blue Heron Pools",
    "processor": {"host": "api.stripe.com", "port": 443},
    "tenants": [
        {"name": "dock-street-14", "sandbox": "home-a", "title": "14 Dock Street"},
        {"name": "ferry-lane-3", "sandbox": "home-b", "title": "3 Ferry Lane"},
    ],
}
KEY = "sk_test_0123456789"
HOME = "dock-street-14"
Run = Callable[..., int]


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine with OpenShell and OpenClaw's plugin; what would call OpenShell is recorded."""
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "openclaw.plugin.json").write_text("{}")
    (tmp_path / "openshell").write_text("#!/bin/sh\n")
    monkeypatch.setattr(cli_openclaw, "PLUGIN_DIR", plugin)
    monkeypatch.setattr(cli_openclaw.shutil, "which", lambda name: str(tmp_path / name))
    for module in (cli_openclaw, openclaw_setup):
        monkeypatch.setattr(module, "profile_dir", lambda name: tmp_path / f"profile-{name}")

    def register(cli_: OpenShell, settings: Any, tenant: Any, key: str) -> Files:
        (tmp_path / "registered").write_text(f"{tenant.name} {key}")
        return Files(tmp_path / "profile.yaml", tmp_path / "policy.yaml")

    monkeypatch.setattr(cli_openclaw, "register_customer", register)
    monkeypatch.setattr(cli_openclaw, "gateway_client", lambda: None)
    monkeypatch.setattr(cli_openclaw.wiring, "roster", lambda *_: SimpleNamespace(sandboxes_of=lambda _: ()))
    save_key(tmp_path / "state", KEY)
    CardStore(tmp_path / "state").save([CARD_A])
    return tmp_path


@pytest.fixture
def run(host: Path) -> Run:
    def command(*args: str, binaries: list[str] | None = None) -> int:
        config = host / "countersign.json"
        config.write_text(json.dumps({**SETTINGS, "agent_binaries": binaries or PYTHONS}))
        return cli.main(["--config", str(config), *args])

    return command


def spaces(host: Path) -> list[str]:
    return ["--workspace-root", str(host / "spaces")]


def test_setup_registers_the_customer_and_writes_profile_and_desk(
    host: Path, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("openclaw-setup", HOME, "--models", "v/m", "w/n", *spaces(host)) == 0
    assert (host / "registered").read_text() == f"{HOME} {KEY}"
    written = json.loads((host / f"profile-{HOME}" / "openclaw.json").read_text())
    assert written["agents"]["defaults"]["model"]["primary"] == "relay/v/m"
    assert written["agents"]["defaults"]["workspace"] == str((host / "spaces").resolve() / HOME)
    plugin = written["plugins"]["entries"]["openshell"]["config"]
    assert plugin["command"] == str(host / "openshell") and plugin["policy"] == str(host / "policy.yaml")
    home = json.loads((host / "spaces" / HOME / "customer.json").read_text())
    assert (home["id"], home["stripe_url"]) == (CARD_A.customer, "https://api.stripe.com")
    shown = capsys.readouterr().out
    assert "workspace:" in shown and KEY not in shown
    assert written["gateway"]["auth"]["token"] not in shown


def test_without_models_the_stand_in_is_used(host: Path, run: Run) -> None:
    assert run("openclaw-setup", HOME, "--scripted-port", "19001", *spaces(host)) == 0
    written = json.loads((host / f"profile-{HOME}" / "openclaw.json").read_text())
    assert written["agents"]["defaults"]["model"]["primary"] == "scripted/scripted-1"
    assert written["models"]["providers"]["scripted"]["baseUrl"] == "http://127.0.0.1:19001/v1"


def test_setup_refuses_what_would_not_work(
    host: Path, run: Run, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run("openclaw-setup", HOME, binaries=["/usr/bin/bash"]) == 1
    assert run("openclaw-setup", HOME, "--models", "bad id") == 1
    assert run("openclaw-setup", "nobody") == 1
    assert run("openclaw-setup", "ferry-lane-3") == 1
    monkeypatch.setattr(cli_openclaw, "PLUGIN_DIR", host / "absent")
    assert run("openclaw-setup", HOME) == 1
    errors = capsys.readouterr().err
    for words in ("agent_binaries", "model id", "unknown customer", "no card on file", "plugin is not installed"):
        assert words in errors
    assert not (host / f"profile-{HOME}" / "openclaw.json").exists()


def test_a_message_goes_to_the_workspace_the_profile_uses(
    host: Path, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert run("openclaw-note", HOME, "2026-12-19", "Call before 5 pm.") == 0
    file = host / "spaces" / HOME / "messages.json"
    assert json.loads(file.read_text()) == {"2026-12-19": ["Call before 5 pm."]}
    assert "1 message" in capsys.readouterr().out
    assert run("openclaw-note", HOME, "--clear") == 0 and not file.exists()


def test_a_message_needs_a_home_a_visit_and_a_text(host: Path, run: Run, capsys: pytest.CaptureFixture[str]) -> None:
    assert run("openclaw-note", HOME, "2026-12-19", "x") == 1  # not set up yet
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert run("openclaw-note", HOME, "2026-01-01", "x") == 1
    assert run("openclaw-note", HOME, "2026-12-19") == 1
    errors = capsys.readouterr().err
    assert "openclaw-setup" in errors and "no visit" in errors and "give a visit and a text" in errors


def test_a_sandbox_made_for_other_settings_is_replaced(
    host: Path, run: Run, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenClaw keeps using the sandbox it made, also after a change of what it may reach."""
    settings = make_settings(host / "state")
    good = {"network_middlewares": attachment_section(settings, TENANT_A)}
    elsewhere = attachment_section(replace(settings, processor=Processor("host.docker.internal", 18990)), TENANT_A)
    policies = {"oc-good": good, "oc-old": {"network_middlewares": elsewhere}, "by-hand": {}}
    monkeypatch.setattr(cli_openclaw, "gateway_client", lambda: None)
    monkeypatch.setattr(cli_openclaw.wiring, "roster", lambda *_: SimpleNamespace(sandboxes_of=lambda _: tuple(policies)))
    monkeypatch.setattr(cli_openclaw, "PolicyReader", lambda: SimpleNamespace(effective_policy=policies.__getitem__))
    asked: list[tuple[str, ...]] = []

    def answer(_: OpenShell, *args: str, **__: Any) -> str:
        asked.append(args)
        if args[1] == "get" and ("sandbox", "delete", args[2]) in asked:
            raise ProvisionError("Some requested entity was not found")
        return "  Phase: Ready\n"

    monkeypatch.setattr(OpenShell, "run", answer)
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert [args for args in asked if args[1] == "delete"] == [("sandbox", "delete", "oc-old")]
    assert "oc-old" in capsys.readouterr().out


def test_a_sandbox_that_has_stopped_goes_before_the_key_is_renewed(
    host: Path, run: Run, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenShell waits until every sandbox with this key has the new one, and a stopped one never answers."""
    policy = {"network_middlewares": attachment_section(make_settings(host / "state"), TENANT_A)}
    phases = {"oc-up": "Ready", "oc-down": "Error", "by-hand": "Error"}
    did: list[str] = []

    def answer(_: OpenShell, *args: str, **__: Any) -> str:
        if args[1] == "delete":
            did.append(f"delete {args[2]}")
            del phases[args[2]]
        elif args[2] not in phases:
            raise ProvisionError("Some requested entity was not found")
        return f"  Phase: {phases.get(args[2])}\n"

    def register(*_: object) -> Files:
        did.append("renew the key")
        return Files(host / "profile.yaml", host / "policy.yaml")

    monkeypatch.setattr(cli_openclaw.wiring, "roster", lambda *_: SimpleNamespace(sandboxes_of=lambda _: tuple(phases)))
    monkeypatch.setattr(cli_openclaw, "PolicyReader", lambda: SimpleNamespace(effective_policy=lambda _: policy))
    monkeypatch.setattr(cli_openclaw, "register_customer", register)
    monkeypatch.setattr(OpenShell, "run", answer)
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert did == ["delete oc-down", "renew the key"]
    assert "oc-down had stopped" in capsys.readouterr().out


def test_the_agent_is_let_ask_in_every_sandbox_of_the_customer(
    run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """OpenClaw makes the sandbox itself, and a new gateway lets no agent propose a rule."""
    monkeypatch.setattr(cli_openclaw.wiring, "roster", lambda *_: SimpleNamespace(sandboxes_of=lambda _: ("oc-1", "oc-2")))
    asked: list[tuple[str, ...]] = []
    monkeypatch.setattr(OpenShell, "run", lambda self, *args, **_: asked.append(args) or "200")
    assert run("let-ask", HOME) == 0
    setting = ("--key", "agent_policy_proposals_enabled", "--value", "true")
    assert [args for args in asked if args[0] == "settings"] == [("settings", "set", name, *setting) for name in ("oc-1", "oc-2")]
    assert "14 Dock Street" in capsys.readouterr().out


def test_a_fresh_set_up_empties_the_desk(host: Path, run: Run) -> None:
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert run("openclaw-note", HOME, "2026-12-19", "x") == 0
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert (host / "spaces" / HOME / "messages.json").exists()
    seen = host / "state" / "rounds" / f"{HOME}.json"  # what the rounds saw on the old desk
    write_json(seen, {"2026-12-19: open": 0})
    assert run("openclaw-setup", HOME, "--fresh", *spaces(host)) == 0
    assert not (host / "spaces" / HOME / "messages.json").exists() and not seen.exists()


def test_the_model_of_a_home_is_the_one_it_was_set_up_with(host: Path, run: Run) -> None:
    with pytest.raises(SetupError, match="openclaw-setup"):
        openclaw_setup.model_in_use(HOME)
    assert run("openclaw-setup", HOME, *spaces(host)) == 0
    assert openclaw_setup.model_in_use(HOME) == "scripted/scripted-1"
    assert run("openclaw-setup", HOME, "--models", "vendor/model", *spaces(host)) == 0
    assert openclaw_setup.model_in_use(HOME) == "relay/vendor/model"


class Jobs:
    """OpenClaw's command line, with the jobs its gateway already has."""

    def __init__(self, existing: list[dict[str, str]], code: int = 0) -> None:
        self.existing, self.code, self.calls = existing, code, []

    def __call__(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        assert command[1:3] == ["--profile", HOME] and options["stdin"] == subprocess.DEVNULL
        self.calls.append(command[3:])
        out = json.dumps({"jobs": self.existing}) if command[4] == "list" else "{}"
        return subprocess.CompletedProcess(command, self.code, out, "gateway not running" if self.code else "")


def value(call: list[str], flag: str) -> str:
    return call[call.index(flag) + 1]


def test_the_agent_starts_every_morning_and_when_there_is_news(
    host: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    openclaw = Jobs([{"id": "old-1", "name": "morning"}, {"id": "other", "name": "something else"}])
    monkeypatch.setattr(cli_openclaw.subprocess, "run", openclaw)
    assert run("openclaw-jobs", HOME, "--every", "2m", "--tz", "America/New_York") == 0
    assert ["cron", "rm", "old-1"] in openclaw.calls and ["cron", "rm", "other"] not in openclaw.calls
    morning, watch = (call for call in openclaw.calls if call[1] == "add")
    assert (value(morning, "--name"), value(morning, "--cron"), value(morning, "--tz")) == (
        "morning", "0 7 * * *", "America/New_York",
    )  # fmt: skip
    assert (value(watch, "--name"), value(watch, "--every")) == ("desk-watch", "2m")
    assert "python3 desk.py news" in Path(value(watch, "--trigger-script")).read_text()
    for job in (morning, watch):
        assert (value(job, "--session"), value(job, "--message")) == ("isolated", "Do today's billing.")
        # Without "read" OpenClaw leaves the skill out of the prompt.
        assert "--no-deliver" in job and value(job, "--tools") == "exec,read"


def test_the_automations_can_be_switched_off(host: Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    openclaw = Jobs([{"id": "old-1", "name": "morning"}, {"id": "old-2", "name": "desk-watch"}])
    monkeypatch.setattr(cli_openclaw.subprocess, "run", openclaw)
    assert run("openclaw-jobs", HOME, "--off") == 0
    assert [call[1:] for call in openclaw.calls] == [["list", "--json"], ["rm", "old-1"], ["rm", "old-2"]]


def test_a_gateway_that_is_not_running_is_said_so(
    host: Path, run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_openclaw.subprocess, "run", Jobs([], code=1))
    assert run("openclaw-jobs", HOME) == 1
    assert "gateway not running" in capsys.readouterr().err
