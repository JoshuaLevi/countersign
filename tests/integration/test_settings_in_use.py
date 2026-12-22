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


def test_settings_named_by_hand_come_first(project: Path) -> None:
    set_up(project, "--offline")
    assert look(project, COUNTERSIGN_CONFIG="other.json") == str(project / "other.json")


def test_the_command_uses_them_too(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(project)
    assert cli.settings_in_use() == Path("countersign.json")
    set_up(project, "--offline")
    assert cli.settings_in_use() == project / "countersign.offline.json"
