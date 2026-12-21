"""The baseline gate.

Without a payer's signature, a policy may give an agent only harmless access to
the supplier: reading the catalogue, reading its own account, and creating
quotes. This module judges whether a rule, a whole policy or a provider profile
stays inside that baseline. Rules for other hosts are not judged at all: the
operator keeps full control over everything that does not spend the customer's
money.

The check is deliberately conservative. Anything it does not fully understand
on the supplier's host counts as a problem.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Any

from countersign.config import SupplierEndpoint
from countersign.routes import ENFORCE_VALUES, REST_PROTOCOL, normalise

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SHARED_READ_PREFIXES = ("/catalogue/",)
SHARED_READ_PATHS = frozenset({"/health", "/catalogue"})
TLS_SKIP_VALUES = frozenset({"skip", "NETWORK_TLS_MODE_SKIP"})
UNSET_VALUES = frozenset({"", None, "NETWORK_ACCESS_PRESET_UNSPECIFIED"})
ACCESS_PRESET_PREFIX = "NETWORK_ACCESS_PRESET_"
RISKY_FLAGS = (
    "allow_uninspected_credentials",
    "allow_encoded_slash",
    "request_body_credential_rewrite",
    "websocket_credential_rewrite",
)
ALLOW_KEYS = frozenset({"method", "path"})
_ACCOUNT_PATH = re.compile(r"^/accounts/([A-Za-z0-9._-]+)/")
_QUOTES_PATH = re.compile(r"^/accounts/([A-Za-z0-9._-]+)/quotes$")


def _ports(endpoint: Mapping[str, Any]) -> list[int]:
    ports = list(endpoint.get("ports") or [])
    single = endpoint.get("port")
    return ports or ([single] if single else [])


def touches_supplier(endpoint: Mapping[str, Any], supplier: SupplierEndpoint) -> bool:
    """True if this endpoint could carry traffic to the supplier's host and port."""
    endpoint = normalise(endpoint)
    pattern = str(endpoint.get("host", "")).lower()
    target = supplier.host.lower()
    if "*" in pattern or "?" in pattern:
        host_matches = fnmatchcase(target, pattern.replace("**", "*"))
    else:
        host_matches = pattern == target
    ports = _ports(endpoint)
    return host_matches and (not ports or supplier.port in ports)


def _path_account(path: str) -> str | None:
    match = _ACCOUNT_PATH.match(path)
    return match.group(1) if match else None


def _allow_problem(allow: Any, account: str | None) -> tuple[str | None, str | None]:
    """Judge one allow rule; returns (problem, account the rule refers to)."""
    if not isinstance(allow, Mapping) or set(allow) != ALLOW_KEYS:
        return "allow rule must be exactly {method, path}", None
    method, path = str(allow["method"]).upper(), str(allow["path"])
    label = f"{method} {path}"
    if method in SAFE_METHODS:
        if path in SHARED_READ_PATHS or path.startswith(SHARED_READ_PREFIXES):
            return None, None
        used = _path_account(path)
        if used is None or (account is not None and used != account):
            return f"{label} reads outside the catalogue and the customer's own account", used
        return None, used
    quotes = _QUOTES_PATH.match(path) if method == "POST" else None
    if quotes is None or (account is not None and quotes.group(1) != account):
        return f"{label} is more than reading and quoting; it needs the payer's signature", None
    return None, quotes.group(1)


def _preset_name(access: Any) -> str:
    """The preset as the operator typed it: NETWORK_ACCESS_PRESET_READ_WRITE -> read-write."""
    return str(access).removeprefix(ACCESS_PRESET_PREFIX).lower().replace("_", "-")


def endpoint_problems(endpoint: Mapping[str, Any], account: str | None) -> list[str]:
    """Problems of one endpoint that reaches the supplier.

    ``account`` is the customer's supplier account, or ``None`` when judging a
    provider profile that is not tied to one sandbox.
    """
    endpoint = normalise(endpoint)
    problems = []
    if endpoint.get("protocol") != REST_PROTOCOL:
        problems.append("protocol must be rest so every request is inspected")
    if endpoint.get("enforcement") not in ENFORCE_VALUES:
        problems.append("enforcement must be enforce")
    if endpoint.get("tls") in TLS_SKIP_VALUES:
        problems.append("tls must not be skipped")
    if endpoint.get("access") not in UNSET_VALUES:
        problems.append(
            f"access preset '{_preset_name(endpoint.get('access'))}' is not limited to one "
            "customer's quotes and catalogue reads; list explicit rules instead"
        )
    problems += [f"{flag} must not be set" for flag in RISKY_FLAGS if endpoint.get(flag)]
    rules = endpoint.get("rules") or []
    if not rules and endpoint.get("access") in UNSET_VALUES:
        problems.append("endpoint has no rules")
    accounts = set()
    for rule in rules:
        allow = rule.get("allow") if isinstance(rule, Mapping) else None
        problem, used = _allow_problem(allow, account)
        if problem:
            problems.append(problem)
        if used:
            accounts.add(used)
    if account is None and len(accounts) > 1:
        problems.append(f"a profile must stay within one account, found {sorted(accounts)}")
    return problems


def rule_problems(rule: Any, supplier: SupplierEndpoint, account: str | None) -> list[str]:
    """Problems of a network rule; endpoints for other hosts are ignored."""
    rule = normalise(rule) if isinstance(rule, Mapping) else {}
    problems: list[str] = []
    for endpoint in rule.get("endpoints") or []:
        if isinstance(endpoint, Mapping) and touches_supplier(endpoint, supplier):
            problems += endpoint_problems(endpoint, account)
    return problems


def rule_reaches_supplier(rule: Any, supplier: SupplierEndpoint) -> bool:
    """True if any endpoint of the rule could carry traffic to the supplier."""
    endpoints = normalise(rule).get("endpoints") if isinstance(rule, Mapping) else None
    return any(
        isinstance(endpoint, Mapping) and touches_supplier(endpoint, supplier)
        for endpoint in endpoints or []
    )


def policy_problems(policy: Any, supplier: SupplierEndpoint, account: str | None) -> list[str]:
    """Problems of a complete sandbox policy."""
    policy = normalise(policy) if isinstance(policy, Mapping) else {}
    problems: list[str] = []
    for section in ("network_policies", "provider_credential_rules"):
        for name, rule in (policy.get(section) or {}).items():
            problems += [f"{section}.{name}: {p}" for p in rule_problems(rule, supplier, account)]
    extra = {"endpoints": policy.get("endpoint_settings") or []}
    problems += [f"endpoint_settings: {p}" for p in rule_problems(extra, supplier, account)]
    if policy.get("cedar_policy"):
        problems.append("cedar_policy is not accepted on this gateway; it cannot be judged")
    return problems
