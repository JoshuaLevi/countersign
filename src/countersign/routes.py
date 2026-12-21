"""The shape gate.

A payer's signature can unlock exactly one kind of OpenShell network rule: one
POST to one order path on the customer's own supplier account, for a known
agent binary. Anything else (wildcards, other hosts, other paths, raw TCP,
skipped TLS, broad access presets) is refused no matter who signed. This is an
allowlist of rule shapes, so new or unknown rule fields are refused too.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from countersign.config import Tenant

ORDER_METHOD = "POST"
REST_PROTOCOL = "rest"
ENFORCE_VALUES = frozenset({"enforce", "NETWORK_ENFORCEMENT_MODE_ENFORCE"})
RULE_KEYS = frozenset({"name", "endpoints", "binaries"})
ENDPOINT_KEYS = frozenset(
    {"host", "port", "ports", "protocol", "enforcement", "rules", "advisor_proposed"}
)
ALLOW_KEYS = frozenset({"method", "path"})
DIGEST_HEX_LENGTH = 64
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


class NotSignable(Exception):
    """The rule is outside what any payer signature can authorise."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = tuple(reasons)


@dataclass(frozen=True)
class RouteGrant:
    """One HTTP route: the entire permission a signature covers."""

    host: str
    port: int
    method: str
    path: str

    @property
    def order_digest(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    def to_dict(self) -> dict[str, Any]:
        return {"host": self.host, "port": self.port, "method": self.method, "path": self.path}

    def summary(self) -> str:
        head, digest = self.path.rsplit("/", 1)
        return f"{self.method} {self.host}:{self.port}{head}/{digest[:12]}..."


def order_path_pattern(account: str) -> re.Pattern[str]:
    return re.compile(
        rf"^/accounts/{re.escape(account)}/orders/[0-9a-f]{{{DIGEST_HEX_LENGTH}}}$"
    )


def normalise(value: Any) -> Any:
    """Snake-case keys and turn integral floats into ints.

    The gateway hands interceptors protobuf Struct JSON (camelCase, every
    number a double); the gateway API returns snake_case with real ints.
    """
    if isinstance(value, Mapping):
        return {_CAMEL_BOUNDARY.sub("_", str(k)).lower(): normalise(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalise(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _endpoint_problems(endpoint: Mapping[str, Any], tenant: Tenant) -> list[str]:
    problems = [
        f"endpoint field '{key}' cannot be signed"
        for key in sorted(set(endpoint) - ENDPOINT_KEYS)
    ]
    supplier = tenant.supplier
    if endpoint.get("host") != supplier.host:
        problems.append(f"host must be exactly {supplier.host}")
    ports = endpoint.get("ports") or [endpoint.get("port")]
    if endpoint.get("port") not in (None, supplier.port) or ports != [supplier.port]:
        problems.append(f"port must be exactly {supplier.port}")
    if endpoint.get("protocol") != REST_PROTOCOL:
        problems.append("protocol must be rest so method and path are inspected")
    if endpoint.get("enforcement") not in ENFORCE_VALUES:
        problems.append("enforcement must be enforce")
    return problems


def _allow_problems(rules: Any, tenant: Tenant) -> tuple[list[str], str]:
    if not isinstance(rules, list) or len(rules) != 1:
        return ["endpoint must carry exactly one allow rule"], ""
    rule = rules[0]
    allow = rule.get("allow") if isinstance(rule, Mapping) else None
    if not isinstance(allow, Mapping) or set(rule) != {"allow"} or set(allow) != ALLOW_KEYS:
        return ["allow rule must be exactly {method, path}"], ""
    problems = []
    if allow["method"] != ORDER_METHOD:
        problems.append(f"method must be {ORDER_METHOD}")
    path = allow["path"]
    if not isinstance(path, str) or not order_path_pattern(tenant.account).match(path):
        problems.append(
            f"path must be /accounts/{tenant.account}/orders/<order digest>, without wildcards"
        )
    return problems, path if isinstance(path, str) else ""


def _binary_problems(binaries: Any, allowed: Sequence[str]) -> list[str]:
    paths = [b.get("path") if isinstance(b, Mapping) else None for b in binaries or []]
    if not paths or any(path not in allowed for path in paths):
        return [f"binaries must be a non-empty subset of {sorted(allowed)}"]
    return []


def order_route_from_rule(rule: Any, tenant: Tenant, agent_binaries: Sequence[str]) -> RouteGrant:
    """Return the single order route a rule grants, or raise ``NotSignable``."""
    if not isinstance(rule, Mapping):
        raise NotSignable(["rule is not an object"])
    doc = normalise(rule)
    problems = [f"rule field '{key}' cannot be signed" for key in sorted(set(doc) - RULE_KEYS)]
    endpoints = doc.get("endpoints")
    if not isinstance(endpoints, list) or len(endpoints) != 1:
        raise NotSignable([*problems, "rule must have exactly one endpoint"])
    endpoint = endpoints[0]
    if not isinstance(endpoint, Mapping):
        raise NotSignable([*problems, "endpoint is not an object"])
    problems += _endpoint_problems(endpoint, tenant)
    allow_problems, path = _allow_problems(endpoint.get("rules"), tenant)
    problems += allow_problems
    problems += _binary_problems(doc.get("binaries"), agent_binaries)
    if problems:
        raise NotSignable(problems)
    return RouteGrant(tenant.supplier.host, tenant.supplier.port, ORDER_METHOD, path)
