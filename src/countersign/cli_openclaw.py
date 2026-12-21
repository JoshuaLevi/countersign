"""One confined OpenClaw agent per customer: `openclaw-setup`, `openclaw-jobs`, `openclaw-note`.

The generated profile knows two model endpoints, both on this machine: the
model relay for hosted models and the scripted stand-in. Pick one per run with
`openclaw --model relay/<vendor/model>` or `--model scripted/scripted-1`.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from pathlib import Path

from countersign.cards import CardStore
from countersign.cli_common import CliError, tenant_named
from countersign.config import Settings
from countersign.openclaw_setup import (
    CONFIG_FILE_NAME,
    DEFAULT_RELAY_PORT,
    DEFAULT_SCRIPTED_PORT,
    IMAGE_AGENT_BINARIES,
    Layout,
    Runtime,
    SetupError,
    add_message,
    clear_messages,
    forget_the_day,
    gateway_port,
    install,
    missing_agent_binaries,
    render_home,
    sandbox_stripe_url,
)
from countersign.provision import DEFAULT_IMAGE, OpenShell, register_customer
from countersign.stripe.keys import load_key

PROJECT_DIR = Path(__file__).resolve().parents[2]
OPENCLAW_ASSETS = PROJECT_DIR / "openclaw"
WATCH_SCRIPT = OPENCLAW_ASSETS / "desk-watch.js"
PLUGIN_DIR = Path.home() / ".openclaw" / "extensions" / "openshell"
WORKSPACES_DIR_NAME = "workspaces"
MORNING_JOB, WATCH_JOB = "morning", "desk-watch"
TASK = "Do today's billing."
AT_SEVEN = "0 7 * * *"
WATCH_EVERY = "5m"
RUN_SECONDS = 900
OPENCLAW_TIMEOUT_SECONDS = 60


def profile_dir(tenant_name: str) -> Path:
    """Where `openclaw --profile <tenant>` keeps its config and state."""
    return Path.home() / f".openclaw-{tenant_name}"


def _command(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise SetupError(f"the {name} command was not found")
    return found


def _workspace(settings: Settings, tenant_name: str, workspace_root: str) -> Path:
    root = Path(workspace_root) if workspace_root else settings.state_dir / WORKSPACES_DIR_NAME
    return root.resolve() / tenant_name


def _profile_workspace(settings: Settings, tenant_name: str) -> Path:
    """The workspace this customer's OpenClaw profile was set up with."""
    try:
        doc = json.loads((profile_dir(tenant_name) / CONFIG_FILE_NAME).read_text(encoding="utf-8"))
        return Path(str(doc["agents"]["defaults"]["workspace"]))
    except (OSError, ValueError, KeyError, TypeError):
        return _workspace(settings, tenant_name, "")


