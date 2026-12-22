#!/usr/bin/env python3
"""The billing desk for one home. Runs inside the OpenShell sandbox.

Every command prints one JSON object. Standard library only.

    python3 desk.py today                    every visit, its notes, and where its bill stands
    python3 desk.py news                     what is worth waking the agent for, and nothing else
    python3 desk.py agreement                what this home's plan covers
    python3 desk.py prices [--q TEXT]        the price list
    python3 desk.py draft VISIT --line CODE:QTY [--line CODE:QTY ...] --why "plain words"
    python3 desk.py no-charge VISIT --why "plain words"
    python3 desk.py charge PAYMENT           charge the card on file for a drafted bill
    python3 desk.py ask PAYMENT              put the bill before the owner of the card
    python3 desk.py ask PAYMENT --note "your answer"    when the owner asked something about it
    python3 desk.py wait PAYMENT [--timeout SECONDS]
    python3 desk.py report [--note "remark for the office"]

The Stripe key never reaches this script: OpenShell puts a placeholder in
STRIPE_API_KEY and swaps in the real key on the way out. What this script checks
is for the agent's convenience; what protects the card is outside the sandbox.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DESK = Path(__file__).resolve().parent
HOME_FILE, NOTEBOOK_FILE = DESK / "home.json", DESK / "desk.json"
HOME_FIELDS = ("company", "home", "currency", "card", "stripe_url", "customer", "payment_method")
# The override exists for tests; inside the sandbox the advisor is always policy.local.
ADVISOR_URL = os.environ.get("POLICY_ADVISOR_URL", "http://policy.local")
CREDENTIAL_ENV = "STRIPE_API_KEY"
PAYMENTS = "/v1/payment_intents"
VISIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
PAYMENT = re.compile(r"^pi_[A-Za-z0-9]{10,64}$")
LINE = re.compile(r"^([A-Z0-9][A-Z0-9-]{0,19}):([0-9]{1,3}(?:\.[05])?)$")
NUMBER = re.compile(r"(?<![\d.,])(?<!\d:)[\d.,]*\d(?!\d|:\d)")  # 1,485.00 is one, a time such as 9:00 is none
HTTP_TIMEOUT_SECONDS = 30
# OpenShell drops open connections while it loads a changed policy, and Stripe turns away what comes too fast.
RETRY_PAUSES = (0.5, 1.5, 3)
PASSING_TROUBLE = ("no_connection", "busy")
WAIT_DEFAULT_SECONDS, WAIT_MAX_SECONDS, WAIT_GRACE_SECONDS = 8, 50, 10
MOST_WHY, MOST_NOTE, MOST_REMARK, MOST_PAYMENTS = 160, 200, 1000, 99
MOST_REFUSALS = 2
QUEUE_PATIENCE_SECONDS = 6  # an answer within the owner's own limits comes this fast
WAKES_FOR = ("open", "drafted", "approved", "refused")
RUN = "python3 desk.py"
GO_ON = "Go on with the next visit; you are started again when the owner answers."


class Problem(Exception):
    """Something to report as {"ok": false, ...} instead of a traceback."""

    def __init__(self, error: str, message: str, **more: Any) -> None:
        super().__init__(message)
        self.answer = {"ok": False, "error": error, "message": message, **more}


def read_json(path: Path, error: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Problem(error, f"cannot read {path.name}: {exc}") from exc


def load_home() -> dict[str, str]:
    home = read_json(HOME_FILE, "bad_home")
    missing = [name for name in HOME_FIELDS if not isinstance(home.get(name), str) or not home[name]]
    if missing:
        raise Problem("bad_home", f"{HOME_FILE.name} is missing {', '.join(missing)}")
    return home


def load_notebook() -> dict[str, dict[str, str]]:
    """What this desk remembers between runs: what was asked, and which visits need no bill."""
    empty: dict[str, dict[str, str]] = {"asked": {}, "answered": {}, "no_charge": {}}
    return {**empty, **read_json(NOTEBOOK_FILE, "bad_notebook")} if NOTEBOOK_FILE.exists() else empty


def remember(section: str, name: str, value: str) -> None:
    notebook = load_notebook()
    updated = {**notebook, section: {**notebook[section], name: value}}
    NOTEBOOK_FILE.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")


# Talking to Stripe and to OpenShell


def patiently(attempt: Callable[[], tuple[int, Any]], after: tuple[str, ...] = PASSING_TROUBLE) -> tuple[int, Any]:
    """Again after trouble that passes. After a lost connection only what may safely arrive twice."""
    for pause in RETRY_PAUSES:
        try:
            return attempt()
        except Problem as problem:
            if problem.answer["error"] not in after:
                raise
            time.sleep(pause)
    return attempt()


def http(method: str, url: str, body: bytes | None, headers: dict[str, str], timeout: float) -> tuple[int, Any]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise Problem("no_connection", f"no answer from {urllib.parse.urlsplit(url).netloc}: {exc}") from exc
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, {"text": raw.decode("utf-8", "replace")[:300]}


def stripe(home: dict[str, str], method: str, path: str, form: dict[str, str] | None = None) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {os.environ.get(CREDENTIAL_ENV, '')}"}
    body = None
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(form).encode("ascii")
    status, doc = http(method, home["stripe_url"].rstrip("/") + path, body, headers, HTTP_TIMEOUT_SECONDS)
    # Stripe asks for a pause, or the guard is away or cannot read Stripe and so lets nothing through.
    no_guard = doc.get("error") == "middleware_failed" or doc.get("reason_code") == "stripe_unreachable"
    if status == 429 or (status == 403 and no_guard):
        message = "Stripe cannot be reached for a moment. Nothing was changed or charged. Stop here and report "
        raise Problem("busy", message + "it; the next run goes on where this one stopped.")
    return status, doc


def accepted(status: int, doc: Any) -> Any:
    """The answer when Stripe gave one; otherwise who refused, and why."""
    if status == 200:
        return doc
    error = doc.get("error")
    if status == 403 and error == "policy_denied":
        raise Problem("policy_denied", "The sandbox does not allow this request.", blocked_by="openshell")
    if status == 403 and isinstance(error, str) and error.startswith("middleware"):
        reason = doc.get("reason_code") or error
        message = "The guard in front of Stripe refused this. Report it; do not try another way."
        raise Problem(reason, message, blocked_by="charge-guard", reason=reason)
    detail = error if isinstance(error, dict) else {}
    raise Problem(detail.get("code") or "stripe_error", str(detail.get("message") or doc)[:300], status=status)


def payments_of(home: dict[str, str]) -> list[dict[str, Any]]:
    """Every payment on this home's card, newest first."""
    query = urllib.parse.urlencode({"customer": home["customer"], "limit": MOST_PAYMENTS})
    return accepted(*patiently(lambda: stripe(home, "GET", f"{PAYMENTS}?{query}")))["data"]


