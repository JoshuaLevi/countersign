"""The payer page over real HTTP, with a software key playing the customer's phone."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from countersign.httpkit import make_server
from countersign.links import LinkStore
from countersign.payer.app import build_router, redact
from countersign.signing import SoftwareSigner, b64url_encode
from countersign.storage import PayerKeyStore
from tests.unit.factories import TENANT_A, make_order, make_settings, order_rule
from tests.unit.test_approvals import Desk, proposal

pytestmark = pytest.mark.integration


class Page:
    """A running payer page plus everything behind it."""

    def __init__(self, tmp_path: Path) -> None:
        self.desk = Desk(tmp_path)
        self.links = LinkStore(tmp_path / "links.json")
        self.closed: list[tuple[str, str, str]] = []
        self.token = self.links.page_token("customer-a")
        router = build_router(
            service=self.desk.service,
            settings=make_settings(tmp_path),
            links=self.links,
            keys=PayerKeyStore(tmp_path / "payers"),
            close_route=lambda tenant, approved, digest: self.closed.append(
                (tenant.name, approved.rule_name, digest)
            ),
        )
        self.server = make_server(("127.0.0.1", 0), router, max_body_bytes=65536)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, path: str, body: Any = None, token: str | None = None) -> tuple[int, Any, Any]:
        url = f"{self.base}/c/{token or self.token}{path}" if not path.startswith("/static") else self.base + path
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        if data:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                raw, status, headers = response.read(), response.status, response.headers
        except urllib.error.HTTPError as exc:
            raw, status, headers = exc.read(), exc.code, exc.headers
        is_json = headers.get("Content-Type", "").startswith("application/json")
        return status, (json.loads(raw) if is_json else raw.decode()), headers

    def enroll_phone(self) -> SoftwareSigner:
        phone = SoftwareSigner.generate()
        invite = self.links.new_invite("customer-a")
        status, doc, _ = self.call("/enroll", {"jwk": phone.public_jwk(), "label": "iPhone", "invite": invite})
        assert status == 201 and doc["data"]["key_id"] == phone.key_id()
        return phone


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    running = Page(tmp_path)
    thread = threading.Thread(
        target=running.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield running
    finally:
        running.server.shutdown()
        running.server.server_close()


def signed_body(phone: SoftwareSigner, statement_b64: str) -> dict[str, str]:
    envelope = phone.sign(_decode(statement_b64))
    return {"key_id": envelope.key_id, "statement": statement_b64,
            "signature": b64url_encode(envelope.signature)}


def _decode(text: str) -> bytes:
    from countersign.signing import b64url_decode

    return b64url_decode(text)


def test_page_and_assets_are_served_with_a_strict_content_policy(page: Page) -> None:
    status, html, headers = page.call("")
    assert status == 200 and "<title>Countersign</title>" in html
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "<script src=\"/static/page.js\"></script>" in html and "onclick" not in html
    assert page.call("/static/page.js")[0] == 200
    assert page.call("/static/page.css")[0] == 200
    assert page.call("/static/../app.py")[0] == 404


def test_wrong_link_reveals_nothing(page: Page) -> None:
    for path in ("", "/state"):
        status, doc, _ = page.call(path, token="A" * 43)
        assert status == 404 and doc["error"]["code"] == "not_found"


def test_state_shows_the_order_as_the_supplier_recorded_it(page: Page) -> None:
    page.desk.offer(make_order())
    status, doc, _ = page.call("/state")
    assert status == 200
    data = doc["data"]
    assert data["shop"] == "The shop" and data["customer"]["title"] == TENANT_A.title
    # The software device enrolled by the test desk is listed; no private material is.
    assert [d["label"] for d in data["devices"]] == ["customer phone"]
    order = data["orders"][0]
    statement = json.loads(_decode(order["statement"]))
    assert statement["order"]["total_minor"] == 8450
    assert statement["order"]["delivery_address"] == "Brightside Dental, 12 Dock Street"
    assert order["agent_note"] == "Order the laptop parts for ticket 1001."


def test_device_setup_needs_a_one_time_invite(page: Page) -> None:
    phone = SoftwareSigner.generate()
    body = {"jwk": phone.public_jwk(), "label": "iPhone"}
    assert page.call("/enroll", {**body, "invite": "made-up"})[0] == 403
    assert page.call("/enroll", body)[0] == 403
    invite = page.links.new_invite("customer-a")
    assert page.call("/enroll", {**body, "invite": invite})[0] == 201
    second = SoftwareSigner.generate()
    status, doc, _ = page.call("/enroll", {"jwk": second.public_jwk(), "label": "x", "invite": invite})
    assert status == 403 and doc["error"]["code"] == "invite_required"


def test_signing_on_the_phone_opens_exactly_that_order(page: Page) -> None:
    phone = page.enroll_phone()
    order = make_order()
    page.desk.offer(order)
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    status, doc, _ = page.call("/sign", signed_body(phone, statement))
    assert status == 200 and doc["data"]["chunk_id"] == "chunk-1"
    assert page.desk.gateway.approved == [("job-a", "chunk-1", "tok-1")]
    assert page.closed == [("customer-a", order_rule(order)["name"], order.digest())]


def test_signature_from_a_device_that_was_never_set_up_is_refused(page: Page) -> None:
    page.desk.offer(make_order())
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    status, doc, _ = page.call("/sign", signed_body(SoftwareSigner.generate(), statement))
    assert status == 409 and "not enrolled" in doc["error"]["message"]
    assert page.desk.gateway.approved == [] and page.closed == []


def test_garbage_in_the_sign_request_is_refused(page: Page) -> None:
    phone = page.enroll_phone()
    assert page.call("/sign", {"key_id": phone.key_id(), "statement": "AAAA", "signature": "AAAA"})[0] == 422
    assert page.call("/sign", ["not", "an", "object"])[0] == 422
    assert page.call("/sign", {"statement": 1})[0] == 422


def test_refusing_sends_the_reason_to_the_gateway(page: Page) -> None:
    page.desk.offer(make_order(quantity=40))
    reason = "I agreed to one set of pads"
    assert page.call("/reject", {"chunk_id": "chunk-1", "reason": reason})[0] == 200
    assert page.desk.gateway.rejected == [("job-a", "chunk-1", reason)]
    assert page.call("/reject", {"chunk_id": "chunk-1", "reason": ""})[0] == 422
    assert page.call("/reject", {"chunk_id": "../x", "reason": "r"})[0] == 422
    assert page.call("/reject", {"chunk_id": "chunk-1", "reason": "x" * 301})[0] == 422


def test_blocked_requests_are_listed_separately(page: Page) -> None:
    rule = order_rule(make_order())
    rule["endpoints"][0]["rules"][0]["allow"]["path"] = "/accounts/acct-a/orders/*"
    page.desk.gateway.items.append(proposal(rule))
    data = page.call("/state")[1]["data"]
    assert data["orders"] == [] and "no signature can approve" in data["blocked"][0]["reason"]


def test_access_log_never_contains_the_page_token(page: Page) -> None:
    assert redact(f"/c/{page.token}/state") == "/c/<token>/state"
    assert redact("/static/page.js") == "/static/page.js"
