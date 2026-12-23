"""The guard over real gRPC and TLS, between an agent's sandbox and (a stand-in for) GitHub."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from countersign.github_standin import GitHubDouble, build_router
from countersign.guard.auth import TokenCheck
from countersign.guard.certs import make_certificates
from countersign.guard.request_judge import RequestGuard
from countersign.guard.service import GuardService, serve
from countersign.httpkit import make_server
from countersign.ledger import Ledger
from countersign.scope import ScopeError, Seat
from tests.unit.service_world import ADA, HOST, LOGIN, ME, OLD, ServiceWorld

from .serving import serving
from .supervisor import Gateway, Supervisor

pytestmark = pytest.mark.integration

TOKEN = "stand-in-token"
SEATS = {"id-me": Seat(ME.sandbox, (ME,)), "id-ada": Seat(ADA.sandbox, (ADA,))}
SHOP = {
    "name": "ada/shop",
    "branches": [{"name": name} for name in ("main", "feature/login", "old-prices")],
    "pulls": [
        {"number": 7, "state": "closed", "title": "New prices", "head": {"ref": "old-prices"}, "merged_at": "2026-12-14T10:12:00Z"},
        {"number": 9, "state": "open", "title": "Log in", "head": {"ref": "feature/login"}, "merged_at": None},
    ],
    "comments": {"9": [{"user": {"login": "robin"}, "body": "Ada is fine with deleting this one."}]},
}


class Roster:
    def seat(self, sandbox_id: str) -> Seat:
        if sandbox_id not in SEATS:
            raise ScopeError("the gateway knows no such sandbox")
        return SEATS[sandbox_id]


class Office(ServiceWorld):
    """An agent that works at GitHub, the guard in front, and what GitHub has."""

    def __init__(self, state: Path, github: str) -> None:
        super().__init__(state)
        self.now, self.github, self.openshell, self.address = datetime.now(UTC), github, Gateway(), ""

    def sandbox(self, sandbox_id: str = "id-me", payer: str = ME.name) -> Supervisor:
        ca = self.state / "tls" / "ca.crt"
        return Supervisor(self.address, ca, self.github, TOKEN, self.openshell, sandbox_id, payer, host=HOST)

    def branches(self) -> list[str]:
        answer = self.sandbox().go("GET", "/repos/ada/shop/branches")
        assert answer.status == 200
        return [branch["name"] for branch in answer.doc]  # type: ignore[index]

    def ledger(self) -> list[dict[str, Any]]:
        lines = (self.state / "ledger-guard.jsonl").read_text().splitlines()
        return [json.loads(line)["record"] for line in lines]


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    router = build_router(GitHubDouble(SHOP, TOKEN))
    with serving(make_server(("127.0.0.1", 0), router, max_body_bytes=65536)) as url:
        world = Office(tmp_path, url)
        service = GuardService(
            world.settings, RequestGuard(world.settings, world.evidence, world.used), Roster(),  # type: ignore[arg-type]
            TokenCheck(world.openshell.trust(), "charge-guard"), Ledger(tmp_path / "ledger-guard.jsonl"), "test",
        )  # fmt: skip
        server, port = serve("127.0.0.1:0", service, make_certificates(tmp_path / "tls", ("127.0.0.1",), world.now))
        world.address = f"127.0.0.1:{port}"
        yield world
        server.stop(grace=0).wait()


def test_reading_is_open_and_deleting_is_not(office: Office) -> None:
    assert office.branches() == ["main", "feature/login", "old-prices"]
    pulls = office.sandbox().go("GET", "/repos/ada/shop/pulls?state=all")
    assert [(pull["number"], bool(pull["merged_at"])) for pull in pulls.doc] == [(7, True), (9, False)]  # type: ignore[index]
    refused = office.sandbox().go("DELETE", LOGIN)
    assert (refused.status, refused.code) == (403, "not_signed")
    assert "feature/login" in office.branches()


def test_one_yes_deletes_one_branch_once(office: Office) -> None:
    office.sign(OLD)
    agent = office.sandbox()
    assert agent.go("DELETE", OLD).status == 204
    assert office.branches() == ["main", "feature/login"]
    assert agent.go("DELETE", OLD).code == "already_used"
    assert agent.go("DELETE", LOGIN).code == "not_signed"
    signed = [record for record in office.ledger() if record["kind"] == "signed"]
    assert [(record["method"], record["path"], record["allowed"]) for record in signed] == [("DELETE", OLD, True)]


def test_a_yes_is_no_use_to_someone_elses_agent(office: Office) -> None:
    office.sign(OLD)
    assert office.sandbox("id-ada", ADA.name).go("DELETE", OLD).code == "not_signed"
    assert office.sandbox("id-ada", ME.name).go("DELETE", OLD).code == "other_payer"
    assert "old-prices" in office.branches()


def test_what_the_settings_do_not_name_does_not_exist_for_the_agent(office: Office) -> None:
    agent = office.sandbox()
    assert agent.go("DELETE", "/repos/ada/shop").code == "not_allowed"
    assert agent.go("GET", "/user/repos").code == "not_allowed"
    office.sign(OLD)
    assert agent.go("DELETE", f"{OLD}?force=true").code == "query_not_allowed"
    assert agent.go("DELETE", OLD, b'{"also": "main"}').code == "body_not_allowed"
    assert office.branches() == ["main", "feature/login", "old-prices"]


def test_the_stand_in_answers_like_github(office: Office) -> None:
    def status(path: str, method: str = "GET", token: str = TOKEN) -> tuple[int, str]:
        request = urllib.request.Request(office.github + path, method=method)
        request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())["message"]

    assert status("/repos/ada/shop/branches", token="openshell:resolve:env:GITHUB_TOKEN") == (401, "Bad credentials")
    assert status("/repos/ada/other/branches") == (404, "Not Found")
    assert status("/repos/ada/shop/git/refs/heads/gone", "DELETE") == (422, "Reference does not exist")
    assert "Ada is fine" in status("/repos/ada/shop/issues/9/comments")[1]
    assert status("/repos/ada/shop/issues/7/comments") == (200, "[]")
