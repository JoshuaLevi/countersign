"""The guard at another service: open requests pass, a signed one passes once, nothing else leaves."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.guard.request_judge import OPEN, SIGNED, RequestGuard
from countersign.guard.requests import Asked, Forward
from countersign.verdicts import Refused

from .service_world import ADA, LOGIN, ME, OLD, ServiceWorld

pytestmark = pytest.mark.unit


class Door(ServiceWorld):
    """The world with the guard in front of the service."""

    def __init__(self, state: Path) -> None:
        super().__init__(state)
        self.guard = RequestGuard(self.settings, self.evidence, self.used)

    def go(self, method: str = "DELETE", path: str = LOGIN, sandbox: str = ME.sandbox, **parts: Any) -> Forward:
        asked = {"query": "", "headers": (), "body": b"", **parts}
        return self.guard.judge(ME, sandbox, Asked(method, path, **asked))

    def refused(self, *asked: Any, **parts: Any) -> str:
        with pytest.raises(Refused) as info:
            self.go(*asked, **parts)
        return info.value.code


@pytest.fixture
def door(tmp_path: Path) -> Door:
    return Door(tmp_path)


def test_what_is_open_passes_as_it_is(door: Door) -> None:
    listed = door.go("GET", "/repos/ada/shop/branches", query="per_page=100")
    told = door.go("POST", "/repos/ada/shop/issues/7/comments", body=b'{"body": "Done."}')
    assert [(one.kind, one.body, dict(one.headers)) for one in (listed, told)] == [(OPEN, None, {})] * 2


def test_nothing_leaves_without_a_signature_and_one_signature_is_one_request(door: Door) -> None:
    assert door.refused() == "not_signed"
    door.sign()
    sent = door.go()
    assert (sent.kind, sent.body) == (SIGNED, None)
    assert "phone of Me" in sent.said and "Delete the branch feature/login of ada/shop" in sent.said
    assert door.refused() == "already_used"
    door.sign()  # the same words at the same moment are the same yes
    assert door.refused() == "already_used"
    door.now += timedelta(seconds=30)
    door.sign(chunk_id="chunk-2")
    assert door.go().kind == SIGNED


def test_a_refused_request_does_not_use_up_the_yes(door: Door) -> None:
    door.sign()
    assert door.refused(query="force=1") == "query_not_allowed"
    assert door.refused(body=b"{}") == "body_not_allowed"
    assert door.refused(headers=(("x-http-method-override", "PATCH"),)) == "header_not_allowed"
    assert door.refused(sandbox=ADA.sandbox) == "other_sandbox"
    assert door.go().kind == SIGNED


def test_the_guard_does_not_trust_what_the_gateway_decided_earlier(door: Door) -> None:
    door.sign(phone=door.adas_phone)
    assert door.refused() == "unknown_key"
    door.sign()
    door.now += timedelta(seconds=601)
    assert door.refused() == "expired"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/repos/ada/shop"),
        ("PATCH", LOGIN),
        ("GET", "/repos/ada/shop"),
        ("GET", "/repos/ada/shop/branches/"),
        ("GET", "/repos/ada/../eve/branches"),
        ("DELETE", "/repos/ada/shop/git/refs/heads/feature%2Flogin"),
        ("DELETE", "/repos/ada/shop/git/refs/heads//feature/login"),
        ("delete", LOGIN),
    ],
)
def test_what_nobody_named_does_not_exist(door: Door, method: str, path: str) -> None:
    door.sign()
    assert door.refused(method, path) == "not_allowed"


def test_an_open_request_may_not_pretend_to_be_another_one(door: Door) -> None:
    override = (("x-http-method-override", "DELETE"),)
    assert door.refused("POST", "/repos/ada/shop/issues/7/comments", headers=override) == "header_not_allowed"


def test_a_yes_to_one_branch_is_not_a_yes_to_another(door: Door) -> None:
    door.sign(OLD)
    assert door.refused(path=LOGIN) == "not_signed"
    assert door.go(path=OLD).kind == SIGNED


def test_two_requests_at_the_same_moment_do_not_share_a_yes(door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    door.sign()
    monkeypatch.setattr(door.used, "used", lambda _: False)  # both looked before either was written down
    assert door.go().kind == SIGNED and door.refused() == "already_used"


def test_a_record_that_cannot_be_written_stops_the_request(door: Door) -> None:
    door.sign()
    (door.state / "used").write_text("not a folder")
    assert door.refused() == "storage_error"
