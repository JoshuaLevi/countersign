"""Project settings: the paying customers and the supplier they buy from.

A tenant is one paying customer: one supplier account, one OpenShell credential
provider holding that account's key, one set of enrolled payer keys. Which
sandbox belongs to which customer is not configured here: a sandbox belongs to
the customer whose credential provider is attached to it. Nothing in this file
is secret.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.passkeys import site_of
from countersign.signing_base import SignatureError

NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_STATEMENT_TTL_SECONDS = 600
DEFAULT_QUOTE_TTL_SECONDS = 1800
DEFAULT_ROUTE_TTL_SECONDS = 120
DEFAULT_PAYER_PORT = 18991
DEFAULT_SHOP_NAME = "The shop"
MAX_SHOP_NAME = 60


class ConfigError(ValueError):
    """The settings file is missing something or is inconsistent."""


@dataclass(frozen=True)
class SupplierEndpoint:
    """The supplier as the sandbox sees it, plus where this host reaches it."""

    host: str
    port: int
    local_url: str = ""

    def host_side_url(self) -> str:
        return self.local_url or f"http://127.0.0.1:{self.port}"


@dataclass(frozen=True)
class Tenant:
    """One paying customer.

    ``sandbox`` is only the name the scripted demo gives the sandbox it
    creates; enforcement follows the credential provider, not this name.
    """

    name: str
    sandbox: str
    account: str
    title: str
    supplier: SupplierEndpoint

    @property
    def profile(self) -> str:
        """Id of the OpenShell provider profile for this customer's account."""
        return f"parts-supplier-{self.account}"

    @property
    def provider(self) -> str:
        """Name of the OpenShell provider that holds this customer's supplier key."""
        return f"supplier-{self.account}"


@dataclass(frozen=True)
class Settings:
    tenants: tuple[Tenant, ...]
    agent_binaries: tuple[str, ...]
    statement_ttl_seconds: int
    state_dir: Path
    quote_ttl_seconds: int = DEFAULT_QUOTE_TTL_SECONDS
    route_ttl_seconds: int = DEFAULT_ROUTE_TTL_SECONDS
    shop: str = DEFAULT_SHOP_NAME
    payer_port: int = DEFAULT_PAYER_PORT
    payer_origins: tuple[str, ...] = ()

    @property
    def passkey_origins(self) -> tuple[str, ...]:
        """Addresses the customer page is opened at; a passkey only works on one of these."""
        return self.payer_origins or (f"http://localhost:{self.payer_port}",)

    def tenant(self, name: str) -> Tenant | None:
        return next((t for t in self.tenants if t.name == name), None)

    def tenant_for_profile(self, profile: str) -> Tenant | None:
        return next((t for t in self.tenants if t.profile == profile), None)

    @property
    def supplier(self) -> SupplierEndpoint:
        return self.tenants[0].supplier

    @staticmethod
    def from_dict(doc: Any, base_dir: Path) -> Settings:
        if not isinstance(doc, dict):
            raise ConfigError("settings must be a JSON object")
        default_supplier = doc.get("supplier")
        raw_tenants = doc.get("tenants")
        if not isinstance(raw_tenants, list) or not raw_tenants:
            raise ConfigError("settings need at least one tenant")
        tenants = tuple(_tenant(item, default_supplier) for item in raw_tenants)
        for attribute in ("name", "sandbox", "account"):
            values = [getattr(t, attribute) for t in tenants]
            if len(set(values)) != len(values):
                raise ConfigError(f"tenants must have distinct {attribute} values")
        binaries = doc.get("agent_binaries")
        if not isinstance(binaries, list) or not binaries:
            raise ConfigError("settings need a non-empty agent_binaries list")
        if not all(isinstance(b, str) and b.startswith("/") and "*" not in b for b in binaries):
            raise ConfigError("agent_binaries must be absolute paths without wildcards")
        state_dir = Path(str(doc.get("state_dir", "state")))
        if not state_dir.is_absolute():
            state_dir = base_dir / state_dir
        return Settings(
            tenants=tenants,
            agent_binaries=tuple(binaries),
            statement_ttl_seconds=_seconds(doc, "statement_ttl_seconds", DEFAULT_STATEMENT_TTL_SECONDS),
            state_dir=state_dir,
            quote_ttl_seconds=_seconds(doc, "quote_ttl_seconds", DEFAULT_QUOTE_TTL_SECONDS),
            route_ttl_seconds=_seconds(doc, "route_ttl_seconds", DEFAULT_ROUTE_TTL_SECONDS),
            shop=_shop(doc.get("shop", DEFAULT_SHOP_NAME)),
            payer_port=_port(doc.get("payer_port", DEFAULT_PAYER_PORT), "payer_port"),
            payer_origins=_origins(doc.get("payer_origins", [])),
        )

    @staticmethod
    def load(path: Path) -> Settings:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read settings {path}: {exc}") from exc
        return Settings.from_dict(doc, path.resolve().parent)


def _shop(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_SHOP_NAME:
        raise ConfigError(f"shop must be a name of at most {MAX_SHOP_NAME} characters")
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


def _supplier(doc: Any) -> SupplierEndpoint:
    if not isinstance(doc, dict):
        raise ConfigError("supplier must be an object with host and port")
    host, port = doc.get("host"), doc.get("port")
    if not isinstance(host, str) or not host or "*" in host:
        raise ConfigError("supplier.host must be an exact host name")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError("supplier.port must be a port number")
    local_url = doc.get("local_url", "")
    if not isinstance(local_url, str) or (local_url and not local_url.startswith("http")):
        raise ConfigError("supplier.local_url must be an http(s) URL")
    return SupplierEndpoint(host, port, local_url.rstrip("/"))


def _tenant(doc: Any, default_supplier: Any) -> Tenant:
    if not isinstance(doc, dict):
        raise ConfigError("each tenant must be an object")
    for name in ("name", "sandbox", "account"):
        value = doc.get(name)
        if not isinstance(value, str) or not NAME_PATTERN.match(value):
            raise ConfigError(f"tenant.{name} must match {NAME_PATTERN.pattern}")
    title = doc.get("title", doc["name"])
    if not isinstance(title, str) or not title:
        raise ConfigError("tenant.title must be a non-empty string")
    supplier = _supplier(doc.get("supplier", default_supplier))
    return Tenant(doc["name"], doc["sandbox"], doc["account"], title, supplier)
