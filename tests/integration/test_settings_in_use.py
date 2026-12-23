"""Set-up writes down which settings it used, so that no later command talks to the other Stripe."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from countersign import cli

pytestmark = pytest.mark.integration

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copytree(SCRIPTS, tmp_path / "scripts")
    (tmp_path / "scripts" / "look.sh").write_text('set -eu\n. "$(dirname "$0")/common.sh"\necho "$CONFIG"\n')
    return tmp_path


def look(project: Path, **env: str) -> str:
    clean = {name: value for name, value in os.environ.items() if name != "COUNTERSIGN_CONFIG"}
    command = ["bash", str(project / "scripts" / "look.sh")]
    done = subprocess.run(command, env={**clean, **env}, capture_output=True, text=True, check=True, timeout=30)
    return done.stdout.strip()


def set_up(project: Path, *args: str) -> None:
    """The set-up stops at its first step here, because this copy has no Python environment."""
    clean = {name: value for name, value in os.environ.items() if name != "COUNTERSIGN_CONFIG"}
    command = ["bash", str(project / "scripts" / "setup.sh"), *args]
    done = subprocess.run(command, env=clean, capture_output=True, text=True, check=False, timeout=30)
    assert done.returncode and "a card on file for every customer" in done.stdout


def test_the_scripts_use_what_was_set_up_last(project: Path) -> None:
    key = project / "key"
    key.write_text("STRIPE_TEST_KEY=none\n")
    assert look(project) == str(project / "countersign.json")
    set_up(project, "--offline")
    assert look(project) == str(project / "countersign.offline.json")
    set_up(project, "--key-file", str(key))
    assert look(project) == str(project / "countersign.json")


def test_another_company_has_settings_of_its_own(project: Path) -> None:
    rentals = project / "countersign.rentals.json"
    rentals.write_text("{}")
    set_up(project, "--offline", "--settings", str(rentals))
    assert look(project) == str(rentals)


def test_with_a_key_that_company_goes_to_stripe_itself(project: Path) -> None:
    key, garage, moved = project / "key", project / "countersign.garage.json", project / "run" / "garage.stripe.json"
    key.write_text("STRIPE_TEST_KEY=none\n")
    garage.write_text("{}")
    tools = project / ".venv" / "bin"
    tools.mkdir(parents=True)
    (tools / "python").write_text("#!/bin/sh\necho http://127.0.0.1:18990\n")  # what settings with a stand-in say
    (tools / "countersign").write_text(f'#!/bin/sh\ncase "$*" in *at-stripe) echo "{moved}" ;; *) exit 1 ;; esac\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    set_up(project, "--key-file", str(key), "--settings", str(garage))
    assert look(project) == str(moved)
    set_up(project, "--offline", "--settings", str(garage))
    assert look(project) == str(garage)


def test_the_agents_of_the_company_before_it_are_stopped_first(project: Path) -> None:
    """They hold the ports that the agents of the next one need."""
    log = project / "stopped"
    (project / "scripts" / "services.sh").write_text(f'#!/bin/sh\necho "$COUNTERSIGN_CONFIG $*" >>"{log}"\n')
    pools, rentals = project / "countersign.offline.json", project / "countersign.rentals.json"
    for settings in (pools, rentals):
        settings.write_text("{}")
    set_up(project, "--offline")
    set_up(project, "--offline")
    assert not log.exists()
    set_up(project, "--offline", "--settings", str(rentals))
    assert log.read_text() == f"{pools} stop\n"


@pytest.mark.parametrize(
    ("answers", "looks", "works"),
    [
        (["Nothing was billed."], 1, True),
        (["sandbox is not ready"] * 6 + ["Nothing was billed."], 7, True),  # a restarted gateway starts it again
        (["no guard", "no guard", "Nothing was billed."], 3, True),
        (["no guard"] * 9, 3, False),
    ],
)
def test_the_first_look_waits_for_a_sandbox_that_is_still_starting(
    project: Path, answers: list[str], looks: int, works: bool
) -> None:
    said, log, tools = project / "said", project / "looks", project / ".venv" / "bin"
    said.write_text("".join(f"{answer}\n" for answer in answers))
    tools.mkdir(parents=True)
    ok = "#!/bin/sh\nexit 0\n"
    stubs = {
        tools / "python": "#!/bin/sh\necho dock-street-14\n",  # the customers, and that these settings are offline
        tools / "countersign": ok,
        project / "scripts" / "services.sh": ok,
        project / "scripts" / "gateway-ctl.sh": ok,
        project / "scripts" / "agent-turn.sh": f'#!/bin/sh\necho x >>"{log}"\nsed -n "$(grep -c x "{log}")p" "{said}"\n',
        project / "fast" / "sleep": ok,
    }
    (project / "fast").mkdir()
    for stub, words in stubs.items():
        stub.write_text(words)
        stub.chmod(0o755)
    path = f"{project / 'fast'}:{os.environ['PATH']}"
    clean = {name: value for name, value in os.environ.items() if name != "COUNTERSIGN_CONFIG"}
    command = ["bash", str(project / "scripts" / "setup.sh"), "--offline"]
    done = subprocess.run(command, env={**clean, "PATH": path}, capture_output=True, text=True, check=False, timeout=30)
    assert (done.returncode == 0) is works, done.stderr
    assert log.read_text().count("x") == looks
    assert works or "cannot read its payments: no guard" in done.stderr


def test_at_another_service_there_is_no_card_and_the_key_goes_to_openshell_only(project: Path) -> None:
    key, settings, log = project / "github.env", project / "countersign.branches.json", project / "commands"
    key.write_text("GITHUB_TOKEN=only-for-this-test\n")
    settings.write_text("{}")
    tools = project / ".venv" / "bin"
    tools.mkdir(parents=True)
    ok = "#!/bin/sh\nexit 0\n"
    kinds = 'case "$*" in *cards*) echo service ;; *local_url*) ;; *) echo sam ;; esac'
    stubs = {
        tools / "python": f"#!/bin/sh\n{kinds}\n",
        tools / "countersign": f'#!/bin/sh\nshift 2\necho "$*" >>"{log}"\n',
        project / "scripts" / "services.sh": ok,
        project / "scripts" / "gateway-ctl.sh": ok,
        project / "scripts" / "agent-turn.sh": f'#!/bin/sh\necho "$*" >>"{log}"\necho \'I ran it. {{"status": "reached"}}\'\n',
    }
    for stub, words in stubs.items():
        stub.write_text(words)
        stub.chmod(0o755)
    command = ["bash", str(project / "scripts" / "setup.sh"), "--key-file", str(key), "--settings", str(settings), "--fresh"]
    clean = {name: value for name, value in os.environ.items() if name != "COUNTERSIGN_CONFIG"}
    done = subprocess.run(command, env=clean, capture_output=True, text=True, check=False, timeout=30)
    assert done.returncode == 0, done.stderr
    said = log.read_text().splitlines()
    assert said[:2] == ["guard-setup", f"openclaw-setup sam --fresh --key-file {key}"]
    assert "run sam scripted run this command: python3 request.py check" in said
    assert "only-for-this-test" not in "".join([*said, done.stdout, done.stderr])


def test_settings_named_by_hand_come_first(project: Path) -> None:
    set_up(project, "--offline")
    assert look(project, COUNTERSIGN_CONFIG="other.json") == str(project / "other.json")


def test_the_command_uses_them_too(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(project)
    assert cli.settings_in_use() == Path("countersign.json")
    set_up(project, "--offline")
    assert cli.settings_in_use() == project / "countersign.offline.json"
