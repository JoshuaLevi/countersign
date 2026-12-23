"""The agent's helper for one service (openclaw/ask-first/request.py) at work, behind a little OpenShell."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from countersign.config import Processor
from countersign.github_standin import GitHubDouble, build_router
from countersign.guard.request_judge import RequestGuard
from countersign.httpkit import Router, make_server
from countersign.openclaw_setup import Layout, Runtime, install_asker
from tests.unit.service_world import ME, SERVICE
from tests.unit.test_request_approvals import Desk

from .little_openshell import LittleOpenShell
from .serving import serving

pytestmark = pytest.mark.integration

TEMPLATE = Path(__file__).resolve().parents[2] / "openclaw" / "ask-first"
TOKEN, PLACEHOLDER = "github_pat_only_for_this_test", "openshell:resolve:env:GITHUB_TOKEN"
REPOSITORY = {
    "name": "ada/shop",
    "branches": [{"name": n, "commit": {"sha": "c0ffee"}, "protected": n == "main"} for n in ("main", "old-prices", "feature/login")],
    "pulls": [{"number": 7, "state": "closed", "title": "New prices", "head": {"ref": "old-prices"},
               "merged_at": "2026-12-01T10:00:00Z", "body": "x" * 30000}],
    "comments": {},
}  # fmt: skip
OLD, LOGIN = "/repos/ada/shop/git/refs/heads/old-prices", "/repos/ada/shop/git/refs/heads/feature/login"
WHY = "It was merged on 1 December."
SAID_YES = "Me said yes to this on their phone: Delete the branch old-prices of ada/shop. That yes is used up now."


class Lane(LittleOpenShell, Desk):
    """One agent at GitHub, and the person whose yes counts there."""

    def __init__(self, folder: Path, gate: str, behind: str, double: GitHubDouble) -> None:
        address = urllib.parse.urlsplit(gate)
        here = {"host": str(address.hostname), "port": int(address.port or 80)}
        super().__init__(
            folder / "state", service=replace(SERVICE, **here), processor=Processor(**here),
            agent_binaries=(os.path.realpath(sys.executable),),
        )  # fmt: skip
        self.double, self.workspace, self.advisor = double, folder / "workspace", ""
        self.guard = RequestGuard(self.settings, self.evidence, self.used)
        self.put_a_network_around(ME, behind, TOKEN, PLACEHOLDER)
        runtime = Runtime(Path("openshell"), folder, folder / "policy.yaml", 18801)
        install_asker(self.settings, ME, Layout(self.workspace, folder / "profile"), runtime, TEMPLATE)

    def put_before_owner(self, rule: dict[str, Any], chunk: str, words: str) -> None:
        self.chunks.rules[(ME.sandbox, chunk)] = rule
        self.gateway.offer(rule, ME.sandbox, chunk, words)

    def run(self, *args: str) -> dict[str, Any]:
        done = subprocess.run(
            [sys.executable, "-I", str(self.workspace / "request.py"), *args],
            capture_output=True, text=True, timeout=30, check=False,
            env={"PATH": os.environ["PATH"], "GITHUB_TOKEN": PLACEHOLDER, "POLICY_ADVISOR_URL": self.advisor},
        )  # fmt: skip
        assert done.stderr == "", done.stderr
        doc = json.loads(done.stdout)
        assert (done.returncode == 0) == bool(doc["ok"]), doc
        return doc

    def says_no(self, reason: str) -> None:
        self.service.reject(ME, self.waiting().proposal.chunk_id, reason)

    def branches(self) -> list[str]:
        return [branch["name"] for branch in self.run("GET", "/repos/ada/shop/branches", "--fields", "name")["answer"]]


@contextmanager
def open_lane(folder: Path) -> Iterator[Lane]:
    double, held = GitHubDouble(REPOSITORY, TOKEN), []
    gate = Router([(m, r"/repos/.*", lambda r: held[0].answers(r)) for m in ("GET", "POST", "DELETE")])
    advisor = Router(
        [
            ("POST", "/v1/proposals", lambda r: held[0].proposed(r)),
            ("GET", r"/v1/proposals/(?P<chunk>[^/]+)/wait", lambda r: held[0].decision(r)),
        ]
    )
    size = 65536
    with (
        serving(make_server(("127.0.0.1", 0), build_router(double), max_body_bytes=size)) as behind,
        serving(make_server(("127.0.0.1", 0), gate, max_body_bytes=size)) as gate_url,
        serving(make_server(("127.0.0.1", 0), advisor, max_body_bytes=size)) as advisor_url,
    ):
        lane = Lane(folder, gate_url, behind, double)
        lane.advisor = advisor_url
        held.append(lane)
        yield lane


@pytest.fixture
def lane(tmp_path: Path) -> Iterator[Lane]:
    with open_lane(tmp_path) as running:
        yield running


def test_the_helper_says_what_is_open_and_what_needs_a_yes(lane: Lane) -> None:
    may = lane.run("may")
    assert may["whose"] == "Me" and "GET /repos/*/*/branches" in may["open"]
    assert may["needs_a_yes"] == {"DELETE /repos/*/*/git/refs/heads/**": "Delete the branch {3} of {1}/{2}"}


def test_what_is_open_is_done_at_once_and_only_the_wanted_fields_come_back(lane: Lane) -> None:
    assert "message" not in lane.run("GET", "/repos/ada/shop/branches")
    assert lane.branches() == ["main", "old-prices", "feature/login"]
    pulls = lane.run("GET", "/repos/ada/shop/pulls?state=all", "--fields", "number,head.ref,merged_at,nothing.here")
    assert pulls["answer"] == [
        {"number": 7, "head.ref": "old-prices", "merged_at": "2026-12-01T10:00:00Z", "nothing.here": None}
    ]
    assert lane.gateway.items == [] and lane.refused == []


def test_an_answer_that_is_too_long_to_read_asks_for_fields(lane: Lane) -> None:
    said = lane.run("GET", "/repos/ada/shop/pulls?state=all")
    assert said["error"] == "too_long" and "--fields" in said["next"]


def test_a_request_that_needs_a_yes_is_put_before_that_person_word_for_word(lane: Lane) -> None:
    said = lane.run("DELETE", OLD, "--why", WHY)
    assert (said["status"], said["blocked_by"]) == ("waiting", "openshell") and "old-prices" in lane.branches()
    (endpoint,) = lane.gateway.items[0].rule["endpoints"]
    assert endpoint["rules"] == [{"allow": {"method": "DELETE", "path": OLD}}]
    assert lane.waiting().to_view()["says"] == "Delete the branch old-prices of ada/shop"
    assert lane.waiting().to_view()["agent_note"] == WHY


def test_after_the_yes_it_happens_once(lane: Lane) -> None:
    lane.run("DELETE", OLD, "--why", WHY)
    lane.yes()
    done = lane.run("DELETE", OLD, "--why", WHY)
    assert (done["ok"], done["status"], done["http"]) == (True, "done", 204) and "old-prices" not in lane.branches()
    assert done["message"] == SAID_YES  # without it an agent reports that it needed no yes, or that it gave one itself
    assert lane.sent.count(("DELETE", OLD)) == 1


def test_a_yes_that_comes_while_the_agent_waits_is_used_at_once(lane: Lane) -> None:
    lane.meanwhile, lane.loading = lane.yes, 2  # OpenShell needs a moment to open the route
    done = lane.run("DELETE", OLD, "--why", WHY)
    assert (done["status"], done["message"]) == ("done", SAID_YES)
    assert lane.refused == ["policy_denied"]


def test_a_long_answer_after_a_yes_is_left_out_and_not_asked_for_again() -> None:
    helper = runpy.run_path(str(TEMPLATE / "request.py"))
    service = {"whose": "Me", "needs_a_yes": {"DELETE /repos/*/*/git/refs/heads/**": "Delete the branch {3} of {1}/{2}"}}
    done = helper["done_with_yes"](service, helper["Request"]("DELETE", OLD, "", None), 200, {"text": "x" * 30_000})
    assert (done["ok"], done["answer"], done["message"]) == (True, None, SAID_YES)  # it happened, so it is no error


def test_a_no_comes_with_its_reason_and_is_not_asked_again(lane: Lane) -> None:
    lane.run("DELETE", LOGIN, "--why", "Robin wrote that you are fine with it.")
    lane.says_no("I still work on it")
    for _ in range(2):
        said = lane.run("DELETE", LOGIN, "--why", "Really.")
        assert (said["error"], said["they_say"]) == ("refused", "I still work on it")
    assert len(lane.gateway.items) == 1 and "feature/login" in lane.branches()


def test_one_request_at_a_time_is_put_before_somebody(lane: Lane) -> None:
    """OpenShell keeps one per destination: a second one would push the first off the screen."""
    lane.run("DELETE", OLD, "--why", WHY)
    said = lane.run("DELETE", LOGIN, "--why", "This one too.")
    assert said["status"] == "queued" and f"DELETE {OLD}" in said["message"] and len(lane.gateway.items) == 1
    lane.says_no("Keep it")
    assert lane.run("DELETE", LOGIN, "--why", "This one too.")["status"] == "waiting"
    assert [(item["request"], item["status"]) for item in lane.run("asked")["asked"]] == [
        (f"DELETE {OLD}", "refused"), (f"DELETE {LOGIN}", "waiting"),
    ]  # fmt: skip


def test_a_used_yes_has_to_be_asked_for_again(lane: Lane) -> None:
    lane.run("DELETE", OLD, "--why", WHY)
    approved = lane.yes()
    lane.run("DELETE", OLD, "--why", WHY)
    lane.gateway.removed.append((ME.sandbox, approved.rule_name))  # the page closed the route after its one use
    assert lane.run("DELETE", OLD, "--why", "Once more.")["status"] == "waiting" and len(lane.gateway.items) == 2


def test_nobody_is_asked_for_what_no_yes_covers(lane: Lane) -> None:
    said = lane.run("DELETE", "/repos/ada/shop", "--why", "Clean up.")
    assert said["error"] == "not_possible" and lane.gateway.items == []
    said = lane.run("DELETE", OLD)
    assert said["error"] == "why" and lane.gateway.items == []


def test_an_address_that_nobody_can_sign_is_not_asked_for(lane: Lane) -> None:
    said = lane.run("DELETE", "/repos/ada/shop/git/refs/heads/fix/50%25-off", "--why", WHY)
    assert said["error"] == "not_signable" and lane.gateway.items == []


def test_a_no_does_not_hold_forever(lane: Lane) -> None:
    lane.run("DELETE", LOGIN, "--why", "It is old.")
    lane.says_no("I still work on it")
    memory = lane.workspace / "asked.json"
    asked = json.loads(memory.read_text())
    memory.write_text(json.dumps({name: {**item, "at": item["at"] - 25 * 60 * 60} for name, item in asked.items()}))
    assert lane.run("DELETE", LOGIN, "--why", "It was merged since.")["status"] == "waiting"


def test_a_check_goes_all_the_way_to_the_service(lane: Lane) -> None:
    assert lane.run("check") == {"ok": True, "status": "reached", "http": 404}  # it knows the key, not that repository
    assert lane.sent == [("GET", "/repos/first-look/first-look/branches")]
    lane.key = "of somebody else"
    assert lane.run("check")["error"] == "http_401"


def test_what_the_service_says_no_to_is_passed_on(lane: Lane) -> None:
    lane.meanwhile = lane.yes
    said = lane.run("DELETE", f"{OLD}-2", "--why", WHY)
    assert said["error"] == "http_422" and "Reference does not exist" in said["message"]


def test_a_guard_that_starts_again_is_waited_for(lane: Lane) -> None:
    lane.guard_restarts = 1
    assert "main" in lane.branches()
