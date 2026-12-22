"""`scripts/services.sh start rounds`: one watcher for all homes, instead of OpenClaw's gateways."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
# Plays the project's Python: names the homes, and is the watcher that goes on until it is stopped.
PYTHON = """#!/bin/sh
case "$*" in
  *t.name*) echo dock-street-14 ferry-lane-3 ;;
  *"$BROKEN"*) echo "no gateway answers"; exit 1 ;;
  *openclaw-rounds*) echo "$*" >>"$(dirname "$0")/began"; exec sleep 60 ;;
esac
"""


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Path]:
    shutil.copytree(SCRIPTS, tmp_path / "scripts")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(PYTHON)
    python.chmod(0o755)
    (tmp_path / "run").mkdir()
    yield tmp_path
    services(tmp_path, "stop")


def services(project: Path, *words: str, broken: str = "nothing") -> subprocess.CompletedProcess[str]:
    command = [str(project / "scripts" / "services.sh"), *words]
    env = {**os.environ, "COUNTERSIGN_CONFIG": "pools.json", "BROKEN": broken}
    return subprocess.run(command, env=env, capture_output=True, text=True, check=False, timeout=30)


def test_the_watcher_goes_round_until_everything_is_stopped(project: Path) -> None:
    assert services(project, "start", "rounds").returncode == 0
    began = (project / ".venv" / "bin" / "began").read_text()
    assert f"--config {project}/pools.json openclaw-rounds --every 300" in began
    assert "rounds running" in services(project, "status").stdout.splitlines()
    services(project, "stop")
    assert "rounds stopped" in services(project, "status").stdout.splitlines()


def test_a_watcher_that_cannot_start_is_not_silent(project: Path) -> None:
    done = services(project, "start", "rounds", broken="openclaw-rounds")
    assert done.returncode and "no gateway answers" in done.stderr


def test_one_home_is_not_watched_twice(project: Path) -> None:
    """Two watchers would wake the same agent for the same note."""
    (project / "run" / "openclaw-ferry-lane-3.pid").write_text(str(os.getppid()))
    done = services(project, "start", "rounds")
    (project / "run" / "openclaw-ferry-lane-3.pid").unlink()  # the clean-up must not stop our own parent
    assert done.returncode and "services.sh stop openclaw" in done.stderr
    assert not (project / ".venv" / "bin" / "began").exists()
