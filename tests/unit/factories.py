"""Shared builders for unit tests: two homes, one pool company, one card each."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from countersign.cards import CardOnFile
from countersign.charges import Charge, ChargeItem, items_to_text
from countersign.config import Processor, Settings, Tenant
from countersign.stripe.payments import WAITING, Payment

STRIPE = Processor(host="api.stripe.com", port=443)
TENANT_A = Tenant(name="dock-street-14", sandbox="home-a", title="14 Dock Street")
TENANT_B = Tenant(name="ferry-lane-3", sandbox="home-b", title="3 Ferry Lane")
CARD_A = CardOnFile(TENANT_A.name, "cus_VqvwSEzFAY8la8", "pm_1UpE4zKC9wXdyd0Wa", "Visa ending 4242", "usd")
CARD_B = CardOnFile(TENANT_B.name, "cus_VqvwB2zFAY8la9", "pm_1UpE4zKC9wXdyd0Wb", "Mastercard ending 4444", "usd")
AGENT_BINARIES = ("/usr/bin/bash", "/usr/bin/curl")
PAYMENT_ID = "pi_3UpE56KC9wXdyd0W0wf8hxJH"
OTHER_PAYMENT_ID = "pi_3UpE57KC9wXdyd0W1Tq2zzPa"
ENFORCE = "NETWORK_ENFORCEMENT_MODE_ENFORCE"
IGNITER = (ChargeItem("Hot-surface igniter kit", 18500), ChargeItem("Labor, 2 hours", 20000))
FILTER = (ChargeItem("Filter cartridge", 4800), ChargeItem("O-ring kit", 1600))


def make_settings(state_dir: Path = Path("state"), **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "tenants": (TENANT_A, TENANT_B),
        "processor": STRIPE,
        "agent_binaries": AGENT_BINARIES,
        "state_dir": state_dir,
        "company": "Blue Heron Pools",
    }
    return Settings(**{**base, **overrides})


def make_charge(items: tuple[ChargeItem, ...] = IGNITER, card: CardOnFile = CARD_A, **overrides: Any) -> Charge:
    base: dict[str, Any] = {
        "payment_id": PAYMENT_ID,
        "amount_minor": sum(item.amount_minor for item in items),
        "currency": card.currency,
        "customer": card.customer,
        "payment_method": card.payment_method,
        "card": card.label,
        "visit": "2026-12-18",
        "description": "The heater no longer lit. Igniter replaced and tested.",
        "items": items,
        "created_at": "2026-12-18T16:04:00Z",
    }
    return Charge(**{**base, **overrides})


def make_payment(charge: Charge, status: str = WAITING, **overrides: Any) -> Payment:
    """The payment at Stripe that this charge describes."""
    base: dict[str, Any] = {
        "payment_id": charge.payment_id,
        "status": status,
        "amount_minor": charge.amount_minor,
        "received_minor": 0 if status == WAITING else charge.amount_minor,
        "currency": charge.currency,
        "customer": charge.customer,
        "payment_method": charge.payment_method,
        "description": charge.description,
        "metadata": {"visit": charge.visit, "items": items_to_text(charge.items)},
        "created_at": charge.created_at,
    }
    return Payment(**{**base, **overrides})


def endpoint(method: str, path: str, **overrides: Any) -> dict[str, Any]:
    """An endpoint on Stripe as the gateway reports it."""
    base: dict[str, Any] = {
        "host": STRIPE.host,
        "port": STRIPE.port,
        "protocol": "rest",
        "enforcement": ENFORCE,
        "rules": [{"allow": {"method": method, "path": path}}],
    }
    return {**base, **overrides}


def charge_rule(
    payment_id: str = PAYMENT_ID,
    *,
    binaries: tuple[str, ...] = ("/usr/bin/bash",),
    camel_case: bool = False,
    **overrides: Any,
) -> dict[str, Any]:
    """A proposal rule as the gateway reports it for one charge."""
    marker = "advisorProposed" if camel_case else "advisor_proposed"
    return {
        "name": f"charge_{payment_id[-8:]}",
        "endpoints": [
            {
                **endpoint("POST", f"/v1/payment_intents/{payment_id}/confirm", ports=[STRIPE.port]),
                marker: True,
                **overrides,
            }
        ],
        "binaries": [{"path": binary} for binary in binaries],
    }
