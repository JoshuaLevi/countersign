"""Where this computer's OpenShell gateway reads its configuration, and how it is restarted.

The places and the commands are those of OpenShell's installation page, in the order in which the
gateway looks. For a gateway somewhere else, set the two variables.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

FILE_VARIABLE = "OPENSHELL_GATEWAY_TOML"
RESTART_VARIABLE = "OPENSHELL_GATEWAY_RESTART"
FILE = Path("openshell") / "gateway.toml"
BREW = "brew services restart openshell"
SYSTEMD = "systemctl --user restart openshell-gateway"
SNAP = "systemctl --user restart snap.openshell.user-gateway.service"
BY_HAND = "launchctl kickstart -k gui/$(id -u)/ai.openshell.gateway.manual"
BREW_PREFIXES = ("/opt/homebrew", "/usr/local")  # Apple Silicon, Intel


@dataclass(frozen=True)
class GatewayPlace:
    file: Path
    restart: str  # a command for the shell


def _installations(environ: Mapping[str, str], home: Path, system: str) -> Iterator[GatewayPlace]:
    config = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
    yield GatewayPlace(config / FILE, BREW if system == "darwin" else SYSTEMD)
    prefix = environ.get("HOMEBREW_PREFIX")
    for brew in (prefix,) if prefix else BREW_PREFIXES:
        yield GatewayPlace(Path(brew) / "var" / FILE, BREW)
    yield GatewayPlace(home / "snap" / "openshell" / "common" / ".config" / FILE, SNAP)
    yield GatewayPlace(home / ".local" / "state" / "openshell" / "manual" / "gateway.toml", BY_HAND)


def find_gateway(environ: Mapping[str, str], home: Path, system: str) -> GatewayPlace:
    """The first file that exists. Without one the gateway runs on its defaults, and reads the first place."""
    places = list(_installations(environ, home, system))
    named = environ.get(FILE_VARIABLE)
    if named:
        found = next((place for place in places if place.file == Path(named)), GatewayPlace(Path(named), places[0].restart))
    else:
        found = next((place for place in places if place.file.is_file()), places[0])
    return GatewayPlace(found.file, environ.get(RESTART_VARIABLE) or found.restart)
