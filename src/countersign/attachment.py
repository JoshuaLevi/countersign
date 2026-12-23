"""The guard must be attached to every sandbox that can use a customer's card.

OpenShell runs the guard only for sandboxes whose policy names it, so the policy
of such a sandbox has to carry this exact section. The comparison is on the
section as written: a key that merely looks right is not the guard's setting.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from countersign.config import Settings, Tenant
from countersign.reach import section

SECTION = "network_middlewares"
PAYER_KEY = "payer"


def attachment_section(settings: Settings, tenant: Tenant) -> dict[str, Any]:
    """The ``network_middlewares`` section for this customer's sandboxes."""
    name = settings.guard.name
    return {
        name: {
            "name": name,
            "middleware": name,
            "config": {PAYER_KEY: tenant.name},
            "endpoints": {"include": [settings.processor.host]},
        }
    }


def attachment_problem(policy: Any, settings: Settings, tenant: Tenant) -> str:
    """Empty when the guard is attached exactly as registered for this customer."""
    found = section(policy, SECTION) if isinstance(policy, Mapping) else []
    if found == [attachment_section(settings, tenant)]:
        return ""
    what = "key" if settings.service else "card"
    return (
        f"a sandbox that can use the {what} of {tenant.title} must have {settings.guard.name} "
        f"attached, for {settings.processor.host} and this customer, with nothing added or left out"
    )
