"""One line per thing that happened, in plain words, from OpenShell's log and ours."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from countersign.audit import AuditError
from countersign.ledger import Ledger
from countersign.watch import (
    SETTLE_SECONDS,
    Event,
    Follower,
    from_ledger,
    from_openshell,
    in_order,
    printed,
)

from .factories import PAYMENT_ID, TENANT_A

pytestmark = pytest.mark.unit

SANDBOX = "oc-41wzaypf8zpesbhq"
CONFIRM = f"/v1/payment_intents/{PAYMENT_ID}/confirm"
SHORT = f"/v1/payment_intents/pi_…{PAYMENT_ID[-6:]}/confirm"
OCSF = "[1797907036.439] [sandbox] [OCSF ] [ocsf]"


@pytest.mark.parametrize(
    ("line", "event"),
    [
        (
            f"{OCSF} HTTP:POST [MED] DENIED POST https://api.stripe.com{CONFIRM} [policy:- engine:l7] [reason:x]",
            Event(1797907036.439, "OpenShell", f"DENIED POST {SHORT}", False),
        ),
        (
            f"{OCSF} HTTP:POST [INFO] ALLOWED POST http://host.docker.internal:18990/v1/payment_intents [policy:_p]",
            Event(1797907036.439, "OpenShell", "ALLOWED POST /v1/payment_intents", True),
        ),
        (
            f"{OCSF} CONFIG:PROPOSED [INFO] agent_authored proposal chunk:e96d on api.stripe.com:443 [POST {CONFIRM}] by /x",
            Event(1797907036.439, "agent", f"asks for one route: POST {SHORT}", None),
        ),
        (
            f"{OCSF} CONFIG:APPROVED [INFO] chunk:e96d approved on api.stripe.com:443 [POST {CONFIRM}] by /x [chunk_id:e96d]",
            Event(1797907036.439, "OpenShell", f"opens POST {SHORT}", True),
        ),
        (f"{OCSF} NET:OPEN [MED] DENIED /usr/bin/curl(12) -> example.com:443 [policy:- engine:opa]",
         Event(1797907036.439, "OpenShell", "DENIED connection to example.com:443", False)),
        (
            f"{OCSF} HTTP:GET [MED] DENIED GET https://api.stripe.com/v1/payment_intents [policy:_p engine:middleware] [failed:true x:y]",
            Event(1797907036.439, "OpenShell", "DENIED GET /v1/payment_intents: the guard does not answer", False),
        ),
    ],
)  # fmt: skip
def test_openshells_own_lines(line: str, event: Event) -> None:
    assert from_openshell(line) == event


@pytest.mark.parametrize(
    "line",
    [
        "",
        "Warning: log buffer contains only the last 2000 lines",
        f"{OCSF} HTTP:GET [INFO] ALLOWED GET https://api.stripe.com/v1/payment_intents [policy:_p]",  # it reads all day
        f"{OCSF} NET:OPEN [INFO] ALLOWED /usr/bin/python3(1) -> api.stripe.com:443 [policy:_p]",
        # What the guard decided is in the guard's own log, with its reason.
        f"{OCSF} HTTP:POST [INFO] ALLOWED POST https://api.stripe.com{CONFIRM} [policy:_p engine:middleware] [failed:false x:y]",
        f"{OCSF} HTTP:POST [MED] DENIED POST https://api.stripe.com/v1/payment_intents [policy:_p engine:middleware] [failed:false x:y]",
        f"{OCSF} PROC:LAUNCH [INFO] /usr/bin/bash(4234)",
    ],
)
def test_everyday_lines_are_left_out(line: str) -> None:
    assert from_openshell(line) is None


def entry(name: str, /, **record: object) -> dict[str, object]:
    return {"kind": name, "record": record, "ts": "2026-12-22T02:35:46.344+00:00"}


HOME = {"tenant": TENANT_A.name}
AT = 1797906946.344
OPERATION = {"sandbox": SANDBOX, "chunkId": "e96d"}


@pytest.mark.parametrize(
    ("raw", "who", "what", "allowed"),
    [
        (entry("request", **HOME, kind="draft", allowed=True, reason="draft for 14 Dock Street"),
         "guard", "draft for 14 Dock Street", True),
        (entry("request", **HOME, kind="", allowed=False, reason="that card belongs to somebody else"),
         "guard", "that card belongs to somebody else", False),
        (entry("decision", method="ApproveDraftChunk", operation=OPERATION, allowed=False, code="not_signed", reason="customer has not signed"),
         "interceptor", "customer has not signed", False),
        (entry("decision", method="ApproveDraftChunk", operation=OPERATION, allowed=True, code="payer_signed", reason="signed by iPhone"),
         "interceptor", "signed by iPhone", True),
        (entry("signature", **HOME), "owner", "signs on their own phone", True),
        (entry("question", **HOME, question="Why labor?"), "owner", "asks: Why labor?", None),
        (entry("rejection", **HOME, reason="Not mine."), "owner", "says no: Not mine.", False),
        (entry("mandate_signed", **HOME), "owner", "signs limits for small repairs", True),
        (entry("mandate_withdrawn", **HOME), "owner", "ends the limits for small repairs", None),
        (entry("route_closed", **HOME, outcome="used"), "OpenShell", "closes the route again (used)", None),
        (entry("route_closed", **HOME, outcome="void", payment_id=PAYMENT_ID),
         "OpenShell", f"closes the route for pi_…{PAYMENT_ID[-6:]}: its bill is gone", None),
        (entry("route_closed", **HOME, outcome="expired", payment_id=PAYMENT_ID),
         "OpenShell", f"closes the route for pi_…{PAYMENT_ID[-6:]}: nobody used it in time", None),
        (entry("route_closed", **HOME, outcome="expired", request_id="req_1"),
         "OpenShell", "closes the route again: nobody used it in time", None),
        (entry("request_signature", **HOME, says="Delete the branch old of ada/shop"),
         "owner", "signs: Delete the branch old of ada/shop", True),
        (entry("request_rejection", **HOME, says="Delete the branch new of ada/shop", reason="I need it."),
         "owner", "says no to: Delete the branch new of ada/shop (I need it.)", False),
        (entry("owner_told", **HOME, channel="telegram"), "OpenClaw", "tells the owner on telegram", None),
        (
            entry("owner_told", **HOME, channel="telegram", about="nobody"),
            "OpenClaw", "tells the owner on telegram: a charge that nobody approved", None,
        ),
        (
            entry("owner_told", **HOME, channel="telegram", about="standing"),
            "OpenClaw", "tells the owner on telegram: a charge inside the limits", None,
        ),
    ],
)  # fmt: skip
def test_our_own_entries(raw: dict[str, object], who: str, what: str, allowed: bool | None) -> None:
    assert from_ledger(raw, TENANT_A.name, (SANDBOX,)) == Event(AT, who, what, allowed)


@pytest.mark.parametrize(
    "raw",
    [
        entry("request", tenant="ferry-lane-3", kind="draft", allowed=True, reason="draft for 3 Ferry Lane"),
        entry("request", **HOME, kind="list", allowed=True, reason="payments of 14 Dock Street"),
        entry("request", **HOME, kind="open", allowed=True, reason="14 Dock Street: open to the agent"),
        entry("decision", method="ApproveDraftChunk", operation={"sandbox": "oc-other"}, allowed=False, code="x", reason="x"),
        entry("decision", method="SubmitPolicyAnalysis", operation={}, allowed=True, code="observed", reason="x"),
        entry("enrollment", **HOME),
        {"kind": "signature"},
        {"kind": "signature", "record": HOME, "ts": "yesterday"},
    ],
)
def test_other_homes_and_everyday_entries_are_left_out(raw: dict[str, object]) -> None:
    assert from_ledger(raw, TENANT_A.name, (SANDBOX,)) is None


def test_a_refused_change_to_the_gateway_itself_is_shown_for_every_home() -> None:
    raw = entry("decision", method="UpdateProviderProfiles", operation={"id": "x"}, allowed=False, code="x", reason="the key would travel")
    event = from_ledger(raw, TENANT_A.name, (SANDBOX,))
    assert event is not None and (event.who, event.allowed) == ("interceptor", False)


def test_only_what_is_new_is_followed_and_half_a_line_waits(tmp_path: Path) -> None:
    path = tmp_path / "ledger-payer.jsonl"
    follower = Follower(path)
    assert follower.new() == []  # not written yet
    Ledger(path).append("signature", {"tenant": "a"})
    assert [item["kind"] for item in follower.new()] == ["signature"] and follower.new() == []
    whole = json.dumps({"kind": "question", "record": {}})
    with path.open("a") as handle:
        handle.write(whole[:10])
    assert follower.new() == []
    with path.open("a") as handle:
        handle.write(whole[10:] + "\n")
    assert [item["kind"] for item in follower.new()] == ["question"]


def test_a_line_that_is_no_entry_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "ledger-payer.jsonl"
    path.write_text("half\n")
    with pytest.raises(AuditError, match="ledger-payer"):
        Follower(path).new()


def test_events_come_in_the_order_they_happened_also_when_a_log_is_late() -> None:
    first, second, old = Event(100.0, "agent", "first"), Event(100.4, "guard", "second"), Event(9.0, "agent", "old")
    reports = iter([[second], [first, old], [], []])
    now = [100.5]

    def sleep(_: float) -> None:
        now[0] += SETTLE_SECONDS / 2

    seen = in_order([lambda: next(reports)], 50.0, lambda: now[0], sleep)
    assert [next(seen).what, next(seen).what] == ["first", "second"]


def test_looking_back_ends_by_itself() -> None:
    both = [Event(3.0, "b", "later"), Event(2.0, "a", "earlier")]
    seen = in_order([lambda: both], 0.0, lambda: 3.0, lambda _: None, once=True)
    assert [event.what for event in seen] == ["earlier", "later"]


def test_an_approval_that_openshell_reports_each_time_the_agent_looks_is_shown_once() -> None:
    line = "[{at}] [sandbox] [OCSF ] [ocsf] CONFIG:APPROVED [INFO] chunk:{id} approved on x:443 [POST {to}] [chunk_id:{id}]"
    raw = [line.format(at=at, id=chunk, to=CONFIRM) for at, chunk in (("10.0", "e96d"), ("20.0", "e96d"), ("30.0", "77aa"))]
    events = [event for one in raw if (event := from_openshell(one))]
    looks = iter([events[:1], events[1:], []])
    for source, once in ((lambda: events, True), (lambda: next(looks), False)):
        seen = in_order([source], 0.0, lambda: 99.0, lambda _: None, once=once)
        assert [next(seen).at, next(seen).at] == [10.0, 30.0]


def test_a_small_window_gets_the_words_under_the_line_and_no_word_cut_in_two() -> None:
    asks = Event(AT, "agent", f"asks for one route: POST {SHORT}", None)
    head, *words = printed(asks, color=False, width=50).splitlines()
    assert head.split()[1:] == ["agent"]
    assert words == ["  asks for one route: POST", f"  {SHORT}"]
    refused = printed(Event(AT, "interceptor", "customer has not signed, " * 8, False), color=True, width=50)
    assert all(len(line) <= 50 + len("\x1b[31m\x1b[0m") for line in refused.splitlines())


def test_lines_are_short_and_color_is_for_a_terminal() -> None:
    long = Event(AT, "interceptor", "customer has not signed, " * 8, False)
    plain = printed(long, color=False, width=80)
    assert all(len(line) <= 80 for line in plain.splitlines()) and "\x1b" not in plain
    assert plain.splitlines()[1].startswith(" " * 23)  # the next line starts under the words
    assert "\x1b[31m" in printed(long, color=True, width=80)
    assert "\x1b[32m" in printed(Event(AT, "owner", "signs", True), color=True, width=80)
    assert io.StringIO(plain).readline().split()[1:3] == ["no", "interceptor"]


def test_a_name_with_a_hyphen_stays_in_one_piece() -> None:
    """A path or a permission that is cut in two can't be searched for."""
    event = Event(AT, "guard", "inside the standing permission " * 2 + "m-6b2462cb1118-of-this-home")
    for width in (110, 100, 90, 60):
        assert "m-6b2462cb1118-of-this-home" in printed(event, color=False, width=width)
