"""Shared builders for unit tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from countersign.config import Settings, SupplierEndpoint, Tenant
from countersign.orders import LineItem, Order

SUPPLIER = SupplierEndpoint(host="host.docker.internal", port=18990)
TENANT_A = Tenant(
    name="customer-a",
    sandbox="job-a",
    account="acct-a",
    title="Job 1001 - 2015 Toyota Corolla",
    supplier=SUPPLIER,
)
TENANT_B = Tenant(
    name="customer-b",
    sandbox="job-b",
    account="acct-b",
    title="Job 1002 - 2017 Honda Civic",
    supplier=SUPPLIER,
)
AGENT_BINARIES = ("/usr/bin/bash", "/usr/bin/curl")


def make_settings(state_dir: Path = Path("state")) -> Settings:
    return Settings(
        tenants=(TENANT_A, TENANT_B),
        agent_binaries=AGENT_BINARIES,
        statement_ttl_seconds=600,
        state_dir=state_dir,
    )


def make_order(account: str = "acct-a", quantity: int = 1, **overrides: Any) -> Order:
    items = (
        LineItem("BP-1042", "Front brake pad set, ceramic", quantity, 6450),
        LineItem("BF-0500", "Brake fluid DOT 4, 0.5 l", 2, 1000),
    )
    base: dict[str, Any] = {
        "quote_id": "q_000001",
        "account": account,
        "supplier": "Northside Parts",
        "currency": "USD",
        "items": items,
        "delivery_address": "Harbor Garage, 12 Dock Street",
        "reference": "job-1001",
        "total_minor": quantity * 6450 + 2000,
        "created_at": "2026-12-21T10:00:00Z",
        "expires_at": "2026-12-21T10:30:00Z",
    }
    return Order(**{**base, **overrides})


def order_rule(
    order: Order,
    *,
    host: str = SUPPLIER.host,
    port: int = SUPPLIER.port,
    binaries: tuple[str, ...] = ("/usr/bin/bash",),
    camel_case: bool = False,
) -> dict[str, Any]:
    """A proposal rule as the gateway reports it for one order route."""
    path = f"/accounts/{order.account}/orders/{order.digest()}"
    endpoint: dict[str, Any] = {
        "host": host,
        "port": port,
        "ports": [port],
        "protocol": "rest",
        "enforcement": "NETWORK_ENFORCEMENT_MODE_ENFORCE",
        "rules": [{"allow": {"method": "POST", "path": path}}],
    }
    endpoint["advisorProposed" if camel_case else "advisor_proposed"] = True
    return {
        "name": f"order_{order.digest()[:12]}",
        "endpoints": [endpoint],
        "binaries": [{"path": binary} for binary in binaries],
    }
