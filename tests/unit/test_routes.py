"""The shape gate: the only rule a payer can sign is one order route."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from countersign.routes import NotSignable, RouteGrant, order_route_from_rule

from .factories import AGENT_BINARIES, TENANT_A, make_order, order_rule

pytestmark = pytest.mark.unit


def gate(rule: dict[str, Any]) -> RouteGrant:
    return order_route_from_rule(rule, TENANT_A, AGENT_BINARIES)


def reasons(rule: dict[str, Any]) -> str:
    with pytest.raises(NotSignable) as info:
        gate(rule)
    return "; ".join(info.value.reasons)


def test_a_single_order_route_is_signable() -> None:
    order = make_order()
    grant = gate(order_rule(order))
    assert grant == RouteGrant(
        host="host.docker.internal",
        port=18990,
        method="POST",
        path=f"/accounts/acct-a/orders/{order.digest()}",
    )
    assert grant.order_digest == order.digest()


def test_gateway_interceptor_payload_shape_is_accepted() -> None:
    # Interceptor payloads arrive as protobuf Struct JSON: camelCase keys and
    # every number as a float.
    rule = order_rule(make_order(), camel_case=True)
    rule["endpoints"][0]["port"] = 18990.0
    rule["endpoints"][0]["ports"] = [18990.0]
    assert gate(rule).port == 18990


def mutate(change: Any) -> dict[str, Any]:
    rule = copy.deepcopy(order_rule(make_order()))
    change(rule)
    return rule


def set_allow(rule: dict[str, Any], **fields: Any) -> None:
    rule["endpoints"][0]["rules"][0]["allow"].update(fields)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda r: r["endpoints"][0].update(host="evil.example"), "host"),
        (lambda r: r["endpoints"][0].update(host="*.docker.internal"), "host"),
        (lambda r: r["endpoints"][0].update(port=443, ports=[443]), "port"),
        (lambda r: r["endpoints"][0].update(ports=[18990, 443]), "port"),
        (lambda r: r["endpoints"][0].update(protocol="tcp"), "protocol"),
        (lambda r: r["endpoints"][0].pop("protocol"), "protocol"),
        (lambda r: r["endpoints"][0].update(enforcement="NETWORK_ENFORCEMENT_MODE_AUDIT"), "enforce"),
        (lambda r: r["endpoints"][0].update(access="full"), "access"),
        (lambda r: r["endpoints"][0].update(tls="skip"), "tls"),
        (lambda r: r["endpoints"][0].update(allowed_ips=["10.0.0.0/8"]), "allowed_ips"),
        (lambda r: r["endpoints"][0].update(credential_binding={"provider": "x"}), "credential_binding"),
        (lambda r: r["endpoints"].append(copy.deepcopy(r["endpoints"][0])), "exactly one endpoint"),
        (lambda r: r.update(endpoints=[]), "exactly one endpoint"),
        (lambda r: r["endpoints"][0].update(rules=[]), "exactly one allow rule"),
        (lambda r: r["endpoints"][0]["rules"].append({"allow": {"method": "GET", "path": "/"}}), "exactly one allow rule"),
        (lambda r: set_allow(r, method="*"), "method"),
        (lambda r: set_allow(r, method="GET"), "method"),
        (lambda r: set_allow(r, path="/accounts/acct-a/orders/*"), "path"),
        (lambda r: set_allow(r, path="/accounts/acct-a/orders/**"), "path"),
        (lambda r: set_allow(r, path="/accounts/acct-b/orders/" + "a" * 64), "path"),
        (lambda r: set_allow(r, path="/accounts/acct-a/payment-methods"), "path"),
        (lambda r: set_allow(r, path="/accounts/acct-a/orders/" + "A" * 64), "path"),
        (lambda r: set_allow(r, query={"force": "1"}), "allow rule"),
        (lambda r: r["endpoints"][0]["rules"][0].update(deny={"method": "GET", "path": "/"}), "allow rule"),
        (lambda r: r.update(binaries=[]), "binaries"),
        (lambda r: r.update(binaries=[{"path": "/usr/bin/python3"}]), "binaries"),
        (lambda r: r.update(binaries=[{"path": "/usr/bin/*"}]), "binaries"),
        (lambda r: r.update(any_binary=True), "any_binary"),
    ],
)
def test_everything_else_is_on_the_never_list(change: Any, expected: str) -> None:
    assert expected in reasons(mutate(change))


def test_all_violations_are_reported_together() -> None:
    def change(rule: dict[str, Any]) -> None:
        rule["endpoints"][0].update(host="evil.example", tls="skip")
        set_allow(rule, method="*")

    text = reasons(mutate(change))
    assert "host" in text and "tls" in text and "method" in text


@pytest.mark.parametrize("rule", [None, "POST /orders", [], {"endpoints": "x"}, {"endpoints": [1]}])
def test_malformed_rules_are_not_signable(rule: Any) -> None:
    with pytest.raises(NotSignable):
        order_route_from_rule(rule, TENANT_A, AGENT_BINARIES)


def test_summary_is_short_and_readable() -> None:
    grant = gate(order_rule(make_order()))
    assert grant.summary().startswith("POST host.docker.internal:18990/accounts/acct-a/orders/")
    assert len(grant.summary()) < 90
