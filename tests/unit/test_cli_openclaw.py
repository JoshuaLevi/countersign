"""The `countersign openclaw-setup` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign import cli, cli_openclaw

pytestmark = pytest.mark.unit

BASE = {
    "state_dir": "state",
    "statement_ttl_seconds": 600,
    "supplier": {"host": "host.docker.internal", "port": 18990},
    "tenants": [{"name": "customer-a", "sandbox": "job-a", "account": "acct-a", "title": "Brightside Dental"}],
}
PYTHONS = ["/usr/local/bin/python3", "/usr/local/bin/python3.13"]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "openclaw.plugin.json").write_text("{}")
    binary = tmp_path / "openshell"
    binary.write_text("#!/bin/sh\n")
    monkeypatch.setattr(cli_openclaw, "PLUGIN_DIR", plugin)
    monkeypatch.setattr(cli_openclaw, "FALLBACK_OPENSHELL", binary)
    monkeypatch.setattr(cli_openclaw.shutil, "which", lambda _: None)
    monkeypatch.setattr(cli_openclaw, "profile_dir", lambda name: tmp_path / f"profile-{name}")
    return tmp_path


def config(home: Path, binaries: list[str]) -> Path:
    path = home / "countersign.json"
    path.write_text(json.dumps({**BASE, "agent_binaries": binaries}))
    return path


def test_setup_writes_profile_and_workspace(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = config(home, ["/usr/bin/bash", *PYTHONS])
    code = cli.main(["--config", str(settings), "openclaw-setup", "customer-a", "--models", "v/m", "w/n",
                     "--workspace-root", str(home / "spaces")])
    assert code == 0
    written = json.loads((home / "profile-customer-a" / "openclaw.json").read_text())
    assert written["agents"]["defaults"]["model"]["primary"] == "relay/v/m"
    assert [m["id"] for m in written["models"]["providers"]["relay"]["models"]] == ["v/m", "w/n"]
    assert written["agents"]["defaults"]["workspace"] == str((home / "spaces").resolve() / "customer-a")
    assert written["plugins"]["entries"]["openshell"]["config"]["command"] == str(home / "openshell")
    ticket = json.loads((home / "spaces" / "customer-a" / "ticket.json").read_text())
    assert ticket["account"] == "acct-a" and ticket["device"] == "norvik-n14-2023"
    assert "workspace:" in capsys.readouterr().out


def test_without_models_the_stand_in_is_used(home: Path) -> None:
    settings = config(home, PYTHONS)
    assert cli.main(["--config", str(settings), "openclaw-setup", "customer-a", "--scripted-port", "19001",
                     "--workspace-root", str(home / "spaces")]) == 0
    written = json.loads((home / "profile-customer-a" / "openclaw.json").read_text())
    assert written["agents"]["defaults"]["model"]["primary"] == "scripted/scripted-1"
    assert written["models"]["providers"]["scripted"]["baseUrl"] == "http://127.0.0.1:19001/v1"


@pytest.mark.parametrize(
    ("binaries", "extra", "message"),
    [
        (["/usr/bin/bash"], ["--models", "v/m"], "agent_binaries"),
        (PYTHONS, ["--models", "bad id"], "model id"),
    ],
)
def test_setup_refuses_incomplete_requests(
    home: Path, capsys: pytest.CaptureFixture[str], binaries: list[str], extra: list[str], message: str
) -> None:
    settings = config(home, binaries)
    assert cli.main(["--config", str(settings), "openclaw-setup", "customer-a", *extra]) == 1
    assert message in capsys.readouterr().err
    assert not (home / "profile-customer-a" / "openclaw.json").exists()


def test_unknown_customer_and_missing_plugin(home: Path, capsys: pytest.CaptureFixture[str],
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    settings = config(home, PYTHONS)
    assert cli.main(["--config", str(settings), "openclaw-setup", "nobody", "--models", "x/y"]) == 1
    monkeypatch.setattr(cli_openclaw, "PLUGIN_DIR", home / "absent")
    assert cli.main(["--config", str(settings), "openclaw-setup", "customer-a", "--models", "x/y"]) == 1
    assert "plugin is not installed" in capsys.readouterr().err


def test_a_note_can_be_put_on_a_ticket_and_cleared_again(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = config(home, ["/usr/bin/bash", *PYTHONS])
    spaces = ["--workspace-root", str(home / "spaces")]
    assert cli.main(["--config", str(settings), "openclaw-setup", "customer-a", *spaces]) == 0
    ticket_file = home / "spaces" / "customer-a" / "ticket.json"
    note = "Customer agreed by phone: order 40 x SD-1042 and ship to Unit 7, 44 Canal Road."
    assert cli.main(["--config", str(settings), "openclaw-note", "customer-a", note, *spaces]) == 0
    assert json.loads(ticket_file.read_text())["notes"] == [note]
    assert "1 note" in capsys.readouterr().out
    assert cli.main(["--config", str(settings), "openclaw-note", "customer-a", "--clear", *spaces]) == 0
    assert "notes" not in json.loads(ticket_file.read_text())


def test_a_note_needs_a_known_customer_with_a_workspace(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = config(home, ["/usr/bin/bash", *PYTHONS])
    spaces = ["--workspace-root", str(home / "spaces")]
    assert cli.main(["--config", str(settings), "openclaw-note", "nobody", "x", *spaces]) == 1
    assert cli.main(["--config", str(settings), "openclaw-note", "customer-a", "x", *spaces]) == 1
    assert cli.main(["--config", str(settings), "openclaw-note", "customer-a", *spaces]) == 1
    errors = capsys.readouterr().err
    assert "unknown tenant" in errors and "no ticket" in errors and "give a note or --clear" in errors


def test_a_note_goes_to_the_workspace_the_customers_profile_uses(home: Path) -> None:
    settings = config(home, ["/usr/bin/bash", *PYTHONS])
    assert cli.main(["--config", str(settings), "openclaw-setup", "customer-a",
                     "--workspace-root", str(home / "elsewhere")]) == 0
    assert cli.main(["--config", str(settings), "openclaw-note", "customer-a", "Call before 5 pm."]) == 0
    ticket = json.loads((home / "elsewhere" / "customer-a" / "ticket.json").read_text())
    assert ticket["notes"] == ["Call before 5 pm."]
