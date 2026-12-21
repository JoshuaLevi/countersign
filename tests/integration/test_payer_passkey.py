"""The customer page with a passkey: the owner's own device checks a person before it signs."""

from __future__ import annotations

import json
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
from tests.unit.factories import TENANT_A, make_charge
from tests.unit.test_mandate_office import TERMS
from tests.unit.worlds import CHUNK, TOKEN

from .payer_page import Page, running

pytestmark = pytest.mark.integration

ORIGIN = "http://localhost:18991"  # the default address of the page; see Settings.passkey_origins
CREDENTIAL = "Y3JlZGVudGlhbC0x"


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    with running(tmp_path) as home:
        yield home


def new_passkey(origin: str = ORIGIN) -> SoftwarePasskey:
    return SoftwarePasskey.generate(binding_for_origin(origin, credential_id=CREDENTIAL))


def key_id(passkey: SoftwarePasskey) -> str:
    jwk = passkey.public_jwk()
    return jwk_thumbprint(jwk["x"], jwk["y"])


def set_up(passkey: SoftwarePasskey, invite: str, origin: str = ORIGIN) -> dict[str, Any]:
    where = {"credential_id": CREDENTIAL, "origin": origin}
    return {"jwk": passkey.public_jwk(), "label": "iPhone", "invite": invite, "passkey": where}


def enroll(page: Page) -> SoftwarePasskey:
    passkey = new_passkey()
    body = set_up(passkey, page.links.new_invite(TENANT_A.name))
    status, doc, _ = page.call("/enroll", body, origin=ORIGIN)
    assert status == 201 and doc["data"]["key_id"] == key_id(passkey)
    return passkey


def signed(passkey: SoftwarePasskey, statement: str, **overrides: Any) -> dict[str, str]:
    assertion = passkey.assert_statement(b64url_decode(statement), **overrides)
    return {
        "key_id": key_id(passkey), "statement": statement, "signature": b64url_encode(assertion.signature),
        "authenticator_data": b64url_encode(assertion.authenticator_data),
        "client_data": b64url_encode(assertion.client_data),
    }  # fmt: skip


def test_the_page_tells_the_browser_where_passkeys_work(page: Page) -> None:
    assert page.state_doc()["passkey_origins"] == [ORIGIN]
    assert "navigator.credentials" in page.call("/static/passkey.js")[1]


def test_a_passkey_is_set_up_with_the_one_time_invite(page: Page) -> None:
    passkey = enroll(page)
    mine = next(d for d in page.state_doc()["devices"] if d["key_id"] == key_id(passkey))
    assert (mine["kind"], mine["credential_id"], mine["origin"]) == ("passkey", CREDENTIAL, ORIGIN)
    stored = page.keys.find(TENANT_A.name, key_id(passkey))
    assert stored is not None and stored.passkey == passkey.binding
    assert page.records()[-1][1]["kind"] == "passkey"


def test_a_passkey_made_at_an_unlisted_address_is_refused_and_keeps_the_invite(page: Page) -> None:
    invite = page.links.new_invite(TENANT_A.name)
    evil = "https://pay.evil.example"
    status, doc, _ = page.call("/enroll", set_up(new_passkey(evil), invite, evil))
    assert status == 403 and doc["error"]["code"] == "origin_not_listed"
    # The address the browser reports counts, not only the one the page claims.
    status, doc, _ = page.call("/enroll", set_up(new_passkey(), invite), origin="http://localhost:9999")
    assert status == 403 and doc["error"]["code"] == "origin_not_listed"
    broken = set_up(new_passkey(), invite)
    broken["jwk"] = {**broken["jwk"], "x": broken["jwk"]["x"] + "="}  # a second spelling of the key
    assert page.call("/enroll", broken, origin=ORIGIN)[0] == 409
    assert page.call("/enroll", set_up(enroll(page), invite), origin=ORIGIN)[0] == 409  # already on file
    assert page.call("/enroll", set_up(new_passkey(), invite), origin=ORIGIN)[0] == 201


@pytest.mark.parametrize(
    "part",
    [
        "yes",
        {"credential_id": CREDENTIAL},
        {"origin": ORIGIN},
        {"credential_id": "not base64url!", "origin": ORIGIN},
        {"credential_id": CREDENTIAL, "origin": "http://127.0.0.1:18991"},
    ],
)
def test_malformed_passkey_details_are_refused(page: Page, part: Any) -> None:
    body = {**set_up(new_passkey(), page.links.new_invite(TENANT_A.name)), "passkey": part}
    status, doc, _ = page.call("/enroll", body)
    assert status in (403, 422) and doc["ok"] is False


def test_signing_with_a_passkey_opens_exactly_that_charge(page: Page) -> None:
    passkey = enroll(page)
    page.propose(make_charge())
    status, doc, _ = page.call("/sign", signed(passkey, page.shown_statement()), origin=ORIGIN)
    assert status == 200 and doc["data"]["chunk_id"] == CHUNK
    assert page.gateway.approved == [(TENANT_A.sandbox, CHUNK, TOKEN)]
    record = page.records()[-1][1]
    assert record["scheme"] == SCHEME_PASSKEY
    # Everything a third party needs to check the signature is in the evidence.
    assert json.loads(b64url_decode(record["client_data"]))["origin"] == ORIGIN


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"flags": FLAG_USER_PRESENT}, "fingerprint, face or PIN"),  # the device checked nobody
        ({"origin": "https://lookalike.example"}, "another site"),
        ({"challenge": b"\x00" * 32}, "different statement"),
    ],
)
def test_a_passkey_answer_that_does_not_fit_is_refused(page: Page, change: dict[str, Any], words: str) -> None:
    passkey = enroll(page)
    page.propose(make_charge())
    status, doc, _ = page.call("/sign", signed(passkey, page.shown_statement(), **change))
    assert status == 409 and words in doc["error"]["message"] and page.gateway.approved == []


def test_half_a_passkey_answer_is_not_a_signature(page: Page) -> None:
    passkey = enroll(page)
    page.propose(make_charge())
    body = signed(passkey, page.shown_statement())
    del body["client_data"]
    assert page.call("/sign", body)[0] == 422


def test_a_standing_permission_can_be_signed_with_a_passkey(page: Page) -> None:
    passkey = enroll(page)
    page.office.draft(TENANT_A, **TERMS)
    statement = page.state_doc()["mandate"]["draft"]["statement"]
    status, doc, _ = page.call("/mandate/sign", signed(passkey, statement))
    assert status == 200 and doc["data"]["mandate_id"] == "m-test"
    assert page.standing.in_force(TENANT_A) is not None
