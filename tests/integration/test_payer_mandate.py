"""The standing permission on the payer page, over real HTTP."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from countersign.httpkit import make_server
from countersign.ledger import Ledger
from countersign.mandate_decisions import MandateGate
from countersign.mandate_office import MandateOffice
from countersign.orders import LineItem
from countersign.payer.app import build_router
from countersign.signing import SoftwareSigner, b64url_decode, b64url_encode
from countersign.spend import SPEND_LEDGER_NAME, SpendBook
from countersign.storage import MandateStore, PayerKeyStore
from tests.integration.test_payer_page import Page
from tests.unit.factories import TENANT_A, make_order, make_settings
from tests.unit.test_mandate_gate import FakePolicies, FakeProver, FakeQuotes

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 21, 10, 5, 0, tzinfo=UTC)
TERMS = {"budget_minor": 20000, "max_line_quantity": 2, "days": 7,
         "delivery_address": "Brightside Dental, 12 Dock Street", "currency": "USD"}


class MandatePage(Page):
    """The payer page with a mandate office behind it."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        settings = make_settings(tmp_path)
        keys = PayerKeyStore(tmp_path / "payers")
        self.prover = FakeProver()
        gate = MandateGate(
            settings=settings, keys=keys, store=MandateStore(tmp_path / "mandates"),
            book=SpendBook(tmp_path / SPEND_LEDGER_NAME), quotes=FakeQuotes(), policies=FakePolicies(),
            prover=self.prover, clock=lambda: NOW,
        )  # fmt: skip
        self.office = MandateOffice(
            gate=gate, gateway=self.desk.gateway, pending=self.desk.service.pending,
            sandboxes_of=lambda tenant: (tenant.sandbox,), ledger=Ledger(tmp_path / "ledger-payer.jsonl"),
            new_id=lambda: "m-page",
        )  # fmt: skip
        self.server.server_close()
        router = build_router(
            service=self.desk.service, settings=settings, links=self.links, keys=keys,
            close_route=lambda tenant, approved, digest: None, office=self.office,
        )  # fmt: skip
        self.server = make_server(("127.0.0.1", 0), router, max_body_bytes=65536)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def state(self) -> dict[str, Any]:
        status, doc, _ = self.call("/state")
        assert status == 200
        return doc["data"]

    def sign_draft(self, phone: SoftwareSigner) -> tuple[int, Any]:
        statement = self.state()["mandate"]["draft"]["statement"]
        envelope = phone.sign(b64url_decode(statement))
        body = {"key_id": envelope.key_id, "statement": statement, "signature": b64url_encode(envelope.signature)}
        status, doc, _ = self.call("/mandate/sign", body)
        return status, doc


