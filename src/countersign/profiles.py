"""The provider profile of a customer: where the Stripe key, or that of another service, may go.

OpenShell puts the real key into requests to the endpoints of the provider's
profile. Adding one endpoint to it is therefore enough to receive the key, so
the gateway accepts exactly one version of each customer's profile: this one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from countersign.config import Settings, Tenant
from countersign.reach import rule_reaches
from countersign.routes import ENFORCE_VALUES, PAYMENTS_PATH, REST_PROTOCOL, normalize

STRIPE_KEY_ENV = "STRIPE_API_KEY"
CATEGORY = "other"
CATEGORY_PREFIX = "PROVIDER_PROFILE_CATEGORY_"
# Draft a charge, list the customer's charges, read one. The guard checks each request.
OPEN_ROUTES = (("POST", PAYMENTS_PATH), ("GET", PAYMENTS_PATH), ("GET", f"{PAYMENTS_PATH}/*"))


def credential_env(settings: Settings) -> str:
    """Where a sandbox finds its placeholder for the key."""
    return settings.service.key if settings.service else STRIPE_KEY_ENV


def _open_routes(settings: Settings) -> tuple[tuple[str, str], ...]:
    """What an agent does without asking anybody."""
    if settings.service is None:
        return OPEN_ROUTES
    return tuple((pattern.method, pattern.path) for pattern in settings.service.open)


def render_profile(settings: Settings, tenant: Tenant) -> dict[str, Any]:
    """The profile file for ``openshell profile import``."""
    what = f"Signed requests to {settings.place}" if settings.service else "Card on file"
    return {
        "id": tenant.profile,
        "display_name": f"{what}: {tenant.title}",
        "category": CATEGORY,
        "credentials": [
            {
                "name": "api_key",
                "env_vars": [credential_env(settings)],
                "required": True,
                "auth_style": "bearer",
                "header_name": "authorization",
            }
        ],
        "endpoints": [
            {
                "host": settings.processor.host,
                "port": settings.processor.port,
                "protocol": REST_PROTOCOL,
                "enforcement": "enforce",
                "rules": [{"allow": {"method": m, "path": p}} for m, p in _open_routes(settings)],
            }
        ],
        "binaries": list(settings.agent_binaries),
    }


def _endpoint(raw: Any) -> Any:
    if not isinstance(raw, Mapping) or raw.get("enforcement") not in ENFORCE_VALUES:
        return raw
    return {**raw, "enforcement": "enforce"}


def _comparable(profile: Mapping[str, Any]) -> dict[str, Any]:
    """One spelling for the CLI's file format and the gateway's own."""
    doc = {key: value for key, value in normalize(profile).items() if key != "resource_version"}
    category = str(doc.get("category", "")).removeprefix(CATEGORY_PREFIX).lower()
    endpoints, binaries = doc.get("endpoints"), doc.get("binaries")
    return {
        **doc,
        "category": category,
        "endpoints": [_endpoint(e) for e in endpoints] if isinstance(endpoints, list) else endpoints,
        "binaries": [{"path": b} if isinstance(b, str) else b for b in binaries]
        if isinstance(binaries, list)
        else binaries,
    }


def profile_problem(profile: Any, settings: Settings) -> str:
    """Why this profile may not be stored; empty when it may."""
    profile_id = profile.get("id") if isinstance(profile, Mapping) else None
    if not isinstance(profile_id, str) or not profile_id:
        return "a provider profile without a readable id is refused"
    tenant = settings.tenant_for_profile(profile_id)
    if tenant is None:
        if rule_reaches({"endpoints": profile.get("endpoints") or []}, settings):
            return f"profile {profile_id} reaches {settings.place} but is not a customer's registered profile"
        return ""
    if _comparable(profile) == _comparable(render_profile(settings, tenant)):
        return ""
    return (
        f"profile {profile_id} decides where the {settings.place} key for {tenant.title} is sent; "
        "only the registered version is accepted"
    )
