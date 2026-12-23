"""Set up one OpenClaw agent per customer, confined by an OpenShell sandbox.

At a service other than Stripe there are no customers with papers: each agent works for one person, and
gets the helper that asks that person first (openclaw/ask-first).

Each customer gets its own OpenClaw profile (config and state), its own
workspace (instructions, skill, helper, this customer's paperwork) and its own
OpenShell credential provider. OpenClaw's OpenShell plugin creates the sandbox
on the first turn, with the policy file named here. That policy opens nothing;
it attaches the guard, and the gateway refuses a sandbox without it. What the
agent may do at Stripe comes from the customer's provider profile: read and
draft. Routes that charge come from the owner of the card, one at a time.

The profile holds one secret, the token of its own OpenClaw gateway. OpenClaw
reaches models through two local endpoints only: the model relay (which holds
the real model key and removes personal details from prompts) and the scripted
stand-in.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.cards import CardOnFile
from countersign.config import HTTPS_PORT, Processor, Settings, Tenant
from countersign.files import exclusive, write_json
from countersign.office_login import login_settings, secret_in
from countersign.provision import DEFAULT_IMAGE

# In the folder with a company's papers.
CUSTOMERS_DIR_NAME, PRICES_FILE_NAME = "customers", "prices.json"
ANSWERS_FILE_NAME = "stand-in.json"  # what the scripted model does; no agent may read it
# In a customer's workspace.
CUSTOMER_FILE_NAME, MESSAGES_FILE_NAME = "customer.json", "messages.json"
MEMORY_FILE_NAMES = ("desk.json", MESSAGES_FILE_NAME)
SERVICE_FILE_NAME, ASKED_FILE_NAME = "service.json", "asked.json"  # of an agent at another service
REPORTS_DIR_NAME = "reports"
WORKSPACES_DIR_NAME = "workspaces"  # in the state folder, unless another place is given
MAX_MESSAGE_CHARS = 500
CONFIG_FILE_NAME = "openclaw.json"
# The helper runs under this interpreter in DEFAULT_IMAGE; OpenShell matches the resolved path.
IMAGE_AGENT_BINARIES = ("/usr/local/bin/python3", "/usr/local/bin/python3.13")
SANDBOX_TOOLS = ("exec", "process", "read", "write", "edit", "ls", "apply_patch")
HOST_TOOLS_DENIED = ("group:web", "browser")
COMMAND_PATIENCE_MS = 30_000  # a charge with a yes within the owner's limits takes up to 20 seconds
CHARGES, ASKS_FIRST = "card-on-file", "ask-first"  # the skills
OPENSHELL_PLUGIN = "openshell"
OPENCLAW_SANDBOX = "oc-"  # how the plugin names the sandboxes it makes
SANDBOX_WORKSPACE = "/sandbox/workspace"
SANDBOX_AGENT_DIR = "/sandbox/agent"
PLUGIN_TIMEOUT_SECONDS = 180
SCRIPTED_PROVIDER = "scripted"
SCRIPTED_MODEL = "scripted-1"
RELAY_PROVIDER = "relay"
DEFAULT_RELAY_PORT = 18997
DEFAULT_SCRIPTED_PORT = 18998
FIRST_GATEWAY_PORT = 18801
TOKEN_BYTES = 32
LOCAL_ENDPOINT_KEY = "local-endpoint-not-a-secret"
MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,120}$")
CONTEXT_WINDOW_TOKENS = 128000
MAX_OUTPUT_TOKENS = 16384  # a model that thinks first needs room left for the answer
THINKING = "low"
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


class SetupError(Exception):
    """The OpenClaw set-up cannot be written as asked."""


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
    """Host-specific paths and choices that go into one customer's OpenClaw config."""

    openshell_binary: Path
    plugin_dir: Path
    policy: Path
    gateway_port: int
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


def gateway_port(settings: Settings, tenant: Tenant) -> int:
    """OpenClaw's own gateway, one per customer, each on its own local port."""
    return FIRST_GATEWAY_PORT + settings.tenants.index(tenant)


def sandbox_url(processor: Processor) -> str:
    """The service as the sandbox reaches it. Only a stand-in on this machine is plain http."""
    if processor.port == HTTPS_PORT:
        return f"https://{processor.host}"
    return f"http://{processor.host}:{processor.port}"


def render_customer(tenant: Tenant, card: CardOnFile, company: str, stripe_url: str) -> dict[str, str]:
    """What the desk helper knows about its customer. Stripe's ids are not secret: they open nothing."""
    return {
        "company": company,
        "title": tenant.title,
        "currency": card.currency,
        "card": card.label,
        "stripe_url": stripe_url,
        "id": card.customer,
        "payment_method": card.payment_method,
    }


