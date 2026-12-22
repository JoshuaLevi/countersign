"""gateway-ctl.sh restarts the OpenShell gateway when, and only when, it has to."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from countersign.registration import GuardEndpoint, render_block

pytestmark = pytest.mark.integration

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
GATEWAY = '[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = "docker"\n'
Reload = Callable[[], str]


@pytest.fixture
def authority(tmp_path: Path) -> Path:
    file = tmp_path / "ca.crt"
    file.write_text("first authority\n")
    return file


@pytest.fixture
def reload(tmp_path: Path, authority: Path) -> Reload:
    """Runs a copy of the script, next to stand-ins for the programs that would touch a real gateway."""
    shutil.copytree(SCRIPTS, tmp_path / "scripts")
    (tmp_path / "run").mkdir()
    home = tmp_path / "home" / ".local" / "bin"  # where the scripts look first
    home.mkdir(parents=True)
    for name in ("openshell", "launchctl"):
        (home / name).write_text("#!/bin/sh\nexit 0\n")
        (home / name).chmod(0o755)
    config = tmp_path / "gateway.toml"
    guard = GuardEndpoint("charge-guard", "192.0.2.10", 18995, authority)
    config.write_text(GATEWAY + render_block(tmp_path / "interceptor.sock", guard))
    env = {**os.environ, "HOME": str(tmp_path / "home"), "OPENSHELL_GATEWAY_TOML": str(config)}

    def run() -> str:
        command = [str(tmp_path / "scripts" / "gateway-ctl.sh"), "reload"]
        done = subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=30)
        return "restarted" if "restarting" in done.stderr else "left alone" if "already runs" in done.stderr else done.stderr

    return run


def test_the_gateway_is_restarted_once_for_a_new_configuration(reload: Reload) -> None:
    assert [reload(), reload()] == ["restarted", "left alone"]


def test_a_new_authority_for_the_guard_is_a_reason_to_restart(reload: Reload, authority: Path) -> None:
    """OpenShell reads it only when it starts. With the old one it refuses every request to Stripe."""
    reload()
    authority.write_text("second authority\n")
    assert [reload(), reload()] == ["restarted", "left alone"]
