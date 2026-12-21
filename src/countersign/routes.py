"""The shape gate.

A customer's signature can unlock exactly one kind of OpenShell network rule:
one POST that confirms one payment at Stripe, for a known agent binary.
Anything else (wildcards, other hosts, other paths, raw TCP, skipped TLS, broad
access presets) is refused no matter who signed. This is an allowlist of rule
shapes, so new or unknown rule fields are refused too.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from countersign.config import Processor

PAYMENTS_PATH = "/v1/payment_intents"
CONFIRM_PATH = re.compile(r"^/v1/payment_intents/(pi_[A-Za-z0-9]{10,64})/confirm$")
CONFIRM_METHOD = "POST"
REST_PROTOCOL = "rest"
ENFORCE_VALUES = frozenset({"enforce", "NETWORK_ENFORCEMENT_MODE_ENFORCE"})
RULE_KEYS = frozenset({"name", "endpoints", "binaries"})
ENDPOINT_KEYS = frozenset(
    {"host", "port", "ports", "protocol", "enforcement", "rules", "advisor_proposed"}
)
ALLOW_KEYS = frozenset({"method", "path"})
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


class NotSignable(Exception):
    """The rule is outside what any customer's signature can authorise."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = tuple(reasons)


def confirm_path(payment_id: str) -> str:
    return f"{PAYMENTS_PATH}/{payment_id}/confirm"


@dataclass(frozen=True)
class RouteGrant:
    """One HTTP route: the entire permission a signature covers."""

    host: str
    port: int
    method: str
    path: str

    @property
    def payment_id(self) -> str:
        """The one payment this route can charge; empty for any other path."""
        match = CONFIRM_PATH.fullmatch(self.path)
        return match.group(1) if match else ""

    def to_dict(self) -> dict[str, Any]:
        return {"host": self.host, "port": self.port, "method": self.method, "path": self.path}

    def summary(self) -> str:
        return f"{self.method} {self.host}{self.path}"


def snake_case(key: Any) -> str:
    return _CAMEL_BOUNDARY.sub("_", str(key)).lower()


def normalise(value: Any) -> Any:
    """Snake-case keys and turn integral floats into ints.

    The gateway hands interceptors protobuf Struct JSON (camelCase, every
    number a double); the gateway API returns snake_case with real ints. Not
    for maps with free-text keys: two keys could fold into one.
    """
    if isinstance(value, Mapping):
        return {snake_case(key): normalise(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalise(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _endpoint_problems(endpoint: Mapping[str, Any], processor: Processor) -> list[str]:
    problems = [
        f"endpoint field '{key}' cannot be signed" for key in sorted(set(endpoint) - ENDPOINT_KEYS)
    ]
    if endpoint.get("host") != processor.host:
        problems.append(f"host must be exactly {processor.host}")
    ports = endpoint.get("ports") or [endpoint.get("port")]
    if endpoint.get("port") not in (None, processor.port) or ports != [processor.port]:
        problems.append(f"port must be exactly {processor.port}")
    if endpoint.get("protocol") != REST_PROTOCOL:
        problems.append("protocol must be rest so method and path are inspected")
    if endpoint.get("enforcement") not in ENFORCE_VALUES:
        problems.append("enforcement must be enforce")
    return problems


def _allow_problems(rules: Any) -> tuple[list[str], str]:
    if not isinstance(rules, list) or len(rules) != 1:
        return ["endpoint must carry exactly one allow rule"], ""
    rule = rules[0]
    allow = rule.get("allow") if isinstance(rule, Mapping) else None
    if not isinstance(allow, Mapping) or set(rule) != {"allow"} or set(allow) != ALLOW_KEYS:
        return ["allow rule must be exactly {method, path}"], ""
    problems = []
    if allow["method"] != CONFIRM_METHOD:
        problems.append(f"method must be {CONFIRM_METHOD}")
    path = allow["path"]
    if not isinstance(path, str) or not CONFIRM_PATH.fullmatch(path):
        problems.append(f"path must be {confirm_path('<one payment>')}, without wildcards")
    return problems, path if isinstance(path, str) else ""


def _binary_problems(binaries: Any, allowed: Sequence[str]) -> list[str]:
    paths = [b.get("path") if isinstance(b, Mapping) else None for b in binaries or []]
    if not paths or any(path not in allowed for path in paths):
        return [f"binaries must be a non-empty subset of {sorted(allowed)}"]
    return []


def charge_route(rule: Any, processor: Processor, agent_binaries: Sequence[str]) -> RouteGrant:
    """The single charge a rule opens, or ``NotSignable``."""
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
    allow_problems, path = _allow_problems(endpoint.get("rules"))
    problems = [
        *problems,
        *_endpoint_problems(endpoint, processor),
        *allow_problems,
        *_binary_problems(doc.get("binaries"), agent_binaries),
    ]
    if problems:
        raise NotSignable(problems)
    return RouteGrant(processor.host, processor.port, CONFIRM_METHOD, path)