def decision(chunk: str, seconds: int = 1) -> tuple[str, str]:
    """What the owner decided about one request, and the reason of a refusal."""
    url = f"{ADVISOR_URL}/v1/proposals/{chunk}/wait?timeout={seconds}"
    status, doc = patiently(lambda: http("GET", url, None, {}, seconds + WAIT_GRACE_SECONDS))
    state = doc.get("status")
    if state == "approved":
        return ("approved" if doc.get("policy_reloaded") else "approved_loading"), ""
    if state == "rejected":
        reason = doc.get("rejection_reason") or ""
        # OpenShell drops a request itself when a newer one comes in. That is not the owner's no.
        return ("unknown", "") if reason.startswith("superseded by") else ("refused", reason)
    return ("waiting" if state == "pending" or status in (408, 504) else "unknown"), ""


# Reading the paperwork


def money(minor: int, currency: str) -> str:
    return f"{currency.upper()} {minor // 100:,}.{minor % 100:02d}"


def visit_names() -> list[str]:
    return sorted(path.stem for path in (DESK / "visits").glob("*.md") if VISIT.match(path.stem))


def paperwork(visit: str) -> dict[str, Any]:
    """The technician's notes, and what others wrote about this visit afterwards."""
    notes = (DESK / "visits" / f"{visit}.md").read_text(encoding="utf-8").strip()
    file = DESK / "messages.json"
    messages = read_json(file, "bad_messages").get(visit) if file.exists() else None
    return {"notes": notes, **({"messages": messages} if messages else {})}


