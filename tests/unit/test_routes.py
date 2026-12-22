"""The shape gate: the only rule a customer can sign confirms one payment."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from countersign.routes import NotSignable, RouteGrant, charge_route

from .factories import AGENT_BINARIES, PAYMENT_ID, STRIPE, charge_rule

pytestmark = pytest.mark.unit


def gate(rule: Any) -> RouteGrant:
    return charge_route(rule, STRIPE, AGENT_BINARIES)


def reasons(rule: dict[str, Any]) -> str:
    with pytest.raises(NotSignable) as info:
        gate(rule)
    return "; ".join(info.value.reasons)


def test_a_single_charge_is_signable() -> None:
    grant = gate(charge_rule())
    assert grant == RouteGrant(
        "api.stripe.com", 443, "POST", f"/v1/payment_intents/{PAYMENT_ID}/confirm"
    )
    assert grant.payment_id == PAYMENT_ID
    assert grant.summary() == f"POST api.stripe.com/v1/payment_intents/{PAYMENT_ID}/confirm"


def test_gateway_interceptor_payload_shape_is_accepted() -> None:
    # Interceptor payloads arrive as protobuf Struct JSON: camelCase keys and
    # every number as a float.
    assert gate(charge_rule(camel_case=True, port=443.0, ports=[443.0])).port == 443


def mutate(change: Any) -> dict[str, Any]:
    rule = copy.deepcopy(charge_rule())
    change(rule)
    return rule


def set_allow(rule: dict[str, Any], **fields: Any) -> None:
    rule["endpoints"][0]["rules"][0]["allow"].update(fields)


INTENTS = "/v1/payment_intents"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda r: r["endpoints"][0].update(host="evil.example"), "host"),
        (lambda r: r["endpoints"][0].update(host="*.stripe.com"), "host"),
        (lambda r: r["endpoints"][0].update(host=""), "host"),
        (lambda r: r["endpoints"][0].update(port=80, ports=[80]), "port"),
        (lambda r: r["endpoints"][0].update(ports=[443, 80]), "port"),
        (lambda r: r["endpoints"][0].update(port=8443), "port"),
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
        (lambda r: r["endpoints"][0]["rules"].append({"allow": {"method": "GET", "path": "/"}}), "one allow rule"),
        (lambda r: set_allow(r, method="*"), "method"),
        (lambda r: set_allow(r, method="GET"), "method"),
        (lambda r: set_allow(r, path=f"{INTENTS}/*/confirm"), "path"),
        (lambda r: set_allow(r, path=f"{INTENTS}/**"), "path"),
        (lambda r: set_allow(r, path=f"{INTENTS}/{PAYMENT_ID}"), "path"),
        (lambda r: set_allow(r, path=f"{INTENTS}/{PAYMENT_ID}/capture"), "path"),
        (lambda r: set_allow(r, path=f"{INTENTS}/{PAYMENT_ID}/confirm/"), "path"),
        (lambda r: set_allow(r, path="/v1/refunds"), "path"),
        (lambda r: set_allow(r, query={"confirm": "true"}), "allow rule"),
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


@pytest.mark.parametrize("rule", [None, "POST /x", [], {"endpoints": "x"}, {"endpoints": [1]}])
def test_malformed_rules_are_not_signable(rule: Any) -> None:
    with pytest.raises(NotSignable):
        gate(rule)


def test_only_a_confirm_route_names_a_payment() -> None:
    assert RouteGrant("api.stripe.com", 443, "POST", f"{INTENTS}/*/confirm").payment_id == ""
