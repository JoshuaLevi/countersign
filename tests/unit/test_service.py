"""Which requests an agent may do by itself at a service, and which need somebody's yes."""

from __future__ import annotations

from typing import Any

import pytest

from countersign.service import Pattern, Service, ServiceError

pytestmark = pytest.mark.unit

DELETE_BRANCH = "DELETE /repos/*/*/git/refs/heads/**"
GITHUB: dict[str, Any] = {
    "name": "github",
    "host": "api.github.com",
    "port": 443,
    "key": "GITHUB_TOKEN",
    "open": ["GET /repos/*/*/branches", "GET /repos/*/*/pulls", "GET /repos/*/*/issues/*/comments"],
    "needs_a_yes": {DELETE_BRANCH: "Delete the branch {3} of {1}/{2}"},
}


def service(**changes: Any) -> Service:
    return Service.from_dict({**GITHUB, **changes})


def test_a_request_that_needs_a_yes_says_what_it_does() -> None:
    github = service()
    assert github.says("DELETE", "/repos/ada/shop/git/refs/heads/feature/login") == (
        "Delete the branch feature/login of ada/shop"
    )
    assert github.says("GET", "/repos/ada/shop/branches") == ""
    assert github.says("DELETE", "/repos/ada/shop") == ""


def test_what_the_agent_does_by_itself() -> None:
    github = service()
    assert github.is_open("GET", "/repos/ada/shop/branches")
    assert not github.is_open("POST", "/repos/ada/shop/branches")
    assert not github.is_open("GET", "/repos/ada/shop/branches/main")
    assert not github.is_open("DELETE", "/repos/ada/shop/git/refs/heads/old")


@pytest.mark.parametrize(
    "path",
    [
        "/repos/ada/shop/git/refs/heads/*",
        "/repos/ada/shop/git/refs/heads/a?b",
        "/repos/ada/shop/git/refs/heads/[ab]",
        "/repos/ada/shop/git/refs/heads/{a,b}",
        "/repos/ada/shop/git/refs/heads/a%2Fb",
        "/repos/ada/shop/git/refs/heads/../../../other",
        "/repos/ada/shop/git/refs/heads/.",
        "/repos/ada/shop/git/refs/heads//a",
        "/repos/ada/shop/git/refs/heads/a/",
        "/repos/ada/shop/git/refs/heads/",
        "/repos/ada/shop/git/refs/heads/caf\u00e9",
        "/repos/ada/shop/git/refs/heads/a b",
        "/repos/ada/shop/git/refs/heads/a\n",
        "repos/ada/shop/git/refs/heads/a",
        "/repos/ada/shop/git/refs/heads/" + "a" * 400,
        "",
    ],
)
def test_an_address_with_more_than_one_meaning_is_never_signed_and_never_open(path: str) -> None:
    everything = service(open=["GET /repos/**"], needs_a_yes={"DELETE /repos/**": "Delete {1}"})
    assert everything.says("DELETE", path) == ""
    assert not everything.is_open("GET", path)


@pytest.mark.parametrize(
    ("one", "other", "both"),
    [
        ("GET /a/*", "GET /a/b", True),
        ("GET /a/*", "DELETE /a/b", False),
        ("GET /a/**", "GET /a/b/c", True),
        ("GET /a/**", "GET /a", False),
        ("GET /a/b/**", "GET /a/**", True),
        ("GET /a/*/c", "GET /a/b/*", True),
        ("GET /a/*/c", "GET /a/b", False),
        ("GET /a/b", "GET /a/c", False),
        ("GET /*/c", "GET /a/**", True),
    ],
)
def test_do_two_patterns_share_a_request(one: str, other: str, both: bool) -> None:
    first, second = Pattern.parse(one), Pattern.parse(other)
    assert (first.overlaps(second), second.overlaps(first)) == (both, both)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"name": "GitHub"}, "service.name"),
        ({"key": "github token"}, "service.key"),
        ({"open": "GET /x"}, "service.open"),
        ({"open": ["/x"]}, "METHOD /path"),
        ({"open": ["get /x"]}, "METHOD /path"),
        ({"open": ["TRACE /x"]}, "METHOD /path"),
        ({"open": ["GET x"]}, "METHOD /path"),
        ({"open": ["GET /x/"]}, "METHOD /path"),
        ({"open": ["GET /**/x"]}, "at the end"),
        ({"open": ["GET /release-*"]}, "METHOD /path"),
        ({"open": ["GET /x?y=1"]}, "METHOD /path"),
        ({"open": ["POST /graphql"]}, "one address for everything"),
        ({"open": ["POST /api/GraphQL"]}, "one address for everything"),
        ({"open": ["DELETE /repos/ada/*/git/refs/heads/old"]}, "both open and in need of a yes"),
        ({"open": ["DELETE /**"]}, "both open and in need of a yes"),
        ({"needs_a_yes": {}}, "service.needs_a_yes"),
        ({"needs_a_yes": [DELETE_BRANCH]}, "service.needs_a_yes"),
        ({"needs_a_yes": {DELETE_BRANCH: "Delete a branch of {1}/{2}"}}, "leaves out {3}"),
        ({"needs_a_yes": {DELETE_BRANCH: "Delete {3} of {1}/{2} for {4}"}}, "{4}"),
        ({"needs_a_yes": {DELETE_BRANCH: "Delete {3} of {1}/{2} {x}"}}, "{x}"),
        ({"needs_a_yes": {DELETE_BRANCH: "Delete {3} of\n{1}/{2}"}}, "one line"),
        ({"needs_a_yes": {DELETE_BRANCH: ""}}, "one line"),
        ({"needs_a_yes": {DELETE_BRANCH: 7}}, "one line"),
        (
            {"needs_a_yes": {DELETE_BRANCH: "Delete {3} of {1}/{2}", "DELETE /repos/ada/**": "Clean {1}"}},
            "described twice",
        ),
        ({"surprise": 1}, "surprise"),
    ],
)
def test_settings_that_promise_too_much(change: dict[str, Any], problem: str) -> None:
    with pytest.raises(ServiceError) as info:
        service(**change)
    assert problem in str(info.value)


def test_nothing_has_to_be_open() -> None:
    assert service(open=[]).open == ()


def test_a_service_is_an_object() -> None:
    with pytest.raises(ServiceError):
        Service.from_dict([GITHUB])
