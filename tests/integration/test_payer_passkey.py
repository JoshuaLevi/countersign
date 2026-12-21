"""The payer page with a passkey: the customer's own device checks a person before it signs."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from countersign.passkeys import (
    FLAG_USER_PRESENT,
    SCHEME_PASSKEY,
    SoftwarePasskey,
    binding_for_origin,
)
from countersign.signing import b64url_decode, b64url_encode, jwk_thumbprint
from countersign.storage import PayerKeyStore
from tests.integration.test_payer_mandate import TERMS, MandatePage
from tests.integration.test_payer_page import Page
from tests.unit.factories import TENANT_A, make_order

pytestmark = pytest.mark.integration

ORIGIN = "http://localhost:18991"  # the default address of the page; see Settings.passkey_origins
CREDENTIAL = "Y3JlZGVudGlhbC0x"


def new_passkey(origin: str = ORIGIN) -> SoftwarePasskey:
    return SoftwarePasskey.generate(binding_for_origin(origin, credential_id=CREDENTIAL))


def key_id(passkey: SoftwarePasskey) -> str:
    jwk = passkey.public_jwk()
    return jwk_thumbprint(jwk["x"], jwk["y"])


def post(page: Page, path: str, body: Any, origin: str | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        f"{page.base}/c/{page.token}{path}", data=json.dumps(body).encode(), method="POST"
    )
    request.add_header("Content-Type", "application/json")
    if origin:
        request.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def enroll_body(passkey: SoftwarePasskey, invite: str, origin: str = ORIGIN) -> dict[str, Any]:
    return {
        "jwk": passkey.public_jwk(),
        "label": "iPhone",
        "invite": invite,
        "passkey": {"credential_id": CREDENTIAL, "origin": origin},
    }


def enroll(page: Page) -> SoftwarePasskey:
    passkey = new_passkey()
    invite = page.links.new_invite("customer-a")
    status, doc = post(page, "/enroll", enroll_body(passkey, invite), origin=ORIGIN)
    assert status == 201 and doc["data"]["key_id"] == key_id(passkey)
    return passkey


def signed_body(passkey: SoftwarePasskey, statement_b64: str, **overrides: Any) -> dict[str, str]:
    assertion = passkey.assert_statement(b64url_decode(statement_b64), **overrides)
    return {
        "key_id": key_id(passkey),
        "statement": statement_b64,
        "signature": b64url_encode(assertion.signature),
        "authenticator_data": b64url_encode(assertion.authenticator_data),
        "client_data": b64url_encode(assertion.client_data),
    }


def last_record(page: Page) -> dict[str, Any]:
    """The newest entry of the customer-side evidence log."""
    return json.loads(page.desk.ledger_path.read_text().splitlines()[-1])["record"]


def serve(running: Page) -> Iterator[Any]:
    thread = threading.Thread(
        target=running.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield running
    finally:
        running.server.shutdown()
        running.server.server_close()


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    yield from serve(Page(tmp_path))


@pytest.fixture
def mandate_page(tmp_path: Path) -> Iterator[MandatePage]:
    yield from serve(MandatePage(tmp_path))


# --- setting up ---------------------------------------------------------------


def test_the_page_loads_the_passkey_script_first(page: Page) -> None:
    _, html, _ = page.call("")
    assert html.index('src="/static/passkey.js"') < html.index('src="/static/page.js"')
    status, script, headers = page.call("/static/passkey.js")
    assert status == 200 and "navigator.credentials" in script
    assert headers["Content-Type"].startswith("text/javascript")


def test_the_page_tells_the_browser_where_passkeys_work(page: Page) -> None:
    data = page.call("/state")[1]["data"]
    assert data["passkey_origins"] == [ORIGIN]


def test_a_passkey_is_set_up_with_the_one_time_invite(page: Page, tmp_path: Path) -> None:
    passkey = enroll(page)
    devices = page.call("/state")[1]["data"]["devices"]
    mine = next(d for d in devices if d["key_id"] == key_id(passkey))
    assert mine["kind"] == "passkey" and mine["credential_id"] == CREDENTIAL
    stored = PayerKeyStore(tmp_path / "payers").find("customer-a", key_id(passkey))
    assert stored is not None and stored.passkey == passkey.binding
    # The software phone that the test desk enrolled is the other kind.
    assert [d["kind"] for d in devices if d["key_id"] != key_id(passkey)] == ["browser key"]
    assert last_record(page)["kind"] == "passkey"
    assert last_record(page)["origin"] == ORIGIN


def test_a_passkey_made_at_an_unlisted_address_is_refused_and_keeps_the_invite(page: Page) -> None:
    passkey = new_passkey("https://pay.evil.example")
    invite = page.links.new_invite("customer-a")
    body = enroll_body(passkey, invite, origin="https://pay.evil.example")
    status, doc = post(page, "/enroll", body)
    assert status == 403 and doc["error"]["code"] == "origin_not_listed"
    # The invite was not used up by the refused attempt.
    good = new_passkey()
    assert post(page, "/enroll", enroll_body(good, invite), origin=ORIGIN)[0] == 201


def test_the_address_the_browser_reports_must_be_the_address_claimed(page: Page) -> None:
    invite = page.links.new_invite("customer-a")
    body = enroll_body(new_passkey(), invite)
    status, doc = post(page, "/enroll", body, origin="http://localhost:9999")
    assert status == 403 and doc["error"]["code"] == "origin_not_listed"


@pytest.mark.parametrize(
    "passkey_part",
    [
        "yes",
        {"credential_id": CREDENTIAL},
        {"origin": ORIGIN},
        {"credential_id": "not base64url!", "origin": ORIGIN},
        {"credential_id": CREDENTIAL, "origin": "http://127.0.0.1:18991"},
    ],
)
def test_malformed_passkey_details_are_refused(page: Page, passkey_part: Any) -> None:
    invite = page.links.new_invite("customer-a")
    body = {**enroll_body(new_passkey(), invite), "passkey": passkey_part}
    status, doc = post(page, "/enroll", body)
    assert status in (403, 422) and doc["ok"] is False


# --- signing --------------------------------------------------------------------


def test_signing_with_a_passkey_opens_exactly_that_order(page: Page) -> None:
    passkey = enroll(page)
    order = make_order()
    page.desk.offer(order)
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    status, doc = post(page, "/sign", signed_body(passkey, statement), origin=ORIGIN)
    assert status == 200 and doc["data"]["chunk_id"] == "chunk-1"
    assert page.desk.gateway.approved == [("job-a", "chunk-1", "tok-1")]
    record = last_record(page)
    assert record["scheme"] == SCHEME_PASSKEY
    # Everything a third party needs to check the signature is in the evidence.
    assert json.loads(b64url_decode(record["client_data"]))["origin"] == ORIGIN
    assert record["authenticator_data"] and record["signature"]


def test_a_passkey_that_checked_nobody_is_refused(page: Page) -> None:
    passkey = enroll(page)
    page.desk.offer(make_order())
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    body = signed_body(passkey, statement, flags=FLAG_USER_PRESENT)
    status, doc = post(page, "/sign", body)
    assert status == 409 and "fingerprint, face or PIN" in doc["error"]["message"]
    assert page.desk.gateway.approved == []


def test_a_passkey_signature_made_on_another_site_is_refused(page: Page) -> None:
    passkey = enroll(page)
    page.desk.offer(make_order())
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    body = signed_body(passkey, statement, origin="https://lookalike.example")
    status, doc = post(page, "/sign", body)
    assert status == 409 and "another site" in doc["error"]["message"]
    assert page.desk.gateway.approved == []


def test_a_passkey_signature_for_another_order_is_refused(page: Page) -> None:
    passkey = enroll(page)
    page.desk.offer(make_order())
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    body = signed_body(passkey, statement, challenge=b"\x00" * 32)
    status, doc = post(page, "/sign", body)
    assert status == 409 and "different statement" in doc["error"]["message"]


def test_half_a_passkey_signature_is_not_a_signature(page: Page) -> None:
    passkey = enroll(page)
    page.desk.offer(make_order())
    statement = page.call("/state")[1]["data"]["orders"][0]["statement"]
    body = signed_body(passkey, statement)
    del body["client_data"]
    assert post(page, "/sign", body)[0] == 422


# --- the standing permission ------------------------------------------------------


def test_a_standing_permission_can_be_signed_with_a_passkey(mandate_page: MandatePage) -> None:
    passkey = enroll(mandate_page)
    mandate_page.office.draft(TENANT_A, **TERMS)
    statement = mandate_page.state()["mandate"]["draft"]["statement"]
    status, doc = post(mandate_page, "/mandate/sign", signed_body(passkey, statement))
    assert status == 200 and doc["data"]["mandate_id"] == "m-page"
    assert mandate_page.state()["mandate"]["active"] is not None
    in_force, problem = mandate_page.office.gate.in_force(TENANT_A)
    assert in_force is not None and problem == ""


def test_a_key_that_cannot_be_enrolled_does_not_use_up_the_invite(page: Page) -> None:
    invite = page.links.new_invite("customer-a")
    broken = enroll_body(new_passkey(), invite)
    broken["jwk"] = {**broken["jwk"], "x": broken["jwk"]["x"] + "="}  # a second spelling of the key
    assert post(page, "/enroll", broken, origin=ORIGIN)[0] >= 400
    already = enroll(page)  # set up with an invite of its own
    again = {**enroll_body(already, invite)}
    assert post(page, "/enroll", again, origin=ORIGIN)[0] >= 400  # this key is already on file
    # Neither refused attempt used up the invite.
    assert post(page, "/enroll", enroll_body(new_passkey(), invite), origin=ORIGIN)[0] == 201
