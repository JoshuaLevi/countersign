"""One watcher for all homes: whom it wakes, and how it looks at a desk."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import pytest

from countersign import cli, cli_rounds
from countersign.config import Tenant
from countersign.openclaw_setup import SetupError
from countersign.rounds import MAX_DESK_BYTES, NEW_CUSTOMER, RoundError, Rounds, SandboxDesks

from .factories import AGENT_BINARIES, TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

HOUR = 3600.0


class Desks:
    """Two desks on paper. A home that is ``broken`` can't be looked at, one that is ``stuck`` can't work."""

    def __init__(self, news: Mapping[str, Sequence[str]], broken: str = "", stuck: str = "") -> None:
        self.now, self.broken, self.stuck = dict(news), broken, stuck
        self.worked: list[str] = []

    def news(self, home: Tenant) -> Sequence[str]:
        if home.name == self.broken:
            raise RoundError("no sandbox")
        return self.now.get(home.name, ())

    def work(self, home: Tenant) -> None:
        self.worked.append(home.name)
        if home.name == self.stuck:
            raise RoundError("the agent stopped")


def rounds(desks: Desks, state: Path, clock: list[float]) -> Rounds:
    return Rounds(make_settings(state), desks, lambda: clock[0])


def test_only_the_home_with_news_wakes_its_agent_and_only_once(tmp_path: Path) -> None:
    desks = Desks({"ferry-lane-3": ["2026-12-18: open"]})
    one = rounds(desks, tmp_path, [0.0])
    seen = one.once()
    assert [(visit.customer, visit.news, visit.trouble) for visit in seen] == [
        ("14 Dock Street", (), ""), ("3 Ferry Lane", ("2026-12-18: open",), ""),
    ]  # fmt: skip
    one.once()
    assert desks.worked == ["ferry-lane-3"]


def test_what_was_seen_is_still_known_after_a_restart(tmp_path: Path) -> None:
    desks = Desks({"dock-street-14": ["2026-12-18: open"]})
    rounds(desks, tmp_path, [0.0]).once()
    rounds(desks, tmp_path, [60.0]).once()
    assert desks.worked == ["dock-street-14"]


def test_a_home_that_fails_does_not_keep_the_others_waiting(tmp_path: Path) -> None:
    desks = Desks({"ferry-lane-3": ["2026-12-18: open"]}, broken="dock-street-14")
    first, second = rounds(desks, tmp_path, [0.0]).once()
    assert (first.trouble, second.trouble) == ("no sandbox", "")
    assert desks.worked == ["ferry-lane-3"]


def test_an_agent_that_stopped_halfway_gets_another_try_after_an_hour_and_not_every_round(tmp_path: Path) -> None:
    clock = [0.0]
    desks = Desks({"dock-street-14": ["2026-12-18: drafted"]}, stuck="dock-street-14")
    one = rounds(desks, tmp_path, clock)
    assert one.once()[0].trouble == "the agent stopped"
    for clock[0] in (300.0, HOUR - 1):
        one.once()
    assert desks.worked == ["dock-street-14"]
    clock[0] = HOUR
    one.once()
    assert desks.worked == ["dock-street-14"] * 2


def test_more_homes_can_be_visited_at_once_and_are_told_in_their_own_order(tmp_path: Path) -> None:
    both = Barrier(2, timeout=5)

    class Together(Desks):
        def news(self, home: Tenant) -> Sequence[str]:
            both.wait()  # breaks when nobody else comes
            return super().news(home)

    seen = Rounds(make_settings(tmp_path), Together({}), at_once=2).once()
    assert [visit.customer for visit in seen] == ["14 Dock Street", "3 Ferry Lane"]


# Looking at a desk inside its sandbox


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    (folder / "visits").mkdir(parents=True)
    (folder / "visits" / "2026-12-18.md").write_text("Heater igniter.")
    (folder / "customer.json").write_text("{}")
    (folder / "desk.py").write_text("print('changed by the agent')")
    (folder / "SOUL.md").write_text("not needed for a look")
    return folder


class Shell:
    """Plays the ``openshell`` and ``agent-turn.sh`` commands."""

    def __init__(self, printed: str = '{"ok": true, "news": ["2026-12-18: open"]}', code: int = 0) -> None:
        self.printed, self.code = printed, code
        self.commands: list[list[str]] = []
        self.given: list[bytes] = []

    def __call__(self, command: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        self.commands.append(list(command))
        self.given.append(options.get("input") or b"")
        return subprocess.CompletedProcess(list(command), self.code, self.printed.encode(), b"no such file")


def desks(workspace: Path, shell: Shell, sandboxes: Sequence[str] = ("home-a", "oc-one")) -> SandboxDesks:
    return SandboxDesks("openshell", lambda _: sandboxes, lambda _: workspace, lambda home: f"relay/{home.name}", shell)


def test_a_look_takes_the_papers_into_the_sandbox_and_our_own_desk(workspace: Path) -> None:
    shell = Shell()
    assert desks(workspace, shell).news(TENANT_A) == ("2026-12-18: open",)
    assert shell.commands[0][:6] == ["openshell", "sandbox", "exec", "-n", "oc-one", "--no-tty"]
    with tarfile.open(fileobj=io.BytesIO(shell.given[0])) as taken:
        assert sorted(taken.getnames()) == ["customer.json", "desk.py", "visits/2026-12-18.md"]
        desk = taken.extractfile("desk.py")
        assert desk is not None and b"changed by the agent" not in desk.read()


def test_a_link_in_the_workspace_is_not_followed(workspace: Path, tmp_path: Path) -> None:
    (tmp_path / "secret").write_text("the Stripe key")
    (workspace / "visits" / "2026-12-19.md").symlink_to(tmp_path / "secret")
    shell = Shell()
    with pytest.raises(SetupError, match="link"):
        desks(workspace, shell).news(TENANT_A)
    assert shell.commands == []


def test_a_desk_that_is_too_big_is_not_sent(workspace: Path) -> None:
    (workspace / "visits" / "2026-12-19.md").write_bytes(b"x" * MAX_DESK_BYTES)
    with pytest.raises(RoundError, match="too big"):
        desks(workspace, Shell()).news(TENANT_A)


@pytest.mark.parametrize(
    ("shell", "words"),
    [
        (Shell(code=1), "no such file"),
        (Shell(printed="hello"), "unreadable"),
        (Shell(printed='{"news": "all"}'), "unreadable"),
        (Shell(printed='{"news": ["2026-12-18: open\\n14 Dock Street: nothing"]}'), "unreadable"),
        (Shell(printed='{"news": ["\\u001b[2J: open"]}'), "unreadable"),
    ],
)
def test_a_desk_that_cannot_be_read_is_trouble_and_not_silence(workspace: Path, shell: Shell, words: str) -> None:
    with pytest.raises(RoundError, match=words):
        desks(workspace, shell).news(TENANT_A)


def test_a_home_without_a_sandbox_gets_one_from_openclaw_by_working_there(workspace: Path) -> None:
    shell = Shell()
    assert desks(workspace, shell, sandboxes=("home-a",)).news(TENANT_A) == (NEW_CUSTOMER,)
    assert shell.commands == []


def test_the_agent_works_with_the_model_of_its_home(workspace: Path) -> None:
    shell = Shell()
    desks(workspace, shell).work(TENANT_A)
    assert Path(shell.commands[0][0]).name == "agent-turn.sh"
    assert shell.commands[0][1:] == ["run", "dock-street-14", "relay/dock-street-14"]
    with pytest.raises(RoundError, match="no such file"):
        desks(workspace, Shell(code=3)).work(TENANT_A)


def test_a_command_that_is_not_there_is_trouble_too(workspace: Path) -> None:
    def missing(*_: Any, **__: Any) -> subprocess.CompletedProcess[bytes]:
        raise FileNotFoundError("openshell")

    with pytest.raises(RoundError, match="could not run"):
        SandboxDesks("openshell", lambda _: ("oc-one",), lambda _: workspace, str, missing).news(TENANT_A)


# The command


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    file = tmp_path / "countersign.json"
    tenants = [{"name": home.name, "sandbox": home.sandbox, "title": home.title} for home in (TENANT_A, TENANT_B)]
    processor = {"host": "api.stripe.com", "port": 443}
    file.write_text(json.dumps({
        "processor": processor, "tenants": tenants, "agent_binaries": list(AGENT_BINARIES),
        "state_dir": str(tmp_path / "state"), "company": "Blue Heron Pools",
    }))  # fmt: skip
    monkeypatch.setattr(cli_rounds, "gateway_client", lambda: None)
    monkeypatch.setattr(cli_rounds.wiring, "roster", lambda *_: SimpleNamespace(sandboxes_of=lambda _: ()))
    return file


def test_one_round_says_who_worked_and_what_went_wrong(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    played = Desks({"ferry-lane-3": ["2026-12-18: open"]}, broken="dock-street-14")
    monkeypatch.setattr(cli_rounds, "SandboxDesks", lambda *_: played)
    assert cli.main(["--config", str(config), "openclaw-rounds"]) == 1
    printed = capsys.readouterr().out
    assert "14 Dock Street: no sandbox" in printed
    assert "3 Ferry Lane: 2026-12-18: open, the agent worked" in printed
    assert "2 customers, 1 with something new" in printed


def test_with_every_it_goes_on_until_it_is_stopped(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    waited: list[float] = []

    def sleep(seconds: float) -> None:
        waited.append(seconds)
        if len(waited) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli_rounds, "SandboxDesks", lambda *_: Desks({}))
    monkeypatch.setattr(cli_rounds.time, "sleep", sleep)
    assert cli.main(["--config", str(config), "openclaw-rounds", "--every", "300"]) == 0
    assert waited == [300, 300, 300]
    assert capsys.readouterr().out.count("2 customers, nothing new") == 1  # a quiet round is only said once
