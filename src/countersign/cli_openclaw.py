"""`countersign openclaw-setup`: one confined OpenClaw agent per customer.

The generated profile knows two model endpoints, both on this machine: the
model relay for hosted models and the scripted stand-in. Pick one per run with
`openclaw --model relay/<vendor/model>` or `--model scripted/scripted-1`.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from countersign.config import Settings
from countersign.openclaw_setup import (
    CONFIG_FILE_NAME,
    DEFAULT_IMAGE,
    DEFAULT_RELAY_PORT,
    DEFAULT_SCRIPTED_PORT,
    IMAGE_AGENT_BINARIES,
    TEMPLATE_DIR_NAME,
    TICKETS_FILE_NAME,
    Layout,
    Runtime,
    SetupError,
    install,
    load_ticket,
    missing_agent_binaries,
    set_ticket_notes,
)

PROJECT_DIR = Path(__file__).resolve().parents[2]
OPENCLAW_ASSETS = PROJECT_DIR / "openclaw"
PLUGIN_DIR = Path.home() / ".openclaw" / "extensions" / "openshell"
FALLBACK_OPENSHELL = Path.home() / ".local" / "bin" / "openshell"
WORKSPACES_DIR_NAME = "workspaces"


def profile_dir(tenant_name: str) -> Path:
    """Where `openclaw --profile <tenant>` keeps its config and state."""
    return Path.home() / f".openclaw-{tenant_name}"


def _runtime(args: argparse.Namespace) -> Runtime:
    if not (PLUGIN_DIR / "openclaw.plugin.json").is_file():
        raise SetupError(f"OpenClaw's OpenShell plugin is not installed at {PLUGIN_DIR}")
    binary = shutil.which("openshell") or str(FALLBACK_OPENSHELL)
    if not Path(binary).is_file():
        raise SetupError("the openshell command was not found")
    return Runtime(
        Path(binary), PLUGIN_DIR, tuple(args.models), args.image, args.relay_port, args.scripted_port
    )


def _workspace(settings: Settings, tenant_name: str, workspace_root: str) -> Path:
    root = Path(workspace_root) if workspace_root else settings.state_dir / WORKSPACES_DIR_NAME
    return root.resolve() / tenant_name


def _profile_workspace(tenant_name: str) -> Path | None:
    """The workspace this customer's OpenClaw profile was set up with, if there is one."""
    try:
        doc = json.loads((profile_dir(tenant_name) / CONFIG_FILE_NAME).read_text(encoding="utf-8"))
        workspace = doc["agents"]["defaults"]["workspace"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return Path(workspace) if isinstance(workspace, str) and workspace else None


def cmd_openclaw_note(settings: Settings, args: argparse.Namespace) -> int:
    """Put free-text notes on a customer's ticket, or clear them."""
    tenant = settings.tenant(args.tenant)
    if tenant is None:
        raise SetupError(f"unknown tenant {args.tenant!r}")
    if not args.note and not args.clear:
        raise SetupError("give a note or --clear")
    notes = () if args.clear else tuple(args.note)
    known = None if args.workspace_root else _profile_workspace(tenant.name)
    set_ticket_notes(known or _workspace(settings, tenant.name, args.workspace_root), notes)
    print(f"ticket of {tenant.title}: {len(notes)} note(s)")
    return 0


def cmd_openclaw_setup(settings: Settings, args: argparse.Namespace) -> int:
    tenant = settings.tenant(args.tenant)
    if tenant is None:
        raise SetupError(f"unknown tenant {args.tenant!r}")
    missing = missing_agent_binaries(settings)
    if missing and args.image == DEFAULT_IMAGE:
        raise SetupError(
            f"add {list(IMAGE_AGENT_BINARIES)} to agent_binaries in the settings, then run "
            f"'countersign provision {tenant.name}' so the customer's profile allows them"
        )
    layout = Layout(_workspace(settings, tenant.name, args.workspace_root), profile_dir(tenant.name))
    card = load_ticket(OPENCLAW_ASSETS / TICKETS_FILE_NAME, tenant)
    runtime = _runtime(args)
    install(tenant, card, layout, runtime, OPENCLAW_ASSETS / TEMPLATE_DIR_NAME)
    print(f"workspace: {layout.workspace}")
    print(f"profile:   {layout.config_file}")
    print(f"model:     {runtime.primary_model}")
    return 0


def register(commands: argparse._SubParsersAction) -> None:
    setup = commands.add_parser("openclaw-setup")
    setup.add_argument("tenant")
    setup.add_argument("--models", nargs="*", default=[], metavar="VENDOR/MODEL",
                       help="hosted models to offer through the model relay; the first is the default")
    setup.add_argument("--relay-port", type=int, default=DEFAULT_RELAY_PORT)
    setup.add_argument("--scripted-port", type=int, default=DEFAULT_SCRIPTED_PORT)
    setup.add_argument("--workspace-root", default="", help="folder that holds one workspace per customer")
    setup.add_argument("--image", default=DEFAULT_IMAGE, help="sandbox image (needs python3)")
    setup.set_defaults(handler=cmd_openclaw_setup)
    note = commands.add_parser("openclaw-note", help="notes on a customer's ticket")
    note.add_argument("tenant")
    note.add_argument("note", nargs="*", help="one line per note; replaces the notes on the card")
    note.add_argument("--clear", action="store_true", help="remove every note")
    note.add_argument("--workspace-root", default="",
                      help="folder that holds one workspace per customer (default: the one the profile uses)")
    note.set_defaults(handler=cmd_openclaw_note)
