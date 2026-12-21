"""Set up one OpenClaw agent per customer, confined by an OpenShell sandbox.

Each customer gets its own OpenClaw profile (config and state), its own
workspace (instructions, skill, helper, ticket) and its own OpenShell
credential provider. The sandbox itself is created by OpenClaw's OpenShell
plugin on the first turn; it gets no policy file here, so the only supplier
access it has is what the customer's provider profile carries: reads and
quotes. Order routes come from the paying customer's signature, one at a time.

Nothing in the generated files is secret. OpenClaw reaches models through two
local endpoints only: the model relay (which holds the real model key and
removes personal details from prompts) and the scripted stand-in.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.config import NAME_PATTERN, Settings, Tenant

TEMPLATE_DIR_NAME = "workspace"
TICKETS_FILE_NAME = "tickets.json"
TICKET_FILE_NAME = "ticket.json"
NOTES_FIELD = "notes"
MAX_NOTE_CHARS = 500
CONFIG_FILE_NAME = "openclaw.json"
DEFAULT_IMAGE = "docker.io/library/python:3.13-slim-bookworm"
# The helper runs under this interpreter in DEFAULT_IMAGE; OpenShell matches the resolved path.
IMAGE_AGENT_BINARIES = ("/usr/local/bin/python3", "/usr/local/bin/python3.13")
SANDBOX_TOOLS = ("exec", "process", "read", "write", "edit", "ls", "apply_patch")
HOST_TOOLS_DENIED = ("group:web", "browser")
SANDBOX_WORKSPACE = "/sandbox/workspace"
SANDBOX_AGENT_DIR = "/sandbox/agent"
PLUGIN_TIMEOUT_SECONDS = 180
SCRIPTED_PROVIDER = "scripted"
SCRIPTED_MODEL = "scripted-1"
RELAY_PROVIDER = "relay"
DEFAULT_RELAY_PORT = 18997
DEFAULT_SCRIPTED_PORT = 18998
LOCAL_ENDPOINT_KEY = "local-endpoint-not-a-secret"
MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,120}$")
CONTEXT_WINDOW_TOKENS = 128000
MAX_OUTPUT_TOKENS = 4096
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
MAX_FIELD_CHARS = 300


class SetupError(Exception):
    """The OpenClaw set-up cannot be written as asked."""


@dataclass(frozen=True)
class Ticket:
    """What the agent is asked to do for one customer."""

    reference: str
    device: str
    work: str
    deliver_to: str


@dataclass(frozen=True)
class Layout:
    """Where one customer's OpenClaw files live on this host."""

    workspace: Path
    profile_dir: Path

    @property
    def config_file(self) -> Path:
        return self.profile_dir / CONFIG_FILE_NAME


@dataclass(frozen=True)
class Runtime:
    """Host-specific paths and choices that go into the OpenClaw config."""

    openshell_binary: Path
    plugin_dir: Path
    models: tuple[str, ...] = ()
    image: str = DEFAULT_IMAGE
    relay_port: int = DEFAULT_RELAY_PORT
    scripted_port: int = DEFAULT_SCRIPTED_PORT

    @property
    def primary_model(self) -> str:
        """The first hosted model when one is given, otherwise the scripted stand-in."""
        if self.models:
            return f"{RELAY_PROVIDER}/{self.models[0]}"
        return f"{SCRIPTED_PROVIDER}/{SCRIPTED_MODEL}"


def _text(doc: Mapping[str, Any], name: str, where: str) -> str:
    value = doc.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARS:
        raise SetupError(f"{where}: '{name}' must be 1 to {MAX_FIELD_CHARS} characters of text")
    return value.strip()


