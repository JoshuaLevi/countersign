"""Whose yes it is sees one request in plain words, signs or refuses it, and the route closes again."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from countersign.approval_desk import ApprovalError, Counter
from countersign.ledger import Ledger, verify
from countersign.request_approvals import PendingRequest, RequestApprovals
from countersign.request_statements import RequestStatement
from countersign.signing import SoftwareSigner, b64url_decode

from .service_world import ADA, HOST, LOGIN, ME, OLD, ServiceWorld, request_rule
from .test_decisions import PYPI
from .worlds import CHUNK, TOKEN

pytestmark = pytest.mark.unit

NOTE = "Ada wrote that this branch can go."


class Desk(ServiceWorld):
    def __init__(self, state: Path, **overrides: Any) -> None:
        super().__init__(state, **overrides)
        self.ledger_path = state / "ledger-payer.jsonl"
        self.waits: list[float] = []
        self.let_through = ""  # when the guard last let this request out, as its log says
        counter = Counter(
            settings=self.settings, gateway=self.gateway, keys=self.keys, signatures=self.signatures,
            ledger=Ledger(self.ledger_path), sandboxes_of=lambda tenant: (tenant.sandbox,), clock=self.clock,
            sleep=self.pause,
        )  # fmt: skip
        self.service = RequestApprovals(counter, let_through=lambda _: self.let_through)

    def pause(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += timedelta(seconds=seconds)

    def waiting(self) -> PendingRequest:
        (item,), refused = self.service.pending(ME)
        assert refused == ()
        return item

    def yes(self, phone: SoftwareSigner | None = None) -> Any:
        return self.service.submit(ME, (phone or self.phone).sign(self.waiting().statement.to_bytes()))

    def records(self) -> list[tuple[str, dict[str, Any]]]:
        entries = [json.loads(line) for line in self.ledger_path.read_text().splitlines()]
        return [(entry["kind"], entry["record"]) for entry in entries]


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def test_the_words_and_the_address_are_in_what_is_signed_and_the_note_is_not(desk: Desk) -> None:
    desk.propose(note=NOTE)
    view = desk.waiting().to_view()
    shown = RequestStatement.from_bytes(b64url_decode(view["statement"]))
    assert shown.says == view["says"] == "Delete the branch feature/login of ada/shop"
    assert view["route"] == f"DELETE {HOST}{LOGIN}" and shown.route.path == LOGIN
    assert (shown.chunk_id, shown.review_token) == (CHUNK, TOKEN)
    assert view["agent_note"] == NOTE and NOTE.encode() not in b64url_decode(view["statement"])


def test_a_signature_opens_exactly_that_route_and_is_on_record(desk: Desk) -> None:
    rule = desk.propose()
    approved = desk.yes()
    assert desk.gateway.approved == [(ME.sandbox, CHUNK, TOKEN)]
    assert (approved.rule_name, approved.policy_version, approved.about) == (rule["name"], 7, desk.statement().about)
    ((kind, record),) = desk.records()
    assert (kind, record["tenant"], record["says"]) == (
        "request_signature", "me", "Delete the branch feature/login of ada/shop",
    )  # fmt: skip
    assert {"scheme", "key_id", "statement", "signature", "chunk_id", "request_id"} <= set(record)
    assert verify(desk.ledger_path).ok and desk.service.pending(ME) == ((), ())


def test_someone_elses_phone_opens_nothing(desk: Desk) -> None:
    desk.propose()
    with pytest.raises(ApprovalError, match="not set up"):
        desk.yes(desk.adas_phone)
    assert desk.gateway.approved == []


def test_a_signature_for_something_that_no_longer_waits(desk: Desk) -> None:
    desk.propose()
    signed = desk.phone.sign(desk.waiting().statement.to_bytes())
    desk.gateway.reject(ME.sandbox, CHUNK, "too late")
    with pytest.raises(ApprovalError, match="no longer waiting"):
        desk.service.submit(ME, signed)


def test_a_signature_about_another_request_is_not_filed(desk: Desk) -> None:
    desk.propose(LOGIN)
    with pytest.raises(ApprovalError, match="another request"):
        desk.service.submit(ME, desk.phone.sign(desk.statement(OLD).to_bytes()))
    assert desk.signatures.get(desk.statement(OLD).about) is None


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"now_later": 601}, "expired"),
        ({"tenant": ADA}, "belongs to someone else"),
        ({"sandbox": ADA.sandbox}, "no longer waiting"),
        ({"says": "Look at a branch"}, "other words"),
    ],
)
def test_what_is_signed_has_to_be_what_was_shown(desk: Desk, change: dict[str, Any], problem: str) -> None:
    desk.propose()
    later = change.pop("now_later", 0)
    signed = desk.phone.sign(desk.statement(**change).to_bytes())
    desk.now += timedelta(seconds=later)
    with pytest.raises(ApprovalError, match=problem):
        desk.service.submit(ME, signed)
    assert desk.gateway.approved == []


def test_more_than_one_request_at_a_time_cannot_be_signed(desk: Desk) -> None:
    wide = request_rule("/repos/ada/shop/git/refs/heads/**")
    desk.gateway.offer(wide, ME.sandbox, CHUNK, "so I do not have to ask each time")
    signable, (refused,) = desk.service.pending(ME)
    assert signable == () and "no signature can approve this" in refused.reason
    assert refused.to_view()["agent_note"] == "so I do not have to ask each time"


def test_other_hosts_are_nobodys_business_here(desk: Desk) -> None:
    desk.gateway.offer({"name": "docs", "endpoints": [PYPI]}, ME.sandbox, CHUNK, "")
    assert desk.service.pending(ME) == ((), ())


def test_a_no_reaches_the_agent_with_its_reason(desk: Desk) -> None:
    desk.propose()
    desk.service.reject(ME, CHUNK, "I still work on that one")
    assert desk.gateway.rejected == [(ME.sandbox, CHUNK, "I still work on that one")]
    ((kind, record),) = desk.records()
    assert (kind, record["says"]) == ("request_rejection", "Delete the branch feature/login of ada/shop")
    assert record["reason"] == "I still work on that one"


def test_the_route_closes_shortly_after_its_one_use(desk: Desk) -> None:
    desk.propose()
    approved = desk.yes()
    desk.let_through = (desk.now + timedelta(seconds=2)).isoformat()
    assert desk.service.close_route(ME, approved) == "used"
    assert desk.gateway.removed == [(ME.sandbox, "ask_1")] and sum(desk.waits) < 10
    assert desk.records()[-1][0] == "route_closed" and desk.records()[-1][1]["outcome"] == "used"


def test_an_unused_route_closes_when_its_time_is_up(desk: Desk) -> None:
    desk.propose()
    approved = desk.yes()
    desk.let_through = (desk.now - timedelta(minutes=5)).isoformat()  # an earlier yes for the same branch
    assert desk.service.close_route(ME, approved) == "expired"
    assert 120 <= sum(desk.waits) <= 125


def test_a_yes_that_crosses_another_route_is_asked_once_more(desk: Desk) -> None:
    desk.propose()
    signed = desk.phone.sign(desk.waiting().statement.to_bytes())
    desk.gateway.rules_changed("a newer token")
    with pytest.raises(ApprovalError, match="Please approve this once more"):
        desk.service.submit(ME, signed)
    desk.yes()
    assert desk.gateway.approved == [(ME.sandbox, CHUNK, "a newer token")]


def test_a_gateway_in_trouble_is_said_out_loud(desk: Desk) -> None:
    desk.propose()
    approved = desk.yes()
    desk.gateway.down = True
    with pytest.raises(ApprovalError, match="could not be closed"):
        desk.service.close_route(ME, approved)
    with pytest.raises(ApprovalError, match="could not list"):
        desk.service.pending(ME)