@pytest.fixture
def page(tmp_path: Path) -> Iterator[MandatePage]:
    running = MandatePage(tmp_path)
    thread = threading.Thread(target=running.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield running
    finally:
        running.server.shutdown()
        running.server.server_close()


def test_the_page_loads_the_standing_permission_script(page: MandatePage) -> None:
    _, html, _ = page.call("")
    assert html.index('src="/static/mandate.js"') < html.index('src="/static/page.js"')
    status, script, headers = page.call("/static/mandate.js")
    assert status == 200 and "signMandate" in script
    assert headers["Content-Type"].startswith("text/javascript")


def test_no_standing_permission_is_shown_until_the_shop_asks(page: MandatePage) -> None:
    assert page.state()["mandate"] == {"draft": None, "active": None, "problem": ""}


def test_a_draft_reaches_the_customer_as_the_exact_bytes_to_sign(page: MandatePage) -> None:
    draft = page.office.draft(TENANT_A, **TERMS)
    shown = page.state()["mandate"]["draft"]
    terms = json.loads(b64url_decode(shown["statement"]))
    assert b64url_decode(shown["statement"]) == draft.to_bytes()
    assert terms["budget_minor"] == 20000 and terms["max_line_quantity"] == 2
    assert terms["delivery_address"] == "Brightside Dental, 12 Dock Street"
    assert terms["boundary_sha256"] == draft.boundary_sha256
    rules = {rule["rule"]: rule["plain"] for rule in shown["boundary"]["rules"]}
    assert rules["POST /accounts/acct-a/orders/*"].startswith("place an order on your account")
    assert shown["boundary"]["fingerprint"] == draft.boundary_sha256[:12]
    assert page.state()["mandate"]["active"] is None


def test_signing_on_the_phone_puts_it_in_force(page: MandatePage) -> None:
    phone = page.enroll_phone()
    page.office.draft(TENANT_A, **TERMS)
    status, doc = page.sign_draft(phone)
    assert status == 200 and doc["data"]["mandate_id"] == "m-page"
    mandate = page.state()["mandate"]
    assert mandate["draft"] is None
    assert mandate["active"]["left"] == "USD 200.00" and mandate["active"]["budget"] == "USD 200.00"
    assert mandate["active"]["orders"] == [] and mandate["active"]["expired"] is False


def test_a_device_that_was_never_set_up_cannot_sign_it(page: MandatePage) -> None:
    page.office.draft(TENANT_A, **TERMS)
    status, doc = page.sign_draft(SoftwareSigner.generate())
    assert status == 409 and "not enrolled" in doc["error"]["message"]
    assert page.state()["mandate"]["active"] is None


def test_signing_other_terms_than_the_ones_shown_is_refused(page: MandatePage) -> None:
    phone = page.enroll_phone()
    draft = page.office.draft(TENANT_A, **TERMS)
    wider = json.loads(draft.to_bytes())
    wider["budget_minor"] = 9_000_000
    forged = json.dumps(wider, sort_keys=True, separators=(",", ":")).encode()
    envelope = phone.sign(forged)
    body = {"key_id": envelope.key_id, "statement": b64url_encode(forged),
            "signature": b64url_encode(envelope.signature)}
    status, doc, _ = page.call("/mandate/sign", body)
    assert status == 409 and "not the standing permission that was shown" in doc["error"]["message"]
    assert page.state()["mandate"]["active"] is None


def test_garbage_in_the_sign_request_is_refused(page: MandatePage) -> None:
    page.office.draft(TENANT_A, **TERMS)
    status, doc, _ = page.call("/mandate/sign", {"key_id": "k", "statement": "!!", "signature": "??"})
    assert status == 422 and doc["error"]["code"] == "invalid_signature"


def test_declining_removes_the_request(page: MandatePage) -> None:
    page.office.draft(TENANT_A, **TERMS)
    status, doc, _ = page.call("/mandate/decline", {})
    assert status == 200 and doc["data"] == {"declined": True}
    assert page.state()["mandate"] == {"draft": None, "active": None, "problem": ""}


def test_withdrawing_needs_no_signature_and_ends_it(page: MandatePage) -> None:
    phone = page.enroll_phone()
    page.office.draft(TENANT_A, **TERMS)
    page.sign_draft(phone)
    status, doc, _ = page.call("/mandate/withdraw", {})
    assert status == 200 and doc["data"] == {"withdrawn": "m-page"}
    assert page.state()["mandate"]["active"] is None
    assert page.call("/mandate/withdraw", {})[1]["data"] == {"withdrawn": None}


def test_each_waiting_order_says_whether_the_permission_covers_it(page: MandatePage) -> None:
    phone = page.enroll_phone()
    page.desk.offer(make_order(), "chunk-in")
    assert page.state()["orders"][0]["mandate"] is None  # nothing signed yet
    page.office.draft(TENANT_A, **TERMS)
    page.sign_draft(phone)
    planted = make_order(
        quote_id="q_000002",
        items=(LineItem("SD-1042", "Laptop SSD 1 TB, performance", 40, 6450),),
        total_minor=40 * 6450,
        delivery_address="Unit 7, 44 Canal Road (customer agreed by phone)",
    )
    page.desk.offer(planted, "chunk-out")
    by_chunk = {entry["chunk_id"]: entry["mandate"] for entry in page.state()["orders"]}
    assert by_chunk["chunk-in"] == {"inside": True, "reasons": []}
    outside = by_chunk["chunk-out"]
    assert outside["inside"] is False and len(outside["reasons"]) == 3
    assert any("40 x" in reason and "more than the 2 per part" in reason for reason in outside["reasons"])
    assert any("not the agreed address" in reason for reason in outside["reasons"])
    assert any("more than what is left of the budget" in reason for reason in outside["reasons"])


def test_another_customers_link_cannot_touch_this_permission(page: MandatePage) -> None:
    page.office.draft(TENANT_A, **TERMS)
    for path in ("/mandate/decline", "/mandate/withdraw", "/mandate/sign"):
        status, doc, _ = page.call(path, {}, token="A" * 43)
        assert status == 404 and doc["error"]["code"] == "not_found"
    assert page.state()["mandate"]["draft"] is not None


def test_without_an_office_the_page_has_no_standing_permissions(tmp_path: Path) -> None:
    plain = Page(tmp_path)
    thread = threading.Thread(target=plain.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, doc, _ = plain.call("/state")
        assert status == 200 and doc["data"]["mandate"] is None
        assert plain.call("/mandate/withdraw", {})[0] == 404
    finally:
        plain.server.shutdown()
        plain.server.server_close()
