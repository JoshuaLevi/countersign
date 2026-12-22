"""The standing permission on the customer page, over real HTTP."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from countersign.mandates import Mandate
from countersign.signing import SoftwareSigner, b64url_decode
from tests.unit.factories import FILTER, IGNITER, OTHER_PAYMENT_ID, TENANT_A, make_charge
from tests.unit.test_mandate_office import TERMS

from .payer_page import Page, as_sent, running

pytestmark = pytest.mark.integration
NONE = {"draft": None, "active": None, "problem": ""}


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    with running(tmp_path) as home:
        yield home


def asked(page: Page) -> Mandate:
    return page.office.draft(TENANT_A, **TERMS)


def sign_shown(page: Page, phone: SoftwareSigner) -> tuple[int, dict]:
    statement = page.state_doc()["mandate"]["draft"]["statement"]
    status, doc, _ = page.call("/mandate/sign", as_sent(phone.sign(b64url_decode(statement))))
    return status, doc


def test_nothing_is_shown_until_the_company_asks(page: Page) -> None:
    assert page.state_doc()["mandate"] == NONE


def test_a_draft_reaches_the_owner_as_the_exact_bytes_to_sign(page: Page) -> None:
    draft = asked(page)
    shown = page.state_doc()["mandate"]["draft"]
    assert b64url_decode(shown["statement"]) == draft.to_bytes()
    terms = json.loads(b64url_decode(shown["statement"]))
    assert (terms["daily_minor"], terms["monthly_minor"], terms["card"]) == (10_000, 25_000, "Visa ending 4242")
    assert shown["boundary"]["fingerprint"] == terms["boundary_sha256"][:12]
    assert page.state_doc()["mandate"]["active"] is None


def test_signing_on_the_phone_puts_it_in_force(page: Page) -> None:
    phone = page.enroll_phone()
    asked(page)
    status, doc = sign_shown(page, phone)
    assert status == 200 and doc["data"]["mandate_id"] == "m-test"
    mandate = page.state_doc()["mandate"]
    assert mandate["draft"] is None and mandate["active"]["left"] == "USD 250.00"


def test_a_device_that_was_never_set_up_cannot_sign_it(page: Page) -> None:
    asked(page)
    status, doc = sign_shown(page, SoftwareSigner.generate())
    assert status == 409 and "not set up" in doc["error"]["message"]
    assert page.state_doc()["mandate"]["active"] is None


def test_other_terms_than_the_ones_shown_are_refused(page: Page) -> None:
    phone = page.enroll_phone()
    wider = dataclasses.replace(asked(page), monthly_minor=9_000_000)
    status, doc, _ = page.call("/mandate/sign", as_sent(phone.sign(wider.to_bytes())))
    assert status == 409 and "not the standing permission that was shown" in doc["error"]["message"]


def test_garbage_in_the_sign_request_is_refused(page: Page) -> None:
    asked(page)
    status, doc, _ = page.call("/mandate/sign", {"key_id": "k", "statement": "!!", "signature": "??"})
    assert status == 422 and doc["error"]["code"] == "invalid_signature"


def test_declining_and_withdrawing(page: Page) -> None:
    phone = page.enroll_phone()
    asked(page)
    assert page.call("/mandate/decline", {})[1]["data"] == {"declined": True}
    assert page.state_doc()["mandate"] == NONE
    asked(page)
    sign_shown(page, phone)
    assert page.call("/mandate/withdraw", {})[1]["data"] == {"withdrawn": "m-test2"}
    assert page.state_doc()["mandate"] == NONE
    assert page.call("/mandate/withdraw", {})[1]["data"] == {"withdrawn": None}


def test_each_waiting_charge_says_whether_the_permission_covers_it(page: Page) -> None:
    phone = page.enroll_phone()
    asked(page)
    sign_shown(page, phone)
    page.propose(make_charge(FILTER), chunk_id="chunk-in")
    page.propose(make_charge(IGNITER, payment_id=OTHER_PAYMENT_ID), chunk_id="chunk-out", program="/usr/bin/curl")
    verdicts = {entry["chunk_id"]: entry["mandate"] for entry in page.state_doc()["waiting"]}
    assert verdicts["chunk-in"] == {"inside": True, "reasons": [], "by_itself": True}
    assert (verdicts["chunk-out"]["inside"], verdicts["chunk-out"]["by_itself"]) == (False, False)
    assert any("allowed in one day" in reason for reason in verdicts["chunk-out"]["reasons"])
    assert any("allowed in one month" in reason for reason in verdicts["chunk-out"]["reasons"])


def test_another_customers_link_cannot_touch_this_permission(page: Page) -> None:
    asked(page)
    for path in ("/mandate/decline", "/mandate/withdraw", "/mandate/sign"):
        assert page.call(path, {}, token="A" * 43)[0] == 404
    assert page.state_doc()["mandate"]["draft"] is not None