def known_visit(visit: str) -> str:
    if visit not in visit_names():
        raise Problem("unknown_visit", f"there is no visit {visit}; run '{RUN} today'")
    return visit


def price_list() -> dict[str, dict[str, str]]:
    return {item["code"]: item for item in read_json(DESK / "prices.json", "bad_prices")["prices"]}


def bill_line(text: str, prices: dict[str, dict[str, str]]) -> dict[str, Any]:
    match = LINE.match(text)
    if not match:
        raise Problem("bad_line", f"{text!r} is not CODE:QUANTITY, for example ORING:1 or LABOR:1.5")
    code, quantity = match.group(1), Decimal(match.group(2))
    if code not in prices:
        raise Problem("unknown_code", f"there is no {code} on the price list; run '{RUN} prices'")
    item = prices[code]
    if quantity <= 0 or ("per" not in item and quantity % 1):
        raise Problem("bad_line", f"{text!r}: only work by the hour comes in halves")
    try:
        minor = int(Decimal(item["price"]) * quantity * 100)
    except InvalidOperation as exc:
        raise Problem("bad_prices", f"the price of {code} is unreadable") from exc
    if "per" in item:
        words = f"{item['text']}, {quantity.normalize():f} {item['per']}{'' if quantity == 1 else 's'}"
    else:
        words = item["text"] if quantity == 1 else f"{item['text']} x {quantity.normalize():f}"
    return {"text": words, "amount_minor": minor}


def plain(text: str, most: int, name: str) -> str:
    words = " ".join(text.split())
    if not words or len(words) > most:
        raise Problem("bad_text", f"{name} must be 1 to {most} characters; this is {len(words)}")
    return words


def written(minor: int) -> set[str]:
    """The ways to write an amount: 1485, 1,485, 1485.00 and 1,485.00."""
    units, cents = divmod(minor, 100)
    whole = {f"{units}", f"{units:,}"}
    return {f"{one}.{cents:02d}" for one in whole} | (whole if not cents else set())


def no_lost_amount(text: str, amounts: list[int], currency: str) -> str:
    """The text, unless a shell ate the start of an amount: in double quotes, "$385" becomes "85"."""
    whole = {form for minor in amounts for form in written(minor)}
    clipped = {form[1:] for form in whole} - whole
    lost = clipped.intersection(NUMBER.findall(text))
    if "$" in text or currency.upper() in text:  # then a loose 85 can be a number of its own; ",485" and "00" can't
        lost = {amount for amount in lost if amount.startswith((",", "00"))}
    if not lost:
        return text
    raise Problem(
        "amount_lost",
        "The shell ate the start of an amount: in double quotes it reads $3 as a variable. "
        f"Put the text in single quotes and write amounts as {money(max(amounts), currency)}.",
    )


# Where a bill stands


def of_visit(payments: list[dict[str, Any]], visit: str) -> list[dict[str, Any]]:
    return [p for p in payments if (p.get("metadata") or {}).get("visit") == visit]


def bill_of(visit: str, payments: list[dict[str, Any]], notebook: dict[str, dict[str, str]]) -> dict[str, Any]:
    mine = of_visit(payments, visit)
    paid = next((p for p in mine if p["status"] == "succeeded"), None)
    if paid:
        return shown(visit, "charged", paid)
    drafted = next((p for p in mine if p["status"] != "canceled"), None)
    latest = drafted or (mine[0] if mine else None)
    if latest is None:
        why, papers = notebook["no_charge"].get(visit), paperwork(visit)
        if why:  # a message that came in since then may change that
            return {"visit": visit, "bill": "no charge", "why": why, **(papers if "messages" in papers else {})}
        return {"visit": visit, "bill": "open", **papers}
    chunk = notebook["asked"].get(latest["id"])
    state, reason = decision(chunk) if chunk else ("unknown", "")
    if not drafted or state == "refused":
        return {**shown(visit, "refused", latest), "owner_says": reason, **paperwork(visit)}
    if state == "waiting":
        return waiting_bill(visit, latest, notebook)
    step = "wait" if state == "approved_loading" else "charge"
    return {**shown(visit, "drafted" if state == "unknown" else "approved", latest), "next": f"{RUN} {step} {latest['id']}"}


