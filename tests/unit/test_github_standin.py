"""What the stand-in for GitHub answers: a list it filters otherwise than GitHub does sends an agent the wrong way."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl

import pytest

from countersign.github_standin import (
    REPOSITORY_FILE_NAME,
    STANDIN_TOKEN,
    GitHubDouble,
    build_router,
    read_repository,
)
from countersign.httpkit import Request
from tests.live.report import ROOT

pytestmark = pytest.mark.unit

ALL = [41, 38, 44]


def ask(path: str, query: str = "", token: str = STANDIN_TOKEN) -> tuple[int, Any]:
    router = build_router(GitHubDouble(read_repository(ROOT / "examples" / "branches" / REPOSITORY_FILE_NAME), STANDIN_TOKEN))
    headers = {"authorization": f"Bearer {token}"}
    answer = router.dispatch(Request("GET", f"/repos/harbor/website{path}", dict(parse_qsl(query)), headers, b""))
    return answer.status, json.loads(answer.body)


@pytest.mark.parametrize(
    ("query", "numbers"),
    [
        ("", [44]),
        ("state=open", [44]),
        ("state=closed", [41, 38]),
        ("state=all", ALL),
        ("state=all&per_page=100&sort=updated&direction=desc", ALL),
        ("state=all&per_page=2", [41, 38]),
        ("state=all&per_page=2&page=2", [44]),
        ("state=all&head=harbor:old-prices", [41]),
        ("state=all&base=release", []),
    ],
)
def test_pull_requests_are_filtered_as_github_does(query: str, numbers: list[int]) -> None:
    status, pulls = ask("/pulls", query)
    assert (status, [pull["number"] for pull in pulls]) == (200, numbers)


def test_branches_can_be_filtered_too() -> None:
    assert [branch["name"] for branch in ask("/branches", "protected=true")[1]] == ["main"]
    assert len(ask("/branches", "per_page=100")[1]) == 4


@pytest.mark.parametrize(("path", "query"), [("/pulls", "merged=true"), ("/branches", "name=main"), ("/issues/44/comments", "author=sam")])
def test_a_filter_that_it_does_not_have_is_an_error_and_not_the_whole_list(path: str, query: str) -> None:
    status, answer = ask(path, query)
    assert status == 422 and query.partition("=")[0] in answer["message"]


def test_without_the_right_token_there_is_nothing_to_see() -> None:
    assert ask("/pulls", token="another")[0] == 401
