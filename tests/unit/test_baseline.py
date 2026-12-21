"""The baseline gate: without a payer, supplier access is reads and quotes only."""

from __future__ import annotations

from typing import Any

import pytest

from countersign.baseline import endpoint_problems, policy_problems, rule_problems, touches_supplier

from .factories import SUPPLIER

pytestmark = pytest.mark.unit

ENFORCE = "NETWORK_ENFORCEMENT_MODE_ENFORCE"


def endpoint(pairs: list[tuple[str, str]] | None = None, **overrides: Any) -> dict[str, Any]:
    """Supplier endpoint from (method, path) pairs; overrides replace raw fields."""
    base: dict[str, Any] = {
        "host": SUPPLIER.host,
        "port": SUPPLIER.port,
        "protocol": "rest",
        "enforcement": ENFORCE,
        "rules": [
            {"allow": {"method": method, "path": path}}
            for method, path in (pairs if pairs is not None else BASELINE_RULES)
        ],
    }
    return {**base, **overrides}


BASELINE_RULES = [
    ("GET", "/catalogue/**"),
    ("GET", "/accounts/acct-a/quotes/*"),
    ("POST", "/accounts/acct-a/quotes"),
]


@pytest.mark.parametrize(
    ("host", "ports", "expected"),
    [
        ("host.docker.internal", [18990], True),
        ("HOST.DOCKER.INTERNAL", [18990], True),
        ("host.docker.internal", [], True),  # no port restriction covers every port
        ("host.docker.internal", [443], False),
        ("*.docker.internal", [18990], True),
        ("**", [18990], True),
        ("*", [], True),
        ("api.github.com", [443], False),
        ("*.github.com", [18990], False),
    ],
)
def test_touches_supplier(host: str, ports: list[int], expected: bool) -> None:
    assert touches_supplier({"host": host, "ports": ports}, SUPPLIER) is expected


def test_reads_and_quotes_are_within_the_baseline() -> None:
    assert endpoint_problems(endpoint(), "acct-a") == []


def test_other_hosts_are_none_of_our_business() -> None:
    rule = {"endpoints": [{"host": "api.github.com", "port": 443, "protocol": "tcp"}]}
    assert rule_problems(rule, SUPPLIER, "acct-a") == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"rules": [{"allow": {"method": "POST", "path": "/accounts/acct-a/orders/*"}}]}, "POST"),
        ({"rules": [{"allow": {"method": "POST", "path": "/accounts/acct-a/orders/" + "a" * 64}}]}, "POST"),
        ({"rules": [{"allow": {"method": "*", "path": "/**"}}]}, "*"),
        ({"rules": [{"allow": {"method": "DELETE", "path": "/accounts/acct-a/quotes/x"}}]}, "DELETE"),
        ({"rules": [{"allow": {"method": "POST", "path": "/accounts/acct-b/quotes"}}]}, "acct-b"),
        ({"rules": [{"allow": {"method": "GET", "path": "/accounts/acct-b/quotes/*"}}]}, "acct-b"),
        ({"rules": [{"allow": {"method": "GET", "path": "/**"}}]}, "/**"),
        ({"rules": [{"allow": {"method": "POST", "path": "/accounts/*/quotes"}}]}, "POST"),
        ({"rules": [{"allow": {"method": "GET", "path": "/catalogue/**", "command": "x"}}]}, "allow rule"),
        ({"rules": []}, "no rules"),
        ({"access": "NETWORK_ACCESS_PRESET_FULL"}, "access"),
        ({"access": "NETWORK_ACCESS_PRESET_READ_WRITE"}, "access"),
        ({"access": "NETWORK_ACCESS_PRESET_READ_ONLY"}, "access"),
        ({"protocol": "tcp"}, "protocol"),
        ({"protocol": ""}, "protocol"),
        ({"enforcement": "NETWORK_ENFORCEMENT_MODE_AUDIT"}, "enforce"),
        ({"tls": "NETWORK_TLS_MODE_SKIP"}, "tls"),
        ({"allow_uninspected_credentials": True}, "allow_uninspected_credentials"),
        ({"allow_encoded_slash": True}, "allow_encoded_slash"),
    ],
)
def test_anything_wider_than_the_baseline_is_a_problem(change: dict[str, Any], expected: str) -> None:
    problems = endpoint_problems(endpoint(**change), "acct-a")
    assert problems and expected in "; ".join(problems)


def test_a_wildcard_host_that_covers_the_supplier_is_judged_too() -> None:
    rule = {"endpoints": [endpoint(host="*.docker.internal", pairs=[("POST", "/**")])]}
    assert rule_problems(rule, SUPPLIER, "acct-a")


def test_profile_gate_accepts_one_account_and_rejects_two() -> None:
    # A provider profile is not tied to a sandbox, so there is no account to
    # compare with; it must still stick to a single account.
    assert endpoint_problems(endpoint(), None) == []
    mixed = endpoint(pairs=[("POST", "/accounts/acct-a/quotes"), ("POST", "/accounts/acct-b/quotes")])
    assert "one account" in "; ".join(endpoint_problems(mixed, None))


def test_camel_case_interceptor_payloads_are_understood() -> None:
    rule = {
        "endpoints": [
            {
                "host": SUPPLIER.host,
                "ports": [18990.0],
                "protocol": "rest",
                "enforcement": ENFORCE,
                "allowUninspectedCredentials": True,
                "rules": [{"allow": {"method": "GET", "path": "/catalogue/**"}}],
            }
        ]
    }
    assert "allow_uninspected_credentials" in "; ".join(rule_problems(rule, SUPPLIER, "acct-a"))


def test_full_policy_is_checked_rule_by_rule() -> None:
    good = {"network_policies": {"supplier": {"endpoints": [endpoint()]}}}
    assert policy_problems(good, SUPPLIER, "acct-a") == []
    bad = {
        "networkPolicies": {
            "supplier": {"endpoints": [endpoint()]},
            "sneaky": {"endpoints": [endpoint(pairs=[("POST", "/accounts/acct-a/orders/*")])]},
        }
    }
    problems = policy_problems(bad, SUPPLIER, "acct-a")
    assert len(problems) == 1 and "sneaky" in problems[0]


def test_full_policy_with_cedar_or_credential_rules_is_refused() -> None:
    assert policy_problems({"cedar_policy": {"policy": "permit(...)"}}, SUPPLIER, "acct-a")
    credential_rules = {"provider_credential_rules": {"x": {"endpoints": [endpoint(pairs=[("POST", "/**")])]}}}
    assert policy_problems(credential_rules, SUPPLIER, "acct-a")
    settings = {"endpoint_settings": [endpoint(pairs=[("POST", "/**")])]}
    assert policy_problems(settings, SUPPLIER, "acct-a")
