"""The gateway's configuration is found where OpenShell's own packages put it."""

from __future__ import annotations

from pathlib import Path

import pytest

from countersign.gateway_place import GatewayPlace, find_gateway

pytestmark = pytest.mark.unit

BREW = "brew services restart openshell"
SYSTEMD = "systemctl --user restart openshell-gateway"
SNAP = "systemctl --user restart snap.openshell.user-gateway.service"
BY_HAND = "launchctl kickstart -k gui/$(id -u)/ai.openshell.gateway.manual"


@pytest.mark.parametrize(
    ("system", "file", "restart"),
    [
        ("darwin", "home/.config/openshell/gateway.toml", BREW),
        ("linux", "home/.config/openshell/gateway.toml", SYSTEMD),
        ("darwin", "homebrew/var/openshell/gateway.toml", BREW),
        ("linux", "home/snap/openshell/common/.config/openshell/gateway.toml", SNAP),
        ("darwin", "home/.local/state/openshell/manual/gateway.toml", BY_HAND),
    ],
)
def test_every_kind_of_installation(tmp_path: Path, system: str, file: str, restart: str) -> None:
    where = tmp_path / file
    where.parent.mkdir(parents=True)
    where.touch()
    environ = {"HOMEBREW_PREFIX": str(tmp_path / "homebrew")}
    assert find_gateway(environ, tmp_path / "home", system) == GatewayPlace(where, restart)


def test_the_file_the_gateway_reads_first_wins(tmp_path: Path) -> None:
    first, second = tmp_path / "xdg/openshell/gateway.toml", tmp_path / "homebrew/var/openshell/gateway.toml"
    for file in (first, second):
        file.parent.mkdir(parents=True)
        file.touch()
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "HOMEBREW_PREFIX": str(tmp_path / "homebrew")}
    assert find_gateway(environ, tmp_path / "home", "darwin").file == first


def test_a_gateway_without_a_file_would_read_this_one(tmp_path: Path) -> None:
    place = find_gateway({"HOMEBREW_PREFIX": str(tmp_path / "none")}, tmp_path, "linux")
    assert place == GatewayPlace(tmp_path / ".config/openshell/gateway.toml", SYSTEMD)


def test_a_gateway_somewhere_else_is_named_by_hand(tmp_path: Path) -> None:
    environ = {"OPENSHELL_GATEWAY_TOML": "/srv/gateway.toml", "OPENSHELL_GATEWAY_RESTART": "service gateway restart"}
    assert find_gateway(environ, tmp_path, "linux") == GatewayPlace(Path("/srv/gateway.toml"), "service gateway restart")


def test_the_way_to_restart_fits_a_file_that_was_named(tmp_path: Path) -> None:
    file = tmp_path / ".local/state/openshell/manual/gateway.toml"
    assert find_gateway({"OPENSHELL_GATEWAY_TOML": str(file)}, tmp_path, "darwin") == GatewayPlace(file, BY_HAND)
