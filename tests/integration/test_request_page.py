"""The page where somebody says yes or no to one request at another service, over real HTTP."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from countersign.enrolment import Devices
from countersign.httpkit import make_server
from countersign.ledger import Ledger
from countersign.links import LinkStore
from countersign.payer.request_page import RequestPage
from countersign.signing import SoftwareSigner, b64url_decode
from tests.unit.service_world import ADA, HOST, LOGIN, ME, request_rule
from tests.unit.test_request_approvals import NOTE, Desk
from tests.unit.worlds import CHUNK

from .payer_page import as_sent, call
from .serving import serving

pytestmark = pytest.mark.integration


class Page(Desk):
    base = ""

    def __init__(self, state: Path, **overrides: Any) -> None:
        super().__init__(state, **overrides)
        self.links = LinkStore(state / "links.json")
        self.closed: list[tuple[str, str]] = []
        self.page = RequestPage(
            settings=self.settings, links=self.links, approvals=self.service,
            devices=Devices(self.keys, Ledger(self.ledger_path), self.clock),
            close_route=lambda tenant, approved: self.closed.append((tenant.name, approved.about)),
        )  # fmt: skip

    def call(self, path: str, body: Any = None, tenant: str = ME.name) -> tuple[int, Any, Any]:
        where = path if path.startswith("/static") else f"/c/{self.links.page_token(tenant)}{path}"
        return call(self.base + where, body)

    def shown(self) -> dict[str, Any]:
        status, doc, _ = self.call("/state")
        assert status == 200
        return doc["data"]


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    home = Page(tmp_path)
    with serving(make_server(("127.0.0.1", 0), home.page.router(), max_body_bytes=65536)) as url:
        home.base = url
        yield home


def test_the_page_brings_only_what_it_needs(page: Page) -> None:
    status, html, headers = page.call("")
    assert status == 200 and "default-src 'none'" in headers["Content-Security-Policy"]
    scripts = re.findall(r'src="/static/([a-z.]+)"', html)
    assert scripts == ["passkey.js", "shared.js", "request.js"]
    assert all(page.call(f"/static/{name}")[0] == 200 for name in scripts)
    own = page.call("/static/request.js")[1]
    # What was done is said by shared.js, where only a yes is green. And there is no card here.
    assert "notify(" not in own and "innerHTML" not in own
    assert "card" not in re.sub(r'id="card"|view\.card', "", html + own)


def test_what_is_asked_stands_there_in_the_words_of_the_settings(page: Page) -> None:
    page.propose(note=NOTE)
    data = page.shown()
    assert (data["company"], data["customer"], data["service"]) == (
        "My own agent", {"name": "me", "title": "Me"}, HOST,
    )  # fmt: skip
    (entry,) = data["waiting"]
    signed = json.loads(b64url_decode(entry["statement"]))
    assert (signed["says"], signed["route"]["path"]) == ("Delete the branch feature/login of ada/shop", LOGIN)
    assert entry["agent_note"] == NOTE and [device["label"] for device in data["devices"]] == ["phone of Me"]


def test_a_yes_opens_the_route_and_somebody_closes_it(page: Page) -> None:
    page.propose()
    status, doc, _ = page.call("/sign", as_sent(page.phone.sign(b64url_decode(page.shown()["waiting"][0]["statement"]))))
    assert (status, doc["data"]["chunk_id"]) == (200, CHUNK)
    assert page.closed == [(ME.name, page.statement().about)] and page.shown()["waiting"] == []


def test_a_no_is_told_to_the_agent(page: Page) -> None:
    page.propose()
    status, _, _ = page.call("/reject", {"chunk_id": CHUNK, "reason": "I still work on that one"})
    assert status == 200 and page.gateway.rejected == [(ME.sandbox, CHUNK, "I still work on that one")]


def test_nobody_else_can_say_yes(page: Page) -> None:
    page.propose()
    statement = b64url_decode(page.shown()["waiting"][0]["statement"])
    status, doc, _ = page.call("/sign", as_sent(page.adas_phone.sign(statement)))
    assert status == 409 and "not set up" in doc["error"]["message"]
    status, doc, _ = page.call("/sign", as_sent(page.phone.sign(statement)), tenant=ADA.name)
    assert status == 409 and page.gateway.approved == []


def test_more_than_one_request_shows_up_as_blocked(page: Page) -> None:
    page.gateway.offer(request_rule("/repos/ada/shop/git/refs/heads/**"), ME.sandbox, CHUNK, "saves time")
    data = page.shown()
    assert data["waiting"] == [] and "no signature can approve this" in data["blocked"][0]["reason"]


def test_a_device_is_set_up_with_the_link_and_the_digits(page: Page) -> None:
    made, phone = page.links.new_invite(ME.name), SoftwareSigner.generate()
    body = {"jwk": phone.public_jwk(), "label": "iPhone", "invite": made.code}
    assert page.call("/enroll", {**body, "digits": "000 000" if made.digits != "000000" else "111 111"})[0] == 403
    assert page.call("/enroll", {**body, "digits": made.digits})[0] == 201
    assert [device["label"] for device in page.shown()["devices"]] == ["phone of Me", "iPhone"]


def test_there_is_nothing_about_money_here(page: Page) -> None:
    for path in ("/history", "/mandate/withdraw", "/question"):
        assert page.call(path)[0] in (404, 405)