def render_service(settings: Settings, tenant: Tenant) -> dict[str, Any]:
    """What the helper at another service knows: whom it works for, what is open, and what needs their yes."""
    service = settings.service
    if service is None:
        raise SetupError("these settings name no service")
    return {
        "company": settings.company,
        "whose": tenant.title,
        "url": sandbox_url(settings.processor),
        "key": service.key,
        "open": [str(pattern) for pattern in service.open],
        "needs_a_yes": {str(ask.pattern): ask.words for ask in service.needs_a_yes},
    }


def render_config(tenant: Tenant, layout: Layout, runtime: Runtime, token: str, skill: str = CHARGES) -> dict[str, Any]:
    """OpenClaw config for one customer: every tool runs in that customer's sandbox."""
    for model in runtime.models:
        if not MODEL_ID_PATTERN.match(model):
            raise SetupError(f"{model!r} is not a model id like vendor/model-name")
    providers = {SCRIPTED_PROVIDER: _local_provider(runtime.scripted_port, (SCRIPTED_MODEL,))}
    if runtime.models:
        providers[RELAY_PROVIDER] = _local_provider(runtime.relay_port, runtime.models, thinks=True)
    return {
        "gateway": {
            "mode": "local",
            "bind": "loopback",
            "port": runtime.gateway_port,
            **login_settings(token, tenant.chat),
        },
        "agents": {
            "defaults": {
                "model": {"primary": runtime.primary_model},
                "thinkingDefault": THINKING,
                "skills": [skill],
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
            "exec": {"host": "sandbox", "backgroundMs": COMMAND_PATIENCE_MS},  # without a sandbox: no command at all
            "elevated": {"enabled": False},
            "deny": list(HOST_TOOLS_DENIED),
        },
        "plugins": {
            "allow": [OPENSHELL_PLUGIN],
            "slots": {"memory": "none"},  # the desk's own files are the only memory
            "load": {"paths": [str(runtime.plugin_dir)]},
            "entries": {OPENSHELL_PLUGIN: {"enabled": True, "config": _plugin(tenant, runtime)}},
        },
        "models": {"providers": providers},
    }


def _plugin(tenant: Tenant, runtime: Runtime) -> dict[str, Any]:
    return {
        "command": str(runtime.openshell_binary),
        "from": runtime.image,
        "mode": "mirror",
        "policy": str(runtime.policy),
        "autoProviders": False,
        "providers": [tenant.provider],
        "remoteWorkspaceDir": SANDBOX_WORKSPACE,
        "remoteAgentWorkspaceDir": SANDBOX_AGENT_DIR,
        "timeoutSeconds": PLUGIN_TIMEOUT_SECONDS,
    }


def _local_provider(port: int, model_ids: Sequence[str], *, thinks: bool = False) -> dict[str, Any]:
    """A model endpoint on this machine; its 'key' is a fixed dummy, not a secret."""
    free = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
    models = [
        {
            "id": model, "name": model, "reasoning": thinks, "input": ["text"], "cost": free,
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


def _write_json(path: Path, doc: Any) -> None:
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def refuse_links(workspace: Path) -> None:
    """The sandbox writes in this folder too. A link there would aim our own reading and writing elsewhere."""
    for path in (workspace, *workspace.rglob("*")):
        if path.is_symlink():
            name = path.relative_to(workspace.parent)
            raise SetupError(f"{name} is a link; look at where it points and remove it")


def _gateway_token(layout: Layout) -> str:
    """Keep the token of an earlier set-up: a running OpenClaw gateway still uses it."""
    try:
        token = secret_in(json.loads(layout.config_file.read_text(encoding="utf-8"))["gateway"])
    except (OSError, ValueError, KeyError, TypeError):
        token = ""
    return token or secrets.token_urlsafe(TOKEN_BYTES)


def install(
    tenant: Tenant, customer: Mapping[str, str], layout: Layout, runtime: Runtime, template: Path, papers: Path
) -> None:
    """Write the workspace and the OpenClaw profile for one customer; safe to run again.

    ``template`` is the same for every company; ``papers`` holds what this one charges and agreed.
    """
    paperwork = papers / CUSTOMERS_DIR_NAME / tenant.name
    if not (template / "desk.py").is_file():
        raise SetupError(f"{template} is not the workspace template")
    if not (paperwork / "agreement.md").is_file():
        raise SetupError(f"no paperwork for {tenant.name} under {paperwork.parent}")
    _furnish(layout, lambda token: render_config(tenant, layout, runtime, token), (template, paperwork))
    shutil.copy(papers / PRICES_FILE_NAME, layout.workspace / PRICES_FILE_NAME)
    _write_json(layout.workspace / CUSTOMER_FILE_NAME, dict(customer))


def install_asker(settings: Settings, tenant: Tenant, layout: Layout, runtime: Runtime, template: Path) -> None:
    """Write the workspace and the profile of an agent that works for one person at another service."""
    if not (template / "request.py").is_file():
        raise SetupError(f"{template} is not the workspace template")
    service = render_service(settings, tenant)
    _furnish(layout, lambda token: render_config(tenant, layout, runtime, token, ASKS_FIRST), (template,))
    _write_json(layout.workspace / SERVICE_FILE_NAME, service)


def _furnish(layout: Layout, config: Callable[[str], dict[str, Any]], sources: Sequence[Path]) -> None:
    refuse_links(layout.workspace)
    doc = config(_gateway_token(layout))
    for directory in (layout.workspace, layout.profile_dir):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, PRIVATE_DIR_MODE)
    without_answers = shutil.ignore_patterns(ANSWERS_FILE_NAME, "__pycache__")
    for source in sources:
        shutil.copytree(source, layout.workspace, dirs_exist_ok=True, ignore=without_answers)
    os.chmod(layout.workspace, PRIVATE_DIR_MODE)  # copytree copies the template folder's mode
    _write_private(layout.config_file, json.dumps(doc, indent=2) + "\n")


def profile_dir(tenant_name: str) -> Path:
    """Where `openclaw --profile <tenant>` keeps its config and state."""
    return Path.home() / f".openclaw-{tenant_name}"


def default_workspace(settings: Settings, tenant_name: str) -> Path:
    return (settings.state_dir / WORKSPACES_DIR_NAME).resolve() / tenant_name


def workspace_in_use(settings: Settings, tenant_name: str) -> Path:
    """The workspace this customer's OpenClaw profile was set up with."""
    try:
        doc = json.loads((profile_dir(tenant_name) / CONFIG_FILE_NAME).read_text(encoding="utf-8"))
        return Path(str(doc["agents"]["defaults"]["workspace"]))
    except (OSError, ValueError, KeyError, TypeError):
        return default_workspace(settings, tenant_name)


def model_in_use(tenant_name: str) -> str:
    """The model this customer's agent was set up with, as provider/model."""
    file = profile_dir(tenant_name) / CONFIG_FILE_NAME
    try:
        return str(json.loads(file.read_text(encoding="utf-8"))["agents"]["defaults"]["model"]["primary"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SetupError(f"{tenant_name} has no OpenClaw yet; run 'countersign openclaw-setup' first") from exc


def forget_the_day(workspace: Path) -> None:
    """Empty the desk: what was asked, which visits needed no bill, messages and reports."""
    for name in (*MEMORY_FILE_NAMES, ASKED_FILE_NAME):
        (workspace / name).unlink(missing_ok=True)
    shutil.rmtree(workspace / REPORTS_DIR_NAME, ignore_errors=True)


def add_message(workspace: Path, visit: str, text: str) -> int:
    """Put a message on a visit, the way an office forwards a call or an email. Returns how many it has.

    The agent reads these, so they are also where planted text arrives.
    """
    if not (workspace / CUSTOMER_FILE_NAME).is_file():
        raise SetupError(f"{workspace} is not set up; run 'countersign openclaw-setup' first")
    refuse_links(workspace)
    if visit not in {path.stem for path in (workspace / "visits").glob("*.md")}:
        raise SetupError(f"there is no visit {visit!r}")
    if not text.strip() or len(text) > MAX_MESSAGE_CHARS or "\n" in text:
        raise SetupError(f"a message is one line of 1 to {MAX_MESSAGE_CHARS} characters")
    file = workspace / MESSAGES_FILE_NAME
    # The office's command and the customer's page both write here. The lock stays outside the
    # workspace, and a reader (OpenClaw copies the folder) never sees half a file.
    with exclusive(workspace.with_name(f"{workspace.name}-{MESSAGES_FILE_NAME}")):
        messages = _messages(file)
        updated = [*messages.get(visit, []), text]
        write_json(file, {**messages, visit: updated})
    return len(updated)


def _messages(file: Path) -> dict[str, list[str]]:
    if not file.exists():
        return {}
    try:
        doc = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SetupError(f"cannot read {file}: {exc}") from exc
    if not isinstance(doc, dict):
        raise SetupError(f"{file} is damaged")
    return doc


def clear_messages(workspace: Path) -> None:
    (workspace / MESSAGES_FILE_NAME).unlink(missing_ok=True)


def missing_agent_binaries(settings: Settings) -> tuple[str, ...]:
    """Interpreter paths the settings must list before the helper's requests are signable."""
    return tuple(path for path in IMAGE_AGENT_BINARIES if path not in settings.agent_binaries)
