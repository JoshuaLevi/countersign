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
COUNTERSIGN = """#!/bin/sh
case "$*" in
  *"gateway-block where") printf '%s\\n' "$HOME/openshell/gateway.toml" "touch $HOME/restarted" ;;
  *"gateway-block add"*) cat; echo "# our block" ;;
  *"gateway-block only"*) echo "# our block" ;;
esac
"""


@pytest.fixture
def authority(tmp_path: Path) -> Path:
    file = tmp_path / "ca.crt"
    file.write_text("first authority\n")
    return file


def program(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    file.chmod(0o755)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A copy of the scripts, next to stand-ins for the programs that would touch a real gateway."""
    shutil.copytree(SCRIPTS, tmp_path / "scripts")
    program(tmp_path / ".venv" / "bin" / "countersign", COUNTERSIGN)
    for name in ("openshell", "openshell-gateway"):  # the scripts look here first
        program(tmp_path / "home" / ".local" / "bin" / name, "#!/bin/sh\nexit 0\n")
    return tmp_path / "home"


def control(home: Path, action: str, checkout: Path | None = None) -> str:
    command = [str((checkout or home.parent) / "scripts" / "gateway-ctl.sh"), action]
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=30).stderr


@pytest.fixture
def reload(home: Path, authority: Path) -> Reload:
    config = home / "openshell" / "gateway.toml"
    config.parent.mkdir()
    guard = GuardEndpoint("charge-guard", "192.0.2.10", 18995, authority)
    config.write_text(GATEWAY + render_block(home / "interceptor.sock", guard))

    def run() -> str:
        (home / "restarted").unlink(missing_ok=True)
        said = control(home, "reload")
        assert (home / "restarted").exists() == ("restarting" in said)
        return "restarted" if "restarting" in said else "left alone" if "already runs" in said else said

    return run


def test_the_gateway_is_restarted_once_for_a_new_configuration(reload: Reload) -> None:
    assert [reload(), reload()] == ["restarted", "left alone"]


def test_a_new_authority_for_the_guard_is_a_reason_to_restart(reload: Reload, authority: Path) -> None:
    """OpenShell reads it only when it starts. With the old one it refuses every request to Stripe."""
    reload()
    authority.write_text("second authority\n")
    assert [reload(), reload()] == ["restarted", "left alone"]


def test_a_second_checkout_on_this_computer_loads_other_settings(home: Path, reload: Reload, tmp_path: Path) -> None:
    """There is one gateway. The first checkout took the settings of the second for its own, and set-up stopped."""
    second, config = tmp_path / "second", home / "openshell" / "gateway.toml"
    for part in ("scripts", ".venv"):
        shutil.copytree(tmp_path / part, second / part)
    first = config.read_text()
    reload()
    config.write_text(first + "# settings of the second checkout\n")
    assert "restarting" in control(home, "reload", second)
    config.write_text(first)
    assert [reload(), reload()] == ["restarted", "left alone"]


def test_a_gateway_that_runs_on_its_defaults_gets_a_file(home: Path) -> None:
    assert "made" in control(home, "register")
    config = home / "openshell" / "gateway.toml"
    assert config.read_text().splitlines() == ["[openshell]", "version = 2", "", "[openshell.gateway]", "# our block"]
    assert "our block" not in config.with_name("gateway.toml.bak-countersign").read_text()
    config.write_text(GATEWAY)
    assert "made" not in control(home, "register") and config.read_text() == GATEWAY + "# our block\n"
