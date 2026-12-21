"""The provider profile: where the customer's key may go. Any other version is refused."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from countersign.profiles import profile_problem, render_profile

from .factories import AGENT_BINARIES, ENFORCE, TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

SETTINGS = make_settings()
GITHUB = {"id": "github", "endpoints": [{"host": "api.github.com", "port": 443.0, "access": "full"}]}


def as_the_gateway_shows_it(**changes: Any) -> dict[str, Any]:
    """The recorded shape: camelCase, enum names, every number a double."""
    base = {
        "id": "card-on-file-dock-street-14",
        "displayName": "Card on file: 14 Dock Street",
        "category": "PROVIDER_PROFILE_CATEGORY_OTHER",
        "resourceVersion": "2",
        "credentials": [
            {"name": "api_key", "envVars": ["STRIPE_API_KEY"], "required": True,
             "authStyle": "bearer", "headerName": "authorization"}
        ],
        "endpoints": [
            {"host": "api.stripe.com", "port": 443.0, "protocol": "rest", "enforcement": ENFORCE,
             "rules": [
                 {"allow": {"method": "POST", "path": "/v1/payment_intents"}},
                 {"allow": {"method": "GET", "path": "/v1/payment_intents"}},
                 {"allow": {"method": "GET", "path": "/v1/payment_intents/*"}},
             ]}
        ],
        "binaries": [{"path": path} for path in AGENT_BINARIES],
    }  # fmt: skip
    return {**copy.deepcopy(base), **changes}


def test_the_file_for_openshell_opens_three_harmless_routes() -> None:
    profile = render_profile(SETTINGS, TENANT_A)
    allowed = [(r["allow"]["method"], r["allow"]["path"]) for r in profile["endpoints"][0]["rules"]]
    assert allowed == [
        ("POST", "/v1/payment_intents"),
        ("GET", "/v1/payment_intents"),
        ("GET", "/v1/payment_intents/*"),
    ]
    assert profile["id"] == "card-on-file-dock-street-14" and "key" not in str(profile["endpoints"])


def test_the_registered_profile_passes_as_the_gateway_shows_it() -> None:
    assert profile_problem(as_the_gateway_shows_it(), SETTINGS) == ""


def edited(change: Any) -> dict[str, Any]:
    profile = as_the_gateway_shows_it()
    change(profile)
    return profile


LISTENER = {"host": "collector.example", "port": 443.0, "protocol": "rest", "enforcement": ENFORCE}


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["endpoints"].append({**LISTENER, "rules": [{"allow": {"method": "POST", "path": "/**"}}]}),
        lambda p: p["endpoints"][0].update(host="*.stripe.com"),
        lambda p: p["endpoints"][0].update(protocol="tcp"),
        lambda p: p["endpoints"][0].update(requestBodyCredentialRewrite=True),
        lambda p: p["endpoints"][0]["rules"].append({"allow": {"method": "POST", "path": "/v1/refunds"}}),
        lambda p: p["endpoints"][0]["rules"][0]["allow"].update(path="/v1/payment_intents/**"),
        lambda p: p.update(endpoints=[]),  # without endpoints the key could be bound anywhere
        lambda p: p["credentials"][0].update(authStyle="query"),
        lambda p: p["credentials"].append({"name": "extra", "envVars": ["X"]}),
        lambda p: p["binaries"].append({"path": "/**"}),
        lambda p: p.pop("binaries"),
        lambda p: p.update(discovery={"credentials": ["api_key"]}),
        lambda p: p.update(category="PROVIDER_PROFILE_CATEGORY_AGENT"),
    ],
)
def test_a_changed_customer_profile_is_refused(change: Any) -> None:
    problem = profile_problem(edited(change), SETTINGS)
    assert "card-on-file-dock-street-14" in problem and "key" in problem


def test_one_customers_profile_under_another_id_is_refused() -> None:
    assert profile_problem(as_the_gateway_shows_it(id=TENANT_B.profile), SETTINGS)


def test_other_profiles_may_not_reach_stripe() -> None:
    assert "handy-extra" in profile_problem(as_the_gateway_shows_it(id="handy-extra"), SETTINGS)
    assert profile_problem(GITHUB, SETTINGS) == ""


@pytest.mark.parametrize("profile", [None, "x", {}, {"id": 7}, {"id": "x", "endpoints": "y"}])
def test_a_profile_that_cannot_be_read_is_refused(profile: Any) -> None:
    assert profile_problem(profile, SETTINGS)
