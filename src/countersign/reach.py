"""Does a rule, a policy or a provider profile reach Stripe?

The operator decides about every other destination. Only what could carry a
request to Stripe, or could borrow a customer's key, is judged by this project,
and whatever cannot be read here counts as reaching it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Any

from countersign.config import Settings
from countersign.routes import normalize, snake_case

RULE_SECTIONS = ("network_policies", "provider_credential_rules")
HARMLESS_SECTIONS = ("version", "filesystem", "landlock", "process", "network_middlewares")
KNOWN_SECTIONS = frozenset({*RULE_SECTIONS, *HARMLESS_SECTIONS, "endpoint_settings"})
# A name, or a pattern with stars. Braces, brackets and letters that only look alike are not judged.
HOST_PATTERN = re.compile(r"[a-z0-9._*-]+")


def section(policy: Mapping[str, Any], name: str) -> list[Any]:
    """What a policy holds under this name, in the gateway's camelCase or the API's snake_case.

    Only the policy's own field names are folded. Rule names are free text: folding
    those would let the rules "aB" and "a_b" hide one another.
    """
    return [value for key, value in policy.items() if snake_case(key) == name]


def own_fields(message: Any) -> dict[str, Any]:
    """A message's own field names in one spelling; the values stay as they were sent."""
    if not isinstance(message, Mapping):
        return {}
    fields = {snake_case(key): value for key, value in message.items()}
    if len(fields) != len(message):
        raise ValueError("a field appears twice, in two spellings")
    return fields


def _borrows_a_key(endpoint: Mapping[str, Any], settings: Settings) -> bool:
    binding = endpoint.get("credential_binding")
    provider = binding.get("provider") if isinstance(binding, Mapping) else None
    return provider in {tenant.provider for tenant in settings.tenants}


def endpoint_reaches(endpoint: Any, settings: Settings) -> bool:
    if not isinstance(endpoint, Mapping):
        return True
    doc = normalize(endpoint)
    if _borrows_a_key(doc, settings):
        return True
    ports = doc.get("ports") or [doc.get("port")]
    if ports != [None] and settings.processor.port not in ports:
        return False
    pattern = str(doc.get("host") or "").strip().rstrip(".").lower()
    if not HOST_PATTERN.fullmatch(pattern):
        return True  # any host whose address is allowed, or a pattern this project does not know
    return fnmatchcase(settings.processor.host, pattern.replace("**", "*"))


def rule_reaches(rule: Any, settings: Settings) -> bool:
    endpoints = rule.get("endpoints") or [] if isinstance(rule, Mapping) else None
    if not isinstance(endpoints, list):
        return True
    return any(endpoint_reaches(endpoint, settings) for endpoint in endpoints)


def policy_reaches(policy: Any, settings: Settings) -> bool:
    """A Cedar policy cannot be judged rule by rule, so it counts as reaching Stripe."""
    if not isinstance(policy, Mapping) or not {snake_case(key) for key in policy} <= KNOWN_SECTIONS:
        return True
    groups = [group for name in RULE_SECTIONS for group in section(policy, name)]
    if not all(isinstance(group, Mapping) for group in groups):
        return True
    rules = [rule for group in groups for rule in group.values()]
    extra = [{"endpoints": endpoints} for endpoints in section(policy, "endpoint_settings")]
    return any(rule_reaches(rule, settings) for rule in (*rules, *extra))
