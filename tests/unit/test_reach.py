"""What counts as reaching Stripe. Everything else is the operator's business."""

from __future__ import annotations

from typing import Any

import pytest

from countersign.reach import endpoint_reaches, policy_reaches, rule_reaches

from .factories import TENANT_A, endpoint, make_settings

pytestmark = pytest.mark.unit

SETTINGS = make_settings()
ELSEWHERE = {"host": "api.github.com", "port": 443, "protocol": "rest", "access": "full"}


@pytest.mark.parametrize(
    ("host", "ports", "expected"),
    [
        ("api.stripe.com", [443], True),
        ("API.Stripe.COM", [443], True),
        ("api.stripe.com.", [443], True),  # the same name, fully qualified
        ("api.stripe.com", [], True),  # no port restriction covers every port
        ("api.stripe.com", [80], False),
        ("*.stripe.com", [443], True),
        ("**.stripe.com", [443], True),
        ("api.*.com", [443], True),
        ("a*.stripe.com", [80, 443], True),
        ("", [443], True),  # any host whose address is allowed
        ("\uff41pi.stripe.com", [443], True),  # not plain ASCII: cannot be judged
        ("{api,files}.stripe.com", [443], True),  # a pattern this project does not know
        ("[a]pi.stripe.com", [443], True),
        ("api?stripe.com", [443], True),
        ("files.stripe.com", [443], False),
        ("my-host_2.example.com", [443], False),
        ("api.stripe.com.evil.example", [443], False),
        ("api.github.com", [443], False),
        ("*.github.com", [443], False),
    ],
)
def test_which_endpoints_reach_stripe(host: str, ports: list[int], expected: bool) -> None:
    assert endpoint_reaches({"host": host, "ports": ports}, SETTINGS) is expected


def test_an_endpoint_that_borrows_a_customers_key_reaches_stripe() -> None:
    borrowed = {**ELSEWHERE, "credentialBinding": {"provider": TENANT_A.provider}}
    assert endpoint_reaches(borrowed, SETTINGS)
    assert not endpoint_reaches({**ELSEWHERE, "credentialBinding": {"provider": "github"}}, SETTINGS)


def test_rules_are_judged_by_all_their_endpoints() -> None:
    assert not rule_reaches({"endpoints": [ELSEWHERE]}, SETTINGS)
    assert rule_reaches({"endpoints": [ELSEWHERE, endpoint("GET", "/v1/customers")]}, SETTINGS)


@pytest.mark.parametrize("rule", [None, "x", {"endpoints": "x"}, {"endpoints": ["x"]}])
def test_a_rule_that_cannot_be_read_counts_as_reaching(rule: Any) -> None:
    assert rule_reaches(rule, SETTINGS)


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ({}, False),
        ({"version": 1.0, "networkPolicies": {"x": {"endpoints": [ELSEWHERE]}}}, False),
        ({"networkPolicies": {"x": {"endpoints": [endpoint("GET", "/**")]}}}, True),
        ({"providerCredentialRules": {"x": {"endpoints": [endpoint("GET", "/**")]}}}, True),
        ({"endpointSettings": [{"host": "**.stripe.com", "port": 443, "tls": "skip"}]}, True),
        ({"cedarPolicy": {"source": "permit(principal, action, resource);"}}, True),
        ({"cedarPolicy": {}}, True),  # present but empty still selects Cedar
        ({"somethingNew": {"x": 1}}, True),
        ({"networkPolicies": "x"}, True),
    ],
)
def test_whole_policies(policy: dict[str, Any], expected: bool) -> None:
    assert policy_reaches(policy, SETTINGS) is expected


def test_a_rule_cannot_hide_behind_one_with_almost_the_same_name() -> None:
    # Found in this project's first version: folding rule names to one spelling dropped a rule.
    stripe, harmless = {"endpoints": [endpoint("POST", "/**")]}, {"endpoints": [ELSEWHERE]}
    assert policy_reaches({"networkPolicies": {"aB": stripe, "a_b": harmless}}, SETTINGS)
    assert policy_reaches({"networkPolicies": {"a_b": harmless, "aB": stripe}}, SETTINGS)
    both = {"networkPolicies": {"x": harmless}, "network_policies": {"x": stripe}}
    assert policy_reaches(both, SETTINGS)