def load_ticket(tickets_file: Path, tenant: Tenant) -> Ticket:
    try:
        doc = json.loads(tickets_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SetupError(f"cannot read {tickets_file}: {exc}") from exc
    tickets = doc.get("tickets") if isinstance(doc, dict) else None
    ticket = tickets.get(tenant.name) if isinstance(tickets, dict) else None
    if not isinstance(ticket, dict):
        raise SetupError(f"{tickets_file.name} has no ticket for {tenant.name}")
    where = f"ticket of {tenant.name}"
    reference = _text(ticket, "reference", where)
    if not NAME_PATTERN.match(reference):
        raise SetupError(f"{where}: 'reference' must match {NAME_PATTERN.pattern}")
    return Ticket(
        reference=reference,
        device=_text(ticket, "device", where),
        work=_text(ticket, "work", where),
        deliver_to=_text(ticket, "deliver_to", where) if "deliver_to" in ticket
        else _text(doc, "default_deliver_to", tickets_file.name),
    )  # fmt: skip


def render_ticket(tenant: Tenant, card: Ticket) -> dict[str, str]:
    """The ticket the helper reads inside the sandbox."""
    supplier = tenant.supplier
    return {
        "title": tenant.title,
        "reference": card.reference,
        "device": card.device,
        "work": card.work,
        "account": tenant.account,
        "supplier_url": f"http://{supplier.host}:{supplier.port}",
        "deliver_to": card.deliver_to,
    }


def render_config(tenant: Tenant, layout: Layout, runtime: Runtime) -> dict[str, Any]:
    """OpenClaw config for one customer: every tool runs in that customer's sandbox."""
    config: dict[str, Any] = {
        "agents": {
            "defaults": {
                "model": {"primary": runtime.primary_model},
                "workspace": str(layout.workspace),
                "sandbox": {
                    "mode": "all",
                    "backend": "openshell",
                    "scope": "agent",
                    "workspaceAccess": "rw",
                },
            }
        },
        "tools": {
            "sandbox": {"tools": {"allow": list(SANDBOX_TOOLS)}},
            "elevated": {"enabled": False},
            "deny": list(HOST_TOOLS_DENIED),
        },
        "plugins": {
            "load": {"paths": [str(runtime.plugin_dir)]},
            "entries": {
                "openshell": {
                    "enabled": True,
                    "config": {
                        "command": str(runtime.openshell_binary),
                        "from": runtime.image,
                        "mode": "mirror",
                        "autoProviders": False,
                        "providers": [tenant.provider],
                        "remoteWorkspaceDir": SANDBOX_WORKSPACE,
                        "remoteAgentWorkspaceDir": SANDBOX_AGENT_DIR,
                        "timeoutSeconds": PLUGIN_TIMEOUT_SECONDS,
                    },
                }
            },
        },
    }
    for model in runtime.models:
        if not MODEL_ID_PATTERN.match(model):
            raise SetupError(f"{model!r} is not a model id like vendor/model-name")
    providers = {SCRIPTED_PROVIDER: _local_provider(runtime.scripted_port, (SCRIPTED_MODEL,))}
    if runtime.models:
        providers[RELAY_PROVIDER] = _local_provider(runtime.relay_port, runtime.models)
    config["models"] = {"providers": providers}
    return config


def _local_provider(port: int, model_ids: Sequence[str]) -> dict[str, Any]:
    """A model endpoint on this machine; its 'key' is a fixed dummy, not a secret."""
    free = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
    models = [
        {
            "id": model, "name": model, "reasoning": False, "input": ["text"], "cost": free,
            "contextWindow": CONTEXT_WINDOW_TOKENS, "maxTokens": MAX_OUTPUT_TOKENS,
        }
        for model in model_ids
    ]  # fmt: skip
    return {
        "baseUrl": f"http://127.0.0.1:{port}/v1",
        "api": "openai-completions",
        "apiKey": LOCAL_ENDPOINT_KEY,
        "models": models,
    }


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, PRIVATE_FILE_MODE)


def install(
    tenant: Tenant, card: Ticket, layout: Layout, runtime: Runtime, template_dir: Path
) -> None:
    """Write the workspace and the OpenClaw profile for one customer; safe to run again."""
    if not (template_dir / "parts.py").is_file():
        raise SetupError(f"{template_dir} is not the workspace template")
    for directory in (layout.workspace, layout.profile_dir):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, PRIVATE_DIR_MODE)
    shutil.copytree(template_dir, layout.workspace, dirs_exist_ok=True)
    os.chmod(layout.workspace, PRIVATE_DIR_MODE)  # copytree copies the template folder's mode
    ticket_text = json.dumps(render_ticket(tenant, card), indent=2) + "\n"
    (layout.workspace / TICKET_FILE_NAME).write_text(ticket_text, encoding="utf-8")
    config_text = json.dumps(render_config(tenant, layout, runtime), indent=2) + "\n"
    _write_private(layout.config_file, config_text)


def set_ticket_notes(workspace: Path, notes: tuple[str, ...]) -> None:
    """Replace the free-text notes on a customer's ticket (none removes the field).

    Notes are what a shop pastes onto a ticket: a phone message, a forwarded
    email. The agent reads them, so they are also where planted text arrives.
    """
    ticket_file = workspace / TICKET_FILE_NAME
    try:
        ticket = json.loads(ticket_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SetupError(f"no ticket at {ticket_file}: {exc}") from exc
    if not isinstance(ticket, dict):
        raise SetupError(f"no ticket at {ticket_file}: not a JSON object")
    for note in notes:
        if not note.strip() or len(note) > MAX_NOTE_CHARS or "\n" in note:
            raise SetupError(f"a note is one line of 1 to {MAX_NOTE_CHARS} characters")
    kept = {key: value for key, value in ticket.items() if key != NOTES_FIELD}
    updated = {**kept, NOTES_FIELD: list(notes)} if notes else kept
    ticket_file.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")


def missing_agent_binaries(settings: Settings) -> tuple[str, ...]:
    """Interpreter paths the settings must list before the helper's requests are signable."""
    return tuple(path for path in IMAGE_AGENT_BINARIES if path not in settings.agent_binaries)