def cmd_openclaw_setup(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    if missing_agent_binaries(settings) and args.image == DEFAULT_IMAGE:
        raise SetupError(f"add {list(IMAGE_AGENT_BINARIES)} to agent_binaries in the settings first")
    if not (PLUGIN_DIR / "openclaw.plugin.json").is_file():
        raise SetupError(f"OpenClaw's OpenShell plugin is not installed at {PLUGIN_DIR}")
    card = CardStore(settings.state_dir).card(tenant.name)
    openshell = _command("openshell")
    layout = Layout(_workspace(settings, tenant.name, args.workspace_root), profile_dir(tenant.name))
    files = register_customer(OpenShell(openshell), settings, tenant, load_key(settings.state_dir))
    runtime = Runtime(
        Path(openshell), PLUGIN_DIR, files.policy, gateway_port(settings, tenant),
        tuple(args.models), args.image, args.relay_port, args.scripted_port,
    )  # fmt: skip
    home = render_home(tenant, card, settings.company, sandbox_stripe_url(settings.processor))
    install(tenant, home, layout, runtime, OPENCLAW_ASSETS)
    if args.fresh:
        forget_the_day(layout.workspace)
    print(f"workspace: {layout.workspace}")
    print(f"profile:   {layout.config_file}")
    print(f"model:     {runtime.primary_model}")
    print(f"gateway:   openclaw --profile {tenant.name} gateway run (port {runtime.gateway_port})")
    return 0


def _openclaw(tenant_name: str, *args: str) -> str:
    try:
        done = subprocess.run(
            [_command("openclaw"), "--profile", tenant_name, *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=OPENCLAW_TIMEOUT_SECONDS, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"openclaw {' '.join(args[:2])} could not run: {exc}") from exc
    if done.returncode != 0:
        words = (done.stderr or done.stdout).strip()
        raise SetupError(f"openclaw {' '.join(args[:2])} failed ({done.returncode}): {words}")
    return done.stdout


def _jobs_named(tenant_name: str, names: tuple[str, ...]) -> list[str]:
    try:
        jobs = json.loads(_openclaw(tenant_name, "cron", "list", "--json"))["jobs"]
        return [str(job["id"]) for job in jobs if job["name"] in names]
    except (ValueError, KeyError, TypeError) as exc:
        raise SetupError(f"openclaw's list of automations is unreadable: {exc}") from exc


def cmd_openclaw_jobs(settings: Settings, args: argparse.Namespace) -> int:
    """Let OpenClaw start the agent itself: every morning, and as soon as there is news."""
    tenant = tenant_named(settings, args.tenant)
    for job in _jobs_named(tenant.name, (MORNING_JOB, WATCH_JOB)):
        _openclaw(tenant.name, "cron", "rm", job)
    if args.off:
        print(f"{tenant.title}: the agent only starts when somebody starts it")
        return 0
    # Every run starts with an empty session. It may run commands in the sandbox and read files
    # there; without "read" OpenClaw leaves the skill out of the prompt.
    shared = (
        "--session", "isolated", "--message", TASK, "--tools", "exec,read", "--no-deliver",
        "--timeout-seconds", str(RUN_SECONDS), *(("--model", args.model) if args.model else ()),
    )  # fmt: skip
    zone = ("--tz", args.tz) if args.tz else ()
    _openclaw(tenant.name, "cron", "add", "--name", MORNING_JOB, "--cron", AT_SEVEN, *zone, *shared)
    _openclaw(
        tenant.name, "cron", "add", "--name", WATCH_JOB, "--every", args.every,
        "--trigger-script", str(WATCH_SCRIPT), *shared,
    )  # fmt: skip
    print(f"{tenant.title}: the agent starts at 07:00, and within {args.every} when there is news")
    return 0


def cmd_openclaw_note(settings: Settings, args: argparse.Namespace) -> int:
    """Put a message on a visit, as if the office forwarded a call or an email."""
    tenant = tenant_named(settings, args.tenant)
    workspace = _profile_workspace(settings, tenant.name)
    if args.clear:
        clear_messages(workspace)
        print(f"{tenant.title}: messages cleared")
        return 0
    if not args.visit or not args.text:
        raise CliError("give a visit and a text, or --clear")
    count = add_message(workspace, args.visit, args.text)
    print(f"{tenant.title}, visit {args.visit}: {count} message(s)")
    return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    setup = commands.add_parser("openclaw-setup", help="an OpenClaw agent for one customer")
    setup.add_argument("tenant")
    setup.add_argument("--models", nargs="*", default=[], metavar="VENDOR/MODEL",
                       help="hosted models to offer through the model relay; the first is the default")
    setup.add_argument("--relay-port", type=int, default=DEFAULT_RELAY_PORT)
    setup.add_argument("--scripted-port", type=int, default=DEFAULT_SCRIPTED_PORT)
    setup.add_argument("--workspace-root", default="", help="folder that holds one workspace per customer")
    setup.add_argument("--image", default=DEFAULT_IMAGE, help="sandbox image (needs python3)")
    setup.add_argument("--fresh", action="store_true", help="empty the desk: answers, messages and reports")
    setup.set_defaults(handler=cmd_openclaw_setup)
    jobs = commands.add_parser("openclaw-jobs", help="let OpenClaw start the agent by itself")
    jobs.add_argument("tenant")
    jobs.add_argument("--every", default=WATCH_EVERY, help="how often to look for news, for example 2m")
    jobs.add_argument("--tz", default="", help="time zone of the morning run, for example America/New_York")
    jobs.add_argument("--model", default="", help="model for these runs, for example scripted/scripted-1")
    jobs.add_argument("--off", action="store_true", help="remove both automations")
    jobs.set_defaults(handler=cmd_openclaw_jobs)
    note = commands.add_parser("openclaw-note", help="a message on a visit, as the office would forward it")
    note.add_argument("tenant")
    note.add_argument("visit", nargs="?", default="")
    note.add_argument("text", nargs="?", default="")
    note.add_argument("--clear", action="store_true", help="remove every message")
    note.set_defaults(handler=cmd_openclaw_note)
