"""A running customer page with everything behind it, for the page's tests."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from countersign.enrolment import Devices
from countersign.history import CardHistory
from countersign.httpkit import make_server
from countersign.ledger import Ledger
from countersign.links import LinkStore
from countersign.payer.app import CustomerPage
from countersign.questions import QuestionDesk
from countersign.signing import Envelope, SoftwareSigner
from countersign.storage import QuestionStore
from tests.unit.factories import TENANT_A
from tests.unit.test_mandate_office import Office

from .serving import serving


def call(url: str, body: Any = None, origin: str = "") -> tuple[int, Any, Any]:
    """One request as the page's own script makes it: status, answer, headers."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if data:
        request.add_header("Content-Type", "application/json")
    if origin:
        request.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw, status, headers = response.read(), response.status, response.headers
    except urllib.error.HTTPError as exc:
        raw, status, headers = exc.read(), exc.code, exc.headers
    is_json = headers.get("Content-Type", "").startswith("application/json")
    return status, (json.loads(raw) if is_json else raw.decode()), headers


class Page(Office):
    base = ""

    def __init__(self, state: Path, **overrides: Any) -> None:
        super().__init__(state, **overrides)
        self.links = LinkStore(state / "links.json")
        self.token = self.links.page_token(TENANT_A.name)
        self.closed: list[tuple[str, str]] = []
        self.delivered: list[tuple[str, str]] = []
        self.visits: list[tuple[str, float]] = []  # what the browser asked for, and when it got its answer
        self.page = CustomerPage(
            settings=self.settings,
            links=self.links,
            devices=Devices(self.keys, Ledger(self.ledger_path), self.clock),
            approvals=self.service,
            office=self.office,
            history=CardHistory(self.payments, self.drafts, self.ledger_path, self.book),
            questions=QuestionDesk(
                store=QuestionStore(state / "questions"), pending=self.service.pending,
                deliver=lambda tenant, visit, text: self.delivered.append((visit, text)),
                ledger=Ledger(self.ledger_path), clock=self.clock,
            ),
            close_route=lambda tenant, approved: self.closed.append((tenant.name, approved.about)),
        )

    def visited(self, line: Mapping[str, Any]) -> None:
        self.visits.append((line["path"].rpartition("/")[2], time.monotonic()))

    def call(
        self, path: str, body: Any = None, token: str = "", origin: str = ""
    ) -> tuple[int, Any, Any]:
        where = path if path.startswith("/static") else f"/c/{token or self.token}{path}"
        return call(self.base + where, body, origin)

    def state_doc(self) -> dict[str, Any]:
        status, doc, _ = self.call("/state")
        assert status == 200
        return doc["data"]

    def shown_statement(self) -> str:
        """The bytes the page would have the device sign, as it received them."""
        return self.state_doc()["waiting"][0]["statement"]

    def invite(self) -> dict[str, str]:
        """What a set-up link brings along, and the six digits that the owner types."""
        made = self.links.new_invite(TENANT_A.name)
        return {"invite": made.code, "digits": made.digits}

    def enroll_phone(self) -> SoftwareSigner:
        phone = SoftwareSigner.generate()
        body = {"jwk": phone.public_jwk(), "label": "iPhone", **self.invite()}
        status, doc, _ = self.call("/enroll", body)
        assert status == 201 and doc["data"]["key_id"] == phone.key_id()
        return phone


def as_sent(envelope: Envelope) -> dict[str, str]:
    """An envelope as the page posts it: without naming the scheme."""
    return {name: value for name, value in envelope.to_dict().items() if name != "scheme"}


@contextmanager
def running(state: Path, port: int = 0, **overrides: Any) -> Iterator[Page]:
    page = Page(state, **overrides)
    server = make_server(("127.0.0.1", port), page.page.router(), max_body_bytes=65536, access_log=page.visited)
    with serving(server) as url:
        page.base = url
        yield page
