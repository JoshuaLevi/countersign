"""The customer page over real HTTP, with a software key playing the customer's phone."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from countersign.payer.app import redact
from countersign.signing import SoftwareSigner, b64url_decode
from countersign.stripe.payments import CANCELED
from tests.unit.factories import FILTER, PAYMENT_ID, TENANT_A, TENANT_B, charge_rule, make_charge
from tests.unit.worlds import CHUNK, TOKEN

from .payer_page import Page, as_sent, running

pytestmark = pytest.mark.integration


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    with running(tmp_path) as home:
        yield home


def test_page_and_assets_are_served_with_a_strict_content_policy(page: Page) -> None:
    status, html, headers = page.call("")
    assert status == 200 and "<title>Countersign</title>" in html
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "onclick" not in html and "style=" not in html
    # Helpers first: each script only uses what an earlier one defined.
    scripts = ("passkey.js", "shared.js", "mandate.js", "history.js", "page.js")
    order = [html.index(f'src="/static/{name}"') for name in scripts]
    assert order == sorted(order)
    for name in ("page.css", *scripts):
        assert page.call(f"/static/{name}")[0] == 200
    assert page.call("/static/../app.py")[0] == 404


def test_only_a_yes_is_green(page: Page) -> None:
    """A no, a question or a withdrawn permission must not look like an approval."""
    script = "\n".join(page.call(f"/static/{name}")[1] for name in ("shared.js", "page.js", "mandate.js"))
    green = re.findall(r'notify\((.+), "good"\)', script)
    assert [words.strip('`"').split()[0] for words in green] == ["page.words.ready()", "Approved.", "Approved."]
    assert "ready: () => `Approvals are on." in script
    assert set(re.findall(r'notify\((.+), "sent"\)', script)) == {"kind.done", "done"}
    assert ".notice--sent" in page.call("/static/page.css")[1]


def test_what_a_phone_needs_and_a_desktop_does_not_show(page: Page) -> None:
    """Both found on an iPhone; "ask" in scripts/browser.mjs checks the first one on the screen itself."""
    styles, script = (page.call(f"/static/{name}")[1] for name in ("page.css", "shared.js"))
    # The answer to a button stays in sight for somebody who scrolled down to it.
    assert "position: sticky" in styles.partition("#notice {")[2].partition("}")[0]
    # Safari opens a set-up link in the tab that already has the page, and then loads nothing.
    assert 'addEventListener("hashchange"' in script


def test_a_wrong_link_reveals_nothing(page: Page) -> None:
    for path in ("", "/state", "/history"):
        status, doc, _ = page.call(path, token="A" * 43)
        assert status == 404 and doc["error"]["code"] == "not_found"


def test_the_page_shows_the_charge_as_stripe_has_it(page: Page) -> None:
    page.propose(make_charge(), note="Above your limit, so I am asking.")
    data = page.state_doc()
    assert (data["company"], data["customer"]["title"], data["card"]) == (
        "Blue Heron Pools", TENANT_A.title, "Visa ending 4242",
    )  # fmt: skip
    assert [d["label"] for d in data["devices"]] == [f"phone of {TENANT_A.title}"]
    entry = data["waiting"][0]
    charge = json.loads(b64url_decode(entry["statement"]))["charge"]
    assert (charge["amount_minor"], charge["card"]) == (38500, "Visa ending 4242")
    assert [item["text"] for item in charge["items"]] == ["Hot-surface igniter kit", "Labor, 2 hours"]
    assert entry["agent_note"] == "Above your limit, so I am asking." and entry["mandate"] is None


def test_a_device_is_set_up_with_a_one_time_invite(page: Page) -> None:
    body = {"jwk": SoftwareSigner.generate().public_jwk(), "label": "iPhone"}
    assert page.call("/enroll", {**body, "invite": "made-up", "digits": "123456"})[0] == 403
    assert page.call("/enroll", body)[0] == 403
    invite = page.invite()
    assert page.call("/enroll", {**body, **invite})[0] == 201
    second = {"jwk": SoftwareSigner.generate().public_jwk(), "label": "x", **invite}
    status, doc, _ = page.call("/enroll", second)
    assert status == 403 and doc["error"]["code"] == "invite_required"


def test_whoever_passes_the_set_up_link_on_cannot_use_it(page: Page) -> None:
    body = {"jwk": SoftwareSigner.generate().public_jwk(), "label": "the office's phone"}
    invite = page.invite()
    before = page.state_doc()["devices"]
    status, doc, _ = page.call("/enroll", {**body, "invite": invite["invite"]})
    assert status == 403 and doc["error"]["code"] == "wrong_digits" and "4 tries left" in doc["error"]["message"]
    assert page.state_doc()["devices"] == before
    assert page.call("/enroll", {**body, **invite})[0] == 201  # a slip of the thumb costs nothing


@pytest.mark.parametrize("change", [{"label": ""}, {"label": "a\nb"}, {"jwk": "no"}, {"label": "x" * 61}])
def test_a_malformed_set_up_request_is_refused(page: Page, change: dict[str, str]) -> None:
    body = {"jwk": SoftwareSigner.generate().public_jwk(), "label": "iPhone", "invite": "x", **change}
    assert page.call("/enroll", body)[0] == 422


def test_signing_on_the_phone_opens_exactly_that_charge(page: Page) -> None:
    phone = page.enroll_phone()
    page.propose(make_charge())
    signed = phone.sign(b64url_decode(page.shown_statement()))
    status, doc, _ = page.call("/sign", as_sent(signed))
    assert status == 200 and doc["data"] == {"chunk_id": CHUNK, "policy_version": 7}
    assert page.gateway.approved == [(TENANT_A.sandbox, CHUNK, TOKEN)]
    assert page.closed == [(TENANT_A.name, PAYMENT_ID)] and page.state_doc()["waiting"] == []


def test_a_device_that_was_never_set_up_cannot_sign(page: Page) -> None:
    page.propose(make_charge())
    signed = SoftwareSigner.generate().sign(b64url_decode(page.shown_statement()))
    status, doc, _ = page.call("/sign", as_sent(signed))
    assert status == 409 and "not set up" in doc["error"]["message"]
    assert page.gateway.approved == [] and page.closed == []


def test_garbage_in_the_sign_request_is_refused(page: Page) -> None:
    phone = page.enroll_phone()
    unreadable = {"key_id": phone.key_id(), "statement": "AAAA", "signature": "AAAA"}
    assert page.call("/sign", unreadable)[0] in (409, 422)
    assert page.call("/sign", ["not", "an", "object"])[0] == 422
    assert page.call("/sign", {"statement": 1})[0] == 422


def test_refusing_tells_the_agent_why_and_withdraws_the_draft(page: Page) -> None:
    page.propose(make_charge())
    for bad in ({"chunk_id": CHUNK, "reason": ""}, {"chunk_id": "../x", "reason": "r"},
                {"chunk_id": CHUNK, "reason": "x" * 301}, {"reason": "r"}):  # fmt: skip
        assert page.call("/reject", bad)[0] == 422
    assert page.gateway.rejected == []
    assert page.call("/reject", {"chunk_id": CHUNK, "reason": "Nobody asked me"})[0] == 200
    assert page.gateway.rejected == [(TENANT_A.sandbox, CHUNK, "Nobody asked me")]
    assert page.payments.known[PAYMENT_ID].status == CANCELED


def test_a_question_goes_to_the_agent_and_the_answer_comes_back_on_the_same_bill(page: Page) -> None:
    page.propose(make_charge(), note="The heater works again.")
    for bad in ({"chunk_id": CHUNK, "question": ""}, {"chunk_id": "../x", "question": "Why?"},
                {"chunk_id": CHUNK, "question": "x" * 301}, {"chunk_id": CHUNK, "question": "a\nb"}):  # fmt: skip
        assert page.call("/question", bad)[0] == 422
    assert page.call("/question", {"chunk_id": CHUNK, "question": "Why two hours?"})[0] == 202
    assert page.delivered == [("2026-12-18", "Question from the owner, on their phone: Why two hours?")]
    (entry,) = page.state_doc()["waiting"]
    assert (entry["agent_note"], entry["may_ask"]) == ("The heater works again.", False)
    assert entry["questions"] == [{"question": "Why two hours?", "answer": None}]
    status, doc, _ = page.call("/question", {"chunk_id": CHUNK, "question": "Hello?"})
    assert status == 409 and "still looking up" in doc["error"]["message"]
    page.ask(charge_rule(PAYMENT_ID), chunk_id="chunk-2", note="Half an hour is in your plan.")
    (entry,) = page.state_doc()["waiting"]
    assert entry["questions"] == [{"question": "Why two hours?", "answer": "Half an hour is in your plan."}]
    assert entry["may_ask"] and entry["chunk_id"] == "chunk-2"


def test_a_request_nobody_can_approve_is_listed_apart(page: Page) -> None:
    page.ask(charge_rule(rules=[{"allow": {"method": "POST", "path": "/v1/payment_intents/*/confirm"}}]))
    data = page.state_doc()
    assert data["waiting"] == [] and "no signature can approve" in data["blocked"][0]["reason"]


def test_the_history_shows_who_said_yes(page: Page) -> None:
    phone = page.enroll_phone()
    page.propose(make_charge(FILTER))
    page.call("/sign", as_sent(phone.sign(b64url_decode(page.shown_statement()))))
    page.payments.charge(PAYMENT_ID)
    by_hand = make_charge(payment_id="pi_3UpE57KC9wXdyd0W9byhand0")
    page.draft(by_hand)
    page.payments.charge(by_hand.payment_id)
    status, doc, _ = page.call("/history")
    assert status == 200
    assert [(c["total"], c["yes"], c["by"]) for c in doc["data"]["charges"]] == [
        ("USD 385.00", "nobody", ""), ("USD 64.00", "signed", "iPhone"),
    ]  # fmt: skip
    other = page.call("/history", token=page.links.page_token(TENANT_B.name))[1]
    assert other["data"]["charges"] == []


def test_when_stripe_is_away_the_owner_reads_plain_words_and_the_details_stay_here(
    page: Page, capsys: pytest.CaptureFixture[str]
) -> None:
    page.propose(make_charge())
    page.payments.down = True
    for path in ("/history", "/state"):
        status, doc, _ = page.call(path)
        assert status == 503 and doc["error"] == {
            "code": "card_unavailable",
            "message": "the charges on this card cannot be read right now; this page keeps trying",
        }
    logged = capsys.readouterr().err
    assert logged.count("card_unavailable: ") == 2 and "timed out" in logged and page.token not in logged
    page.payments.down = False
    assert len(page.state_doc()["waiting"]) == 1


def test_the_access_log_never_contains_the_page_token(page: Page) -> None:
    assert redact(f"/c/{page.token}/state") == "/c/<token>/state"
    assert redact("/static/page.js") == "/static/page.js"