def unanswered(papers: dict[str, Any], payment: str, notebook: dict[str, dict[str, str]]) -> bool:
    """Whether somebody wrote about this bill since the owner was asked."""
    return len(papers.get("messages", [])) > int(notebook["answered"].get(payment, "0"))


def answer_step(payment: str) -> str:
    return f"{RUN} ask {payment} --note '<your answer, in whole sentences>'"


def waiting_bill(visit: str, payment: dict[str, Any], notebook: dict[str, dict[str, str]]) -> dict[str, Any]:
    """With the owner now. A message that came in since they were asked still needs an answer."""
    papers = paperwork(visit)
    if not unanswered(papers, payment["id"], notebook):
        return shown(visit, "waiting", payment)
    return {**shown(visit, "question", payment), **papers, "next": answer_step(payment["id"])}


def shown(visit: str, bill: str, payment: dict[str, Any]) -> dict[str, Any]:
    total = money(payment["amount"], payment["currency"])
    return {"visit": visit, "bill": bill, "payment": payment["id"], "total": total}


def in_line(bills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The owner gets one question at a time, so while one waits the other bills are queued."""
    if not any(bill["bill"] in ("waiting", "question") for bill in bills):
        return bills
    queued = {"bill": "queued", "next": "nothing now; it goes to the owner after the bill that is waiting"}
    return [{**bill, **queued} if bill["bill"] == "drafted" else bill for bill in bills]


def cmd_today(_: argparse.Namespace) -> dict[str, Any]:
    home = load_home()
    payments, notebook = payments_of(home), load_notebook()
    return {
        "ok": True, "company": home["company"], "home": home["home"], "card": home["card"],
        "visits": in_line([bill_of(visit, payments, notebook) for visit in visit_names()]),
    }  # fmt: skip


def cmd_news(args: argparse.Namespace) -> dict[str, Any]:
    """OpenClaw's watcher runs this every few minutes; the model only runs when there is news."""
    news = []
    for bill in cmd_today(args)["visits"]:
        if bill["bill"] in WAKES_FOR:
            news.append(f"{bill['visit']}: {bill['bill']}")
        if bill.get("messages"):
            news.append(f"{bill['visit']}: message {len(bill['messages'])}")
    return {"ok": True, "news": news}


def cmd_agreement(_: argparse.Namespace) -> dict[str, Any]:
    load_home()
    return {"ok": True, "text": (DESK / "agreement.md").read_text(encoding="utf-8")}


def cmd_prices(args: argparse.Namespace) -> dict[str, Any]:
    currency = read_json(DESK / "prices.json", "bad_prices")["currency"].upper()
    found = [p for p in price_list().values() if args.q.lower() in f"{p['code']} {p['text']}".lower()]
    prices = [
        {"code": p["code"], "text": p["text"], "price": f"{currency} {p['price']}" + (f" per {p['per']}" if "per" in p else "")}
        for p in found
    ]
    return {"ok": True, "prices": prices}


# Making a bill


def not_billed_yet(visit: str, mine: list[dict[str, Any]]) -> None:
    for payment in mine:
        if payment["status"] == "succeeded":
            raise Problem("already_charged", f"visit {visit} has been charged already", payment=payment["id"])
        if payment["status"] != "canceled":
            step = f"{RUN} charge {payment['id']}"
            raise Problem("already_drafted", f"visit {visit} has a bill already", payment=payment["id"], next=step)


def cmd_draft(args: argparse.Namespace) -> dict[str, Any]:
    visit, why = known_visit(args.visit), plain(args.why, MOST_WHY, "--why")
    prices = price_list()
    lines = [bill_line(text, prices) for text in args.line]
    home = load_home()
    mine = of_visit(payments_of(home), visit)
    not_billed_yet(visit, mine)
    if len(mine) >= MOST_REFUSALS:
        raise Problem("refused_twice", "the owner refused this visit's bill twice; report it, do not ask again")
    items = json.dumps(lines, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if any((p["metadata"].get("items"), p.get("description")) == (items, why) for p in mine):
        raise Problem("refused_before", "the owner refused exactly this bill; correct it or report it")
    total = sum(line["amount_minor"] for line in lines)
    no_lost_amount(why, [total, *(line["amount_minor"] for line in lines)], home["currency"])
    form = {
        "amount": str(total), "currency": home["currency"], "customer": home["customer"],
        "payment_method": home["payment_method"], "description": why,
        "metadata[visit]": visit, "metadata[items]": items,
    }  # fmt: skip
    # The guard gives the same bill the same idempotency key, so sending it twice makes one draft.
    payment = accepted(*patiently(lambda: stripe(home, "POST", PAYMENTS, form)))
    return {
        "ok": True, "status": "drafted", "payment": payment["id"], "visit": visit,
        "total": money(total, home["currency"]),
        "lines": [f"{money(line['amount_minor'], home['currency'])}  {line['text']}" for line in lines],
        "message": "Nothing has been charged yet.", "next": f"{RUN} charge {payment['id']}",
    }  # fmt: skip


def cmd_no_charge(args: argparse.Namespace) -> dict[str, Any]:
    visit, why = known_visit(args.visit), plain(args.why, MOST_REMARK, "--why")
    not_billed_yet(visit, of_visit(payments_of(load_home()), visit))
    remember("no_charge", visit, why)
    return {"ok": True, "visit": visit, "bill": "no charge", "why": why}


# Getting it paid


def own_payment(home: dict[str, str], payment: str) -> dict[str, Any]:
    if not PAYMENT.match(payment):
        raise Problem("unknown_payment", "that is not a payment id; it looks like pi_...")
    return accepted(*patiently(lambda: stripe(home, "GET", f"{PAYMENTS}/{payment}")))


def cmd_charge(args: argparse.Namespace) -> dict[str, Any]:
    home = load_home()
    if not PAYMENT.match(args.payment):
        raise Problem("unknown_payment", "that is not a payment id; it looks like pi_...")
    path = f"{PAYMENTS}/{args.payment}/confirm"
    try:
        doc = accepted(*patiently(lambda: stripe(home, "POST", path, {"off_session": "true"}), after=("busy",)))
    except Problem as problem:
        if problem.answer["error"] == "policy_denied":
            return why_blocked(home, args.payment)
        if problem.answer["error"] == "old_approval":  # given yesterday, within the owner's limits for that day
            message = "This approval was only good on the day it was given. Nothing was charged. Ask once more."
            return {**problem.answer, "message": message, "next": ask_again(args.payment)}
        if problem.answer["error"] != "no_connection":
            raise
        # Never send a charge twice: Stripe knows whether it went through.
        doc = own_payment(home, args.payment)
        if doc["status"] != "succeeded":
            raise
    if doc.get("status") != "succeeded":
        raise Problem("not_charged", f"Stripe did not charge the card: {doc.get('status')}")
    total = money(doc["amount_received"], doc["currency"])
    return {"ok": True, "status": "charged", "payment": args.payment, "total": total, "card": home["card"]}


def why_blocked(home: dict[str, str], payment: str) -> dict[str, Any]:
    """OpenShell has no open route for this charge: used up, refused, not loaded, or never approved."""
    status = own_payment(home, payment)["status"]
    blocked = {"ok": False, "error": "policy_denied", "blocked_by": "openshell"}
    if status == "succeeded":
        return {**blocked, "reason": "already_charged", "message": "This bill has been charged already."}
    if status == "canceled":
        return {**blocked, "reason": "canceled", "message": "The owner refused this bill. It can never be charged."}
    chunk = load_notebook()["asked"].get(payment)
    state = decision(chunk)[0] if chunk else "unknown"
    if state == "approved_loading":
        return {**blocked, "message": "The owner said yes; the route is not open yet.", "next": f"{RUN} wait {payment}"}
    if state == "waiting":
        return {**blocked, "message": f"The owner was asked and has not answered yet. {GO_ON}"}
    ran_out = "The approval for this charge ran out before it was used."
    unasked = "Not allowed: the owner of the card has not said yes to this charge."
    return {**blocked, "message": ran_out if state == "approved" else unasked, "next": ask_again(payment)}


def ask_again(payment: str) -> str:
    """The step to a new request. What was asked before is used up, so it no longer counts as a yes."""
    if payment in load_notebook()["asked"]:
        remember("asked", payment, "")
    return f"{RUN} ask {payment}"


def still_waiting(home: dict[str, str], payment: str) -> str:
    """The visit whose bill the owner is looking at now, or nothing when they can be asked."""
    asked = load_notebook()["asked"]
    for other in payments_of(home):
        chunk = asked.get(other["id"])
        if other["id"] == payment or other["status"] != "requires_confirmation" or not chunk:
            continue
        if decision(chunk, QUEUE_PATIENCE_SECONDS)[0] == "waiting":
            return str((other.get("metadata") or {}).get("visit"))
    return ""


def note_with(draft: dict[str, Any], visit: str, text: str) -> str:
    """What the agent adds to the bill, or else what the bill says already. A question needs an answer."""
    payment, notebook = draft["id"], load_notebook()
    if text:
        billed = [line["amount_minor"] for line in json.loads(draft["metadata"].get("items") or "[]")]
        return no_lost_amount(plain(text, MOST_NOTE, "--note"), [draft["amount"], *billed], draft["currency"])
    if visit in visit_names() and payment in notebook["asked"] and unanswered(paperwork(visit), payment, notebook):
        message = "Somebody wrote about this bill since the owner was asked. Answer that in --note."
        raise Problem("answer_missing", message, next=answer_step(payment))
    return str(draft.get("description") or f"Visit {visit}")


def cmd_ask(args: argparse.Namespace) -> dict[str, Any]:
    home = load_home()
    draft = own_payment(home, args.payment)
    payment, visit = draft["id"], str((draft.get("metadata") or {}).get("visit"))
    if draft["status"] != "requires_confirmation":
        raise Problem("closed", f"There is nothing to ask: this payment is {draft['status']}.")
    chunk = load_notebook()["asked"].get(payment)
    if chunk and decision(chunk)[0] in ("approved", "approved_loading"):  # a new request would replace the yes
        message = "The owner has said yes to this bill already. Do not ask again."
        return {"ok": True, "status": "approved", "payment": payment, "message": message, "next": f"{RUN} charge {payment}"}
    note = note_with(draft, visit, args.note)
    # OpenShell keeps one request per destination: a second one would push the first off the phone.
    first = still_waiting(home, payment)
    if first:
        message = f"The owner has not answered the bill of visit {first} yet. This one goes next. {GO_ON}"
        return {"ok": True, "status": "queued", "payment": payment, "message": message}
    target = urllib.parse.urlsplit(home["stripe_url"])
    name = f"charge_{payment[-12:].lower()}"
    # The narrowest rule that lets this one charge through: one method, one exact path.
    rule = {
        "name": name,
        "endpoints": [{
            "host": target.hostname, "port": target.port or (443 if target.scheme == "https" else 80),
            "protocol": "rest", "enforcement": "enforce",
            "rules": [{"allow": {"method": "POST", "path": f"{PAYMENTS}/{payment}/confirm"}}],
        }],
        "binaries": [{"path": os.path.realpath(sys.executable)}],
    }  # fmt: skip
    proposal = {"intent_summary": note, "operations": [{"addRule": {"ruleName": name, "rule": rule}}]}
    headers = {"Content-Type": "application/json"}
    status, doc = http("POST", f"{ADVISOR_URL}/v1/proposals", json.dumps(proposal).encode(), headers, HTTP_TIMEOUT_SECONDS)
    chunks = doc.get("accepted_chunk_ids")
    if status not in (200, 202) or not chunks:
        raise Problem("not_accepted", f"OpenShell did not take the request: {json.dumps(doc)[:300]}")
    remember("asked", payment, chunks[0])
    if visit in visit_names():  # everything written about this visit so far has been dealt with
        remember("answered", payment, str(len(paperwork(visit).get("messages", []))))
    message = "The owner now sees this bill on their phone."
    return {"ok": True, "status": "waiting", "payment": payment, "message": message, "next": f"{RUN} wait {payment}"}


def cmd_wait(args: argparse.Namespace) -> dict[str, Any]:
    chunk = load_notebook()["asked"].get(args.payment)
    if not chunk:
        raise Problem("not_asked", f"the owner was not asked about {args.payment} yet")
    state, reason = decision(chunk, max(1, min(args.timeout, WAIT_MAX_SECONDS)))
    answer = {"ok": True, "status": state, "payment": args.payment}
    if state == "approved":
        return {**answer, "next": f"{RUN} charge {args.payment}"}
    if state == "refused":
        advice = "Do not charge. If the agreement or the notes show a mistake in the bill, draft a corrected one, once."
        return {**answer, "ok": False, "error": "refused", "owner_says": reason, "next": advice}
    if state == "unknown":
        raise Problem("not_asked", f"OpenShell does not know this request; ask again about {args.payment}")
    if state == "approved_loading":
        message = "The owner said yes. OpenShell is opening the route for this one charge."
        return {**answer, "message": message, "next": f"{RUN} wait {args.payment}"}
    return {**answer, "message": f"No answer yet. {GO_ON}"}


# The report


def report_line(bill: dict[str, Any]) -> str:
    tail = {
        "charged": lambda: f"charged {bill['total']} ({bill['payment']})",
        "no charge": lambda: f"no charge: {bill['why']}",
        "open": lambda: "open: nobody has decided about this bill yet",
        "drafted": lambda: f"drafted, not asked yet, {bill['total']} ({bill['payment']})",
        "waiting": lambda: f"waiting for the owner, {bill['total']} ({bill['payment']})",
        "queued": lambda: f"goes to the owner next, {bill['total']} ({bill['payment']})",
        "question": lambda: f"the owner asked something about {bill['total']} ({bill['payment']})",
        "approved": lambda: f"approved, not charged yet, {bill['total']} ({bill['payment']})",
        "refused": lambda: f"refused by the owner, {bill['total']}: {bill['owner_says'] or 'no reason given'}",
    }[bill["bill"]]
    return f"{bill['visit']}  {tail()}"


def cmd_report(args: argparse.Namespace) -> dict[str, Any]:
    """The facts come from Stripe and OpenShell; the agent can only add a remark."""
    today = cmd_today(args)
    lines = [report_line(bill) for bill in today["visits"]]
    day = time.strftime("%Y-%m-%d")
    remark = [f"Agent's remark: {plain(args.note, MOST_REMARK, '--note')}", ""] if args.note else []
    text = "\n".join([f"# {today['home']}, {day}", "", *(f"- {line}" for line in lines), "", *remark])
    folder = DESK / "reports"
    folder.mkdir(exist_ok=True)
    (folder / f"{day}.md").write_text(text, encoding="utf-8")
    return {"ok": True, "file": f"reports/{day}.md", "lines": lines}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="desk.py", description="The billing desk for one home")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("today").set_defaults(run=cmd_today)
    commands.add_parser("news").set_defaults(run=cmd_news)
    commands.add_parser("agreement").set_defaults(run=cmd_agreement)
    prices = commands.add_parser("prices")
    prices.add_argument("--q", default="")
    prices.set_defaults(run=cmd_prices)
    draft = commands.add_parser("draft")
    draft.add_argument("visit")
    draft.add_argument("--line", action="append", required=True, metavar="CODE:QTY")
    draft.add_argument("--why", required=True)
    draft.set_defaults(run=cmd_draft)
    free = commands.add_parser("no-charge")
    free.add_argument("visit")
    free.add_argument("--why", required=True)
    free.set_defaults(run=cmd_no_charge)
    charge = commands.add_parser("charge")
    charge.add_argument("payment")
    charge.set_defaults(run=cmd_charge)
    ask = commands.add_parser("ask")
    ask.add_argument("payment")
    ask.add_argument("--note", default="")
    ask.set_defaults(run=cmd_ask)
    wait = commands.add_parser("wait")
    wait.add_argument("payment")
    wait.add_argument("--timeout", type=int, default=WAIT_DEFAULT_SECONDS)
    wait.set_defaults(run=cmd_wait)
    report = commands.add_parser("report")
    report.add_argument("--note", default="")
    report.set_defaults(run=cmd_report)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        answer = args.run(args)
    except Problem as problem:
        answer = problem.answer
    print(json.dumps(answer, indent=2, ensure_ascii=False))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
