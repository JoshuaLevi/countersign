"""The guard has to be attached to every sandbox that can use a customer's card."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from countersign.attachment import attachment_problem, attachment_section

from .factories import TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

SETTINGS = make_settings()


def policy(**changes: Any) -> dict[str, Any]:
    """A policy as the gateway shows it to an interceptor, guard attached."""
    entry = copy.deepcopy(attachment_section(SETTINGS, TENANT_A)["charge-guard"])
    return {"version": 1.0, "networkMiddlewares": {"charge-guard": {**entry, **changes}}}


def problem(doc: Any, tenant: Any = TENANT_A) -> str:
    return attachment_problem(doc, SETTINGS, tenant)


def test_the_section_names_the_customer_and_stripe_only() -> None:
    assert attachment_section(SETTINGS, TENANT_A) == {
        "charge-guard": {
            "name": "charge-guard",
            "middleware": "charge-guard",
            "config": {"payer": "dock-street-14"},
            "endpoints": {"include": ["api.stripe.com"]},
        }
    }


def test_the_exact_attachment_passes_in_both_spellings() -> None:
    assert problem(policy()) == ""
    assert problem({"network_middlewares": attachment_section(SETTINGS, TENANT_A)}) == ""


@pytest.mark.parametrize(
    "doc",
    [
        None,
        {},
        {"networkMiddlewares": {}},
        policy(middleware="openshell/regex"),
        policy(endpoints={"include": ["api.stripe.com"], "exclude": ["api.stripe.com"]}),
        policy(endpoints={"include": ["files.stripe.com"]}),
        policy(endpoints={"include": []}),
        policy(onError="fail_open"),
        policy(order=5.0),
        policy(config={"payer": "ferry-lane-3"}),
        policy(config={"Payer": "dock-street-14"}),
        policy(config={"payer": "dock-street-14", "audit": True}),
        policy(config={}),
        {"networkMiddlewares": {"other": policy()["networkMiddlewares"]["charge-guard"]}},
        {"networkMiddlewares": {**policy()["networkMiddlewares"], "x": {"middleware": "openshell/regex"}}},
    ],
)
def test_anything_else_is_refused(doc: Any) -> None:
    assert "charge-guard" in problem(doc)


def test_both_spellings_at_once_are_refused() -> None:
    section = attachment_section(SETTINGS, TENANT_A)
    assert problem({"networkMiddlewares": section, "network_middlewares": {}})


def test_another_customers_attachment_is_refused() -> None:
    assert "3 Ferry Lane" in problem(policy(), TENANT_B)
