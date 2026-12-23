"""Project settings: the company, its customers, Stripe, and the guard in front of it.

A tenant is one customer with a card on file: one OpenShell credential
provider, one set of enrolled devices, one agent. Which sandbox belongs to
which customer is not configured here: a sandbox belongs to the customer whose
credential provider is attached to it. Nothing in this file is secret, and
Stripe's own ids for a customer and a card are kept apart (see ``cards``).

The settings can name another ``service`` instead of Stripe (see ``service``).
Then a tenant is whoever has to live with what the agent does there.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.passkeys import site_of
from countersign.service import Service, ServiceError
from countersign.signing_base import SignatureError

# These names end up in OpenShell provider and profile names.
NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
CONTACT_PATTERN = re.compile(r"([a-z][a-z0-9-]{0,30}):(\S{1,200})")
HOST_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
DEFAULT_STATEMENT_TTL_SECONDS = 600
DEFAULT_ROUTE_TTL_SECONDS = 120
DEFAULT_PAYER_PORT = 18991
DEFAULT_GUARD_NAME = "charge-guard"
DEFAULT_GUARD_PORT = 18995
DEFAULT_COMPANY_NAME = "The company"
DEFAULT_PAPERS = Path("papers")
MAX_COMPANY_NAME = 60
HTTPS_PORT = 443
STRIPE_NAME, STRIPE_HOST = "Stripe", "api.stripe.com"


class ConfigError(ValueError):
    """The settings file is missing something or is inconsistent."""


@dataclass(frozen=True)
class Processor:
    """Stripe, or another service, as a sandbox sees it, plus where this host reaches it."""

    host: str
    port: int
    local_url: str = ""

    def host_side_url(self) -> str:
        if self.local_url:
            return self.local_url
        return f"https://{self.host}" + ("" if self.port == HTTPS_PORT else f":{self.port}")


@dataclass(frozen=True)
class Guard:
    """The service every request to Stripe passes; the gateway knows it by this name."""

    name: str = DEFAULT_GUARD_NAME
    port: int = DEFAULT_GUARD_PORT


@dataclass(frozen=True)
class Contact:
    """Where OpenClaw reaches somebody: a channel, and who that is there."""

    channel: str
    target: str


@dataclass(frozen=True)
class Tenant:
    """One customer with a card on file.

    ``sandbox`` is only the name the scripted demo gives the sandbox it
    creates; enforcement follows the credential provider, not this name.
    """

    name: str
    sandbox: str
    title: str
    tell: Contact | None = None  # who hears it when a bill waits; nobody unless the settings say so
    chat: str = ""  # where the company's sign-in shows the agent's chat to the office
    service: str = ""  # the name of the service, when it isn't Stripe

    @property
    def profile(self) -> str:
        """Id of the OpenShell provider profile for this customer."""
        return f"signed-{self.service}-{self.name}" if self.service else f"card-on-file-{self.name}"

    @property
    def provider(self) -> str:
        """Name of the OpenShell provider that holds the key used for this customer."""
        return f"{self.service or 'stripe'}-{self.name}"


@dataclass(frozen=True)
class Settings:
    tenants: tuple[Tenant, ...]
    processor: Processor
    agent_binaries: tuple[str, ...]
    state_dir: Path
    guard: Guard = Guard()
    statement_ttl_seconds: int = DEFAULT_STATEMENT_TTL_SECONDS
    route_ttl_seconds: int = DEFAULT_ROUTE_TTL_SECONDS
    company: str = DEFAULT_COMPANY_NAME
    papers: Path = DEFAULT_PAPERS  # the company's price list, and per customer the agreement and the notes
    payer_port: int = DEFAULT_PAYER_PORT
    payer_origins: tuple[str, ...] = ()
    service: Service | None = None  # what the agent works at, when it isn't Stripe

    @property
    def place(self) -> str:
        """What the key opens, as a person would call it."""
        return self.service.host if self.service else STRIPE_NAME

    @property
    def passkey_origins(self) -> tuple[str, ...]:
        """Addresses the customer page is opened at; a passkey only works on one of these."""
        return self.payer_origins or (f"http://localhost:{self.payer_port}",)

    def tenant(self, name: str) -> Tenant | None:
        return next((t for t in self.tenants if t.name == name), None)

    def tenant_for_profile(self, profile: str) -> Tenant | None:
        return next((t for t in self.tenants if t.profile == profile), None)

    @staticmethod
    def from_dict(doc: Any, base_dir: Path) -> Settings:
        if not isinstance(doc, dict):
            raise ConfigError("settings must be a JSON object")
        service = _service(doc)
        return Settings(
            tenants=_tenants(doc.get("tenants"), service.name if service else ""),
            processor=_place_of(service) if service else _processor(doc.get("processor")),
            agent_binaries=_binaries(doc.get("agent_binaries")),
            state_dir=_folder(doc.get("state_dir", "state"), "state_dir", base_dir),
            guard=_guard(doc.get("guard", {})),
            statement_ttl_seconds=_seconds(doc, "statement_ttl_seconds", DEFAULT_STATEMENT_TTL_SECONDS),
            route_ttl_seconds=_seconds(doc, "route_ttl_seconds", DEFAULT_ROUTE_TTL_SECONDS),
            company=_company(doc.get("company", DEFAULT_COMPANY_NAME)),
            papers=_folder(doc.get("papers", str(DEFAULT_PAPERS)), "papers", base_dir),
            payer_port=_port(doc.get("payer_port", DEFAULT_PAYER_PORT), "payer_port"),
            payer_origins=_origins(doc.get("payer_origins", [])),
            service=service,
        )

    @staticmethod
    def load(path: Path) -> Settings:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read settings {path}: {exc}") from exc
        return Settings.from_dict(doc, path.resolve().parent)


def _folder(value: Any, name: str, base_dir: Path) -> Path:
    """A folder next to the settings file, or anywhere when the path is absolute."""
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{name} must be the path of a folder")
    return base_dir / value


def _company(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_COMPANY_NAME:
        raise ConfigError(f"company must be a name of at most {MAX_COMPANY_NAME} characters")
    return value.strip()


def _origins(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError("payer_origins must be a list of page addresses")
    for origin in value:
        try:
            site_of(origin)
        except SignatureError as exc:
            raise ConfigError(f"payer_origins: {origin!r} cannot hold passkeys: {exc}") from exc
    return tuple(value)


def _port(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ConfigError(f"{name} must be a port number")
    return value


def _seconds(doc: dict[str, Any], name: str, default: int) -> int:
    value = doc.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return value


def _binaries(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("settings need a non-empty agent_binaries list")
    if not all(isinstance(b, str) and b.startswith("/") and "*" not in b for b in value):
        raise ConfigError("agent_binaries must be absolute paths without wildcards")
    return tuple(value)


def _processor(doc: Any) -> Processor:
    if not isinstance(doc, dict):
        raise ConfigError("processor must be an object with host and port")
    return _address("processor", doc.get("host"), doc.get("port"), doc.get("local_url", ""))


def _address(name: str, host: Any, port: Any, local_url: Any) -> Processor:
    if not isinstance(host, str) or not HOST_PATTERN.fullmatch(host):
        raise ConfigError(f"{name}.host must be an exact host name in lower case")
    if not isinstance(local_url, str) or (local_url and not local_url.startswith("http")):
        raise ConfigError(f"{name}.local_url must be an http(s) URL")
    return Processor(host, _port(port, f"{name}.port"), local_url.rstrip("/"))


def _place_of(service: Service) -> Processor:
    place = _address("service", service.host, service.port, service.local_url)
    if place.port != HTTPS_PORT and not place.local_url:
        raise ConfigError(f"service.port must be {HTTPS_PORT}: on another port the key would travel in the open")
    return place


def _service(doc: dict[str, Any]) -> Service | None:
    if "service" not in doc:
        return None
    if "processor" in doc:
        raise ConfigError("settings name either a processor or a service, not both")
    try:
        service = Service.from_dict(doc["service"])
    except ServiceError as exc:
        raise ConfigError(str(exc)) from exc
    if service.host == STRIPE_HOST:
        raise ConfigError("name Stripe as the processor: a charge needs more checks than its address")
    return service


def _guard(doc: Any) -> Guard:
    if not isinstance(doc, dict):
        raise ConfigError("guard must be an object")
    name = doc.get("name", DEFAULT_GUARD_NAME)
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise ConfigError(f"guard.name must match {NAME_PATTERN.pattern}")
    return Guard(name, _port(doc.get("port", DEFAULT_GUARD_PORT), "guard.port"))


def _contact(value: Any) -> Contact | None:
    if value is None:
        return None
    found = CONTACT_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        raise ConfigError("tenant.tell must name a channel of OpenClaw and somebody there, like telegram:123456789")
    return Contact(*found.groups())


def _chat(value: Any) -> str:
    """An address as a browser writes it: the only one that OpenClaw takes the office's chat from."""
    if value is None:
        return ""
    try:
        exact = HOST_PATTERN.fullmatch(site_of(value))
    except SignatureError:
        exact = None
    if exact is None:
        raise ConfigError("tenant.chat must be an address without a path, like https://desk.example")
    return str(value)


def _tenant(doc: Any, service: str) -> Tenant:
    if not isinstance(doc, dict):
        raise ConfigError("each tenant must be an object")
    for name in ("name", "sandbox"):
        value = doc.get(name)
        if not isinstance(value, str) or not NAME_PATTERN.fullmatch(value):
            raise ConfigError(f"tenant.{name} must match {NAME_PATTERN.pattern}")
    title = doc.get("title", doc["name"])
    if not isinstance(title, str) or not title.strip():
        raise ConfigError("tenant.title must be a non-empty string")
    return Tenant(
        doc["name"], doc["sandbox"], title.strip(), _contact(doc.get("tell")), _chat(doc.get("chat")), service
    )  # fmt: skip


def _tenants(raw: Any, service: str) -> tuple[Tenant, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("settings need at least one tenant")
    tenants = tuple(_tenant(item, service) for item in raw)
    for attribute in ("name", "sandbox"):
        values = [getattr(t, attribute) for t in tenants]
        if len(set(values)) != len(values):
            raise ConfigError(f"tenants must have distinct {attribute} values")
    return tenants
