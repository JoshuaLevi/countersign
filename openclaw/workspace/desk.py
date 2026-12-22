#!/usr/bin/env python3
"""The billing desk for one customer. Runs inside the OpenShell sandbox.

Every command prints one JSON object. Standard library only.

    python3 desk.py today                    every visit, its notes, and where its bill stands
    python3 desk.py news                     what is worth waking the agent for, and nothing else
    python3 desk.py agreement                what this customer's plan covers
    python3 desk.py prices [--q TEXT]        the price list
    python3 desk.py draft VISIT --line CODE:QTY [--line CODE:QTY ...] --why "plain words" [--replace]
    python3 desk.py no-charge VISIT --why "plain words" [--replace]
    python3 desk.py charge PAYMENT           charge the card on file, or put the bill before its owner
    python3 desk.py answer PAYMENT "your answer"    when the owner asked something about the bill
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
CUSTOMER_FILE, NOTEBOOK_FILE = DESK / "customer.json", DESK / "desk.json"
CUSTOMER_FIELDS = ("company", "title", "currency", "card", "stripe_url", "id", "payment_method")
# The override exists for tests; inside the sandbox the advisor is always policy.local.
ADVISOR_URL = os.environ.get("POLICY_ADVISOR_URL", "http://policy.local")
CREDENTIAL_ENV = "STRIPE_API_KEY"
PAYMENTS = "/v1/payment_intents"
DAY = "%Y-%m-%d"
VISIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
PAYMENT = re.compile(r"^pi_[A-Za-z0-9]{10,64}$")
LINE = re.compile(r"^([A-Z0-9][A-Z0-9-]{0,19}):([0-9]{1,3}(?:\.[05])?)$")
NUMBER = re.compile(r"(?<![\d.,])(?<!\d:)[\d.,]*\d(?!\d|:\d)")  # 1,485.00 is one, a time such as 9:00 is none
ON_SITE = re.compile(r"\bin ([01]?\d|2[0-3]):([0-5]\d), out ([01]?\d|2[0-3]):([0-5]\d)\b", re.IGNORECASE)
MINUTES_IN_A_DAY = 24 * 60
HTTP_TIMEOUT_SECONDS = 30
# OpenShell drops open connections while it loads a changed policy, and Stripe turns away what comes too fast.
RETRY_PAUSES = (0.5, 1.5, 3)
PASSING_TROUBLE = ("no_connection", "busy")
OWNER_SECONDS, GRACE_SECONDS = 6, 10  # a yes within the owner's own limits comes this fast
ROUTE_LOOKS, ROUTE_PAUSE = 12, 1  # after a yes OpenShell needs up to ten seconds to open the route
MOST_WHY, MOST_ANSWER, MOST_REMARK, MOST_PAYMENTS = 240, 320, 1000, 99
MOST_REFUSALS = 2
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


def load_customer() -> dict[str, str]:
    customer = read_json(CUSTOMER_FILE, "bad_customer")
    missing = [name for name in CUSTOMER_FIELDS if not isinstance(customer.get(name), str) or not customer[name]]
    if missing:
        raise Problem("bad_customer", f"{CUSTOMER_FILE.name} is missing {', '.join(missing)}")
    return customer


def load_notebook() -> dict[str, dict[str, str]]:
    """What this desk remembers between runs: what was asked, which visits need no bill, which drafts were replaced."""
    empty: dict[str, dict[str, str]] = {"asked": {}, "answered": {}, "no_charge": {}, "replaced": {}}
    return {**empty, **read_json(NOTEBOOK_FILE, "bad_notebook")} if NOTEBOOK_FILE.exists() else empty


def write_notebook(notebook: dict[str, dict[str, str]]) -> None:
    NOTEBOOK_FILE.write_text(json.dumps(notebook, indent=2) + "\n", encoding="utf-8")


def remember(section: str, name: str, value: str) -> None:
    notebook = load_notebook()
    write_notebook({**notebook, section: {**notebook[section], name: value}})


def put_in_place_of(old: str, new: str) -> None:
    """From now on the new draft counts and the old one does not. A bill that comes back is the same draft again."""
    notebook = load_notebook()
    replaced = {**notebook["replaced"], **({old: new} if old else {})}
    write_notebook({**notebook, "replaced": {draft: by for draft, by in replaced.items() if draft != new}})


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


def stripe(customer: dict[str, str], method: str, path: str, form: dict[str, str] | None = None) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {os.environ.get(CREDENTIAL_ENV, '')}"}
    body = None
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(form).encode("ascii")
    status, doc = http(method, customer["stripe_url"].rstrip("/") + path, body, headers, HTTP_TIMEOUT_SECONDS)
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


def payments_of(customer: dict[str, str]) -> list[dict[str, Any]]:
    """Every payment on this customer's card, newest first. A draft that was replaced no longer counts."""
    query = urllib.parse.urlencode({"customer": customer["id"], "limit": MOST_PAYMENTS})
    found, replaced = accepted(*patiently(lambda: stripe(customer, "GET", f"{PAYMENTS}?{query}")))["data"], load_notebook()["replaced"]
    return [p for p in found if p["status"] == "succeeded" or p["id"] not in replaced]


def decision(chunk: str, seconds: int = 1) -> tuple[str, str]:
    """What the owner decided about one request, and the reason of a refusal."""
    if not chunk:
        return "unknown", ""
    url = f"{ADVISOR_URL}/v1/proposals/{chunk}/wait?timeout={seconds}"
    status, doc = patiently(lambda: http("GET", url, None, {}, seconds + GRACE_SECONDS))
    state = doc.get("status")
    if state == "approved":
        return ("approved" if doc.get("policy_reloaded") else "approved_loading"), ""
    if state == "rejected":
        reason = doc.get("rejection_reason") or ""
        # OpenShell drops a request itself when a newer one comes in. That is not the owner's no.
        return ("unknown", "") if reason.startswith("superseded by") else ("refused", reason)
    return ("waiting" if state == "pending" or status in (408, 504) else "unknown"), ""


def decided(chunk: str, seconds: int = 1) -> tuple[str, str]:
    """The decision, and after a yes the moment it takes OpenShell to open the route."""
    state, reason = decision(chunk, seconds)
    for _ in range(ROUTE_LOOKS):
        if state != "approved_loading":
            break
        time.sleep(ROUTE_PAUSE)
        state, reason = decision(chunk)
    return state, reason


# Reading the paperwork


def money(minor: int, currency: str) -> str:
    return f"{currency.upper()} {minor // 100:,}.{minor % 100:02d}"


def visit_names() -> list[str]:
    return sorted(path.stem for path in (DESK / "visits").glob("*.md") if VISIT.match(path.stem))


def time_on_site(notes: str) -> str:
    """The sum behind "In 10:20, out 12:30", so that nobody has to do it or forgets it: 2 h 10 min."""
    times = ON_SITE.search(notes)
    if not times:
        return ""
    came, left = (int(times[hour]) * 60 + int(times[hour + 1]) for hour in (1, 3))
    hours, minutes = divmod((left - came) % MINUTES_IN_A_DAY, 60)
    return " ".join(f"{number} {unit}" for number, unit in ((hours, "h"), (minutes, "min")) if number)


def paperwork(visit: str) -> dict[str, Any]:
    """The technician's notes, the time on site, and what others wrote about this visit afterwards."""
    notes = (DESK / "visits" / f"{visit}.md").read_text(encoding="utf-8").strip()
    on_site = time_on_site(notes)
    file = DESK / "messages.json"
    messages = read_json(file, "bad_messages").get(visit) if file.exists() else None
    more = {"on_site": on_site, "messages": messages}
    return {"notes": notes, **{name: value for name, value in more.items() if value}}


def known_visit(visit: str) -> str:
    if visit not in visit_names():
        raise Problem("unknown_visit", f"there is no visit {visit}; run '{RUN} today'")
    return visit


def price_list() -> dict[str, dict[str, str]]:
    return {item["code"]: item for item in read_json(DESK / "prices.json", "bad_prices")["prices"]}


def bill_line(text: str, prices: dict[str, dict[str, str]]) -> dict[str, Any]:
    match = LINE.match(text)
    if not match:
        raise Problem("bad_line", f"{text!r} is not CODE:QUANTITY, for example LABOR:1.5")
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


def was_read(visit: str, lines: list[dict[str, Any]]) -> str:
    """What the agent read about a bill: the agreement, everything about the visit, and its lines."""
    papers = paperwork(visit) if visit in visit_names() else {}
    agreement = (DESK / "agreement.md").read_text(encoding="utf-8")
    return "\n".join([agreement, json.dumps(papers, ensure_ascii=False), *(line["text"] for line in lines)])


def no_lost_amount(text: str, amounts: list[int], currency: str, read: str) -> str:
    """The text, unless a shell ate the start of an amount: in double quotes, "$385" becomes "85".

    A number that the agent read somewhere, such as the 2 of "2 hours", is one of its own.
    """
    whole = {form for minor in amounts for form in written(minor)}
    clipped = {form[1:] for form in whole} - whole - set(NUMBER.findall(read))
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
    state, reason = decision(notebook["asked"].get(latest["id"], ""))
    if not drafted or state == "refused":
        return {**shown(visit, "refused", latest), "owner_says": reason, **paperwork(visit)}
    if state == "waiting":
        return waiting_bill(visit, latest, notebook)
    step = {"next": f"{RUN} charge {latest['id']}"}
    if state == "unknown":
        return {**shown(visit, "drafted", latest), **step}
    return {**shown(visit, "approved", latest), "message": "The owner said yes, so no question about this bill is open. Charge it.", **step}


def unanswered(papers: dict[str, Any], payment: str, notebook: dict[str, dict[str, str]]) -> bool:
    """Whether somebody wrote about this bill since the owner was asked."""
    return len(papers.get("messages", [])) > int(notebook["answered"].get(payment, "0"))


def answer_step(payment: str) -> str:
    return f"{RUN} answer {payment} '<your answer, in whole sentences>'"


def since(payment: dict[str, Any]) -> dict[str, str]:
    """The day the owner got it, once that is not today any more. An owner who does not answer is never charged."""
    day = time.strftime(DAY, time.localtime(payment["created"]))
    return {} if day == time.strftime(DAY) else {"since": day}


def waiting_bill(visit: str, payment: dict[str, Any], notebook: dict[str, dict[str, str]]) -> dict[str, Any]:
    """With the owner now. A message that came in since they were asked still needs an answer."""
    papers = paperwork(visit)
    if not unanswered(papers, payment["id"], notebook):
        return {**shown(visit, "waiting", payment), **since(payment)}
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
    customer = load_customer()
    payments, notebook = payments_of(customer), load_notebook()
    return {
        "ok": True, "company": customer["company"], "customer": customer["title"], "card": customer["card"],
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
    load_customer()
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


def not_billed_yet(visit: str, mine: list[dict[str, Any]], replace: bool, command: str) -> str:
    """One visit, one bill. The answer is the draft that a new one replaces, if there is one."""
    for payment in mine:
        if payment["status"] == "succeeded":
            raise Problem("already_charged", f"visit {visit} has been charged already", payment=payment["id"])
        if payment["status"] == "canceled":
            continue
        step = f"{RUN} charge {payment['id']}"
        if with_the_owner(payment["id"]):
            message = f"The owner has the bill of visit {visit} already. Only they can turn it down."
            raise Problem("already_drafted", message, payment=payment["id"], next=step)
        if not replace:
            message = f"Visit {visit} has a draft of {on_it(payment)}. One bill holds every line of the visit."
            change = f"{RUN} {command} --replace --why '...'"
            raise Problem("already_drafted", message, payment=payment["id"], next=step, to_change_it=change)
        return str(payment["id"])
    return ""


def with_the_owner(payment: str) -> bool:
    return bool(load_notebook()["asked"].get(payment))


def on_it(payment: dict[str, Any]) -> str:
    lines = json.loads(payment["metadata"].get("items") or "[]")
    return f"{money(payment['amount'], payment['currency'])} ({', '.join(line['text'] for line in lines)})"


def cmd_draft(args: argparse.Namespace) -> dict[str, Any]:
    visit, why = known_visit(args.visit), plain(args.why, MOST_WHY, "--why")
    prices = price_list()
    lines = [bill_line(text, prices) for text in args.line]
    customer = load_customer()
    mine = of_visit(payments_of(customer), visit)
    old = not_billed_yet(visit, mine, args.replace, f"draft {visit} --line CODE:QTY --line CODE:QTY")
    if len([p for p in mine if p["id"] != old]) >= MOST_REFUSALS:
        raise Problem("refused_twice", "the owner refused this visit's bill twice; report it, do not ask again")
    items = json.dumps(lines, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if any((p["metadata"].get("items"), p.get("description")) == (items, why) for p in mine):
        raise Problem("refused_before", "the owner refused exactly this bill; correct it or report it")
    total = sum(line["amount_minor"] for line in lines)
    amounts = [total, *(line["amount_minor"] for line in lines)]
    no_lost_amount(why, amounts, customer["currency"], was_read(visit, lines))
    form = {
        "amount": str(total), "currency": customer["currency"], "customer": customer["id"],
        "payment_method": customer["payment_method"], "description": why,
        "metadata[visit]": visit, "metadata[items]": items,
    }  # fmt: skip
    # The guard gives the same bill the same idempotency key, so sending it twice makes one draft.
    payment = accepted(*patiently(lambda: stripe(customer, "POST", PAYMENTS, form)))
    put_in_place_of(old, payment["id"])
    return {
        "ok": True, "status": "drafted", "payment": payment["id"], "visit": visit,
        "total": money(total, customer["currency"]),
        "lines": [f"{money(line['amount_minor'], customer['currency'])}  {line['text']}" for line in lines],
        "message": "Nothing has been charged yet.", "next": f"{RUN} charge {payment['id']}",
    }  # fmt: skip


def cmd_no_charge(args: argparse.Namespace) -> dict[str, Any]:
    visit, why = known_visit(args.visit), plain(args.why, MOST_REMARK, "--why")
    old = not_billed_yet(visit, of_visit(payments_of(load_customer()), visit), args.replace, f"no-charge {visit}")
    put_in_place_of(old, "")
    remember("no_charge", visit, why)
    return {"ok": True, "visit": visit, "bill": "no charge", "why": why}


# Getting it paid


def own_payment(customer: dict[str, str], payment: str) -> dict[str, Any]:
    if not PAYMENT.match(payment):
        raise Problem("unknown_payment", "that is not a payment id; it looks like pi_...")
    return accepted(*patiently(lambda: stripe(customer, "GET", f"{PAYMENTS}/{payment}")))


def confirm(customer: dict[str, str], payment: str) -> dict[str, Any]:
    """Charge the card, once."""
    path = f"{PAYMENTS}/{payment}/confirm"
    try:
        doc = accepted(*patiently(lambda: stripe(customer, "POST", path, {"off_session": "true"}), after=("busy",)))
    except Problem as problem:
        if problem.answer["error"] != "no_connection":
            raise
        # Never send a charge twice: Stripe knows whether it went through.
        doc = own_payment(customer, payment)
        if doc["status"] != "succeeded":
            raise
    if doc.get("status") != "succeeded":
        raise Problem("not_charged", f"Stripe did not charge the card: {doc.get('status')}")
    total = money(doc["amount_received"], doc["currency"])
    return {"ok": True, "status": "charged", "payment": payment, "total": total, "card": customer["card"]}


def charged_if_allowed(customer: dict[str, str], payment: str) -> dict[str, Any] | None:
    """The charge, or nothing when the owner has to say yes first. A yes within limits holds for one day."""
    try:
        return confirm(customer, payment)
    except Problem as problem:
        if problem.answer["error"] not in ("policy_denied", "old_approval"):
            raise
        return None


def cmd_charge(args: argparse.Namespace) -> dict[str, Any]:
    """Charge the card. Where the sandbox stops that, put the exact bill before the owner of the card."""
    customer, payment = load_customer(), args.payment
    if not PAYMENT.match(payment):
        raise Problem("unknown_payment", "that is not a payment id; it looks like pi_...")
    done = charged_if_allowed(customer, payment)
    if done:
        return done
    draft, chunk = unpaid(customer, payment), load_notebook()["asked"].get(payment, "")
    state, reason = decided(chunk)
    if state == "approved":  # the yes came in just now, or it was used up and the owner has to be asked again
        done, state = charged_if_allowed(customer, payment), "unknown"
        if done:
            return done
    if chunk and state in ("unknown", "waiting") and open_question(draft):
        return {"ok": True, "status": "question", **paperwork(visit_of(draft)), "next": answer_step(payment)}
    return ask_owner(customer, draft) if state == "unknown" else not_charged(payment, state, reason)


def ask_owner(customer: dict[str, str], draft: dict[str, Any]) -> dict[str, Any]:
    """Put the bill before the owner, and charge the card when their yes is there within seconds."""
    payment, first = draft["id"], still_waiting(customer, draft["id"])
    if first:
        message = f"The owner has not answered the bill of visit {first} yet. This one goes next. {GO_ON}"
        return {"ok": True, "status": "queued", "payment": payment, "message": message}
    chunk = put_before_owner(customer, draft, draft.get("description") or f"Visit {visit_of(draft)}")
    state, reason = decided(chunk, OWNER_SECONDS)
    done = charged_if_allowed(customer, payment) if state == "approved" else None
    return done or not_charged(payment, state, reason)


def not_charged(payment: str, state: str, reason: str) -> dict[str, Any]:
    """Where a bill stands that the sandbox did not let through."""
    if state == "refused":
        raise refused(reason)
    answer = {"ok": True, "payment": payment, "blocked_by": "openshell"}
    if state == "waiting":
        message = f"The sandbox let nothing through: the owner has not said yes. They have the bill on their phone. {GO_ON}"
        return {**answer, "status": "waiting", "message": message}
    again = f"{RUN} charge {payment}"
    if state == "unknown":
        raise Problem("not_asked", "OpenShell dropped this request before anybody answered it.", next=again)
    return {**answer, "status": "approved", "message": "The owner said yes. The route is not open yet.", "next": again}


def refused(reason: str) -> Problem:
    advice = "Do not charge. If the agreement or the notes show a mistake in the bill, draft a corrected one, once."
    return Problem("refused", "The owner refused this bill. It can never be charged.", owner_says=reason, next=advice)


def not_replaced(payment: str) -> None:
    newer = load_notebook()["replaced"].get(payment)
    if newer is not None:
        step = f"{RUN} charge {newer}" if newer else f"{RUN} today"
        raise Problem("replaced", "This draft was replaced and is not charged any more.", next=step)


def unpaid(customer: dict[str, str], payment: str) -> dict[str, Any]:
    """The bill, as long as somebody can still say yes to it."""
    draft = own_payment(customer, payment)
    if draft["status"] == "succeeded":
        raise Problem("already_charged", "This bill has been charged already.", payment=payment)
    if draft["status"] == "canceled":
        raise refused(decision(load_notebook()["asked"].get(payment, ""))[1])
    not_replaced(payment)
    return draft


def visit_of(draft: dict[str, Any]) -> str:
    return str((draft.get("metadata") or {}).get("visit"))


def open_question(draft: dict[str, Any]) -> bool:
    visit = visit_of(draft)
    return visit in visit_names() and unanswered(paperwork(visit), draft["id"], load_notebook())


def still_waiting(customer: dict[str, str], payment: str) -> str:
    """The visit whose bill the owner is looking at now, or nothing when they can be asked."""
    asked = load_notebook()["asked"]
    for other in payments_of(customer):
        if other["id"] == payment or other["status"] != "requires_confirmation":
            continue
        if decision(asked.get(other["id"], ""))[0] == "waiting":
            return visit_of(other)
    return ""


def put_before_owner(customer: dict[str, str], draft: dict[str, Any], words: str) -> str:
    """Ask OpenShell for the one route this charge needs. The owner of the card decides about it.

    OpenShell keeps one request per destination, so a newer one replaces the one before it.
    """
    payment, visit = draft["id"], visit_of(draft)
    target = urllib.parse.urlsplit(customer["stripe_url"])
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
    proposal = {"intent_summary": words, "operations": [{"addRule": {"ruleName": name, "rule": rule}}]}
    headers = {"Content-Type": "application/json"}
    status, doc = http("POST", f"{ADVISOR_URL}/v1/proposals", json.dumps(proposal).encode(), headers, HTTP_TIMEOUT_SECONDS)
    chunks = doc.get("accepted_chunk_ids")
    if status not in (200, 202) or not chunks:
        raise Problem("not_accepted", f"OpenShell did not take the request: {json.dumps(doc)[:300]}")
    remember("asked", payment, chunks[0])
    if visit in visit_names():  # everything written about this visit so far has been dealt with
        remember("answered", payment, str(len(paperwork(visit).get("messages", []))))
    return str(chunks[0])


def cmd_answer(args: argparse.Namespace) -> dict[str, Any]:
    """Answer the owner's question, above the same bill. It opens nothing."""
    customer = load_customer()
    draft, chunk = unpaid(customer, args.payment), load_notebook()["asked"].get(args.payment, "")
    state, reason = decision(chunk)
    if state == "refused":
        raise refused(reason)
    if state in ("approved", "approved_loading"):  # a new request would replace the owner's yes
        message = "The owner said yes in the meantime, so this needs no answer. Charge it."
        return {"ok": True, "status": "approved", "message": message, "next": f"{RUN} charge {args.payment}"}
    if not chunk or not open_question(draft):
        raise Problem("no_question", "Nobody asked anything about this bill, so there is nothing to answer.")
    lines = json.loads(draft["metadata"].get("items") or "[]")
    amounts, read = [draft["amount"], *(line["amount_minor"] for line in lines)], was_read(visit_of(draft), lines)
    words = no_lost_amount(plain(args.text, MOST_ANSWER, "the answer"), amounts, draft["currency"], read)
    put_before_owner(customer, draft, words)
    message = f"The owner reads your answer above the same bill. {GO_ON}"
    return {"ok": True, "status": "waiting", "payment": args.payment, "message": message}


# The report


def report_line(bill: dict[str, Any]) -> str:
    waits = f"waiting for the owner since {bill['since']}" if "since" in bill else "waiting for the owner"
    tail = {
        "charged": lambda: f"charged {bill['total']} ({bill['payment']})",
        "no charge": lambda: f"no charge: {bill['why']}",
        "open": lambda: "open: nobody has decided about this bill yet",
        "drafted": lambda: f"drafted, not asked yet, {bill['total']} ({bill['payment']})",
        "waiting": lambda: f"{waits}, {bill['total']} ({bill['payment']})",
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
    day = time.strftime(DAY)
    remark = [f"Agent's remark: {plain(args.note, MOST_REMARK, '--note')}", ""] if args.note else []
    text = "\n".join([f"# {today['customer']}, {day}", "", *(f"- {line}" for line in lines), "", *remark])
    folder = DESK / "reports"
    folder.mkdir(exist_ok=True)
    (folder / f"{day}.md").write_text(text, encoding="utf-8")
    return {"ok": True, "file": f"reports/{day}.md", "lines": lines}


def parser() -> argparse.ArgumentParser:
    about = "The billing desk for one customer. Read skills/card-on-file/SKILL.md first: it has the order of work."
    root = argparse.ArgumentParser(prog="desk.py", description=about)
    commands = root.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, run: Callable[[argparse.Namespace], dict[str, Any]], text: str) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=text, description=text)
        added.set_defaults(run=run)
        return added

    def may_replace(bill: argparse.ArgumentParser) -> None:
        text = "in the place of this visit's draft, as long as the owner does not have it"
        bill.add_argument("--replace", action="store_true", help=text)

    command("today", cmd_today, "every visit, its notes, and where its bill stands")
    command("news", cmd_news, "what is worth waking the agent for")
    command("agreement", cmd_agreement, "what this customer's plan covers")
    command("prices", cmd_prices, "the price list").add_argument("--q", default="", help="only what has this text")
    draft = command("draft", cmd_draft, "prepare the bill of one visit; charges nothing")
    draft.add_argument("visit")
    draft.add_argument("--line", action="append", required=True, metavar="CODE:QTY",
                       help="a line of the bill, by price list code; repeat it for every line of the bill")  # fmt: skip
    draft.add_argument("--why", required=True, help="two whole sentences for the owner, 240 characters at most, no amounts")
    may_replace(draft)
    free = command("no-charge", cmd_no_charge, "the plan covers this visit, so there is no bill")
    free.add_argument("visit")
    free.add_argument("--why", required=True, help="one plain sentence")
    may_replace(free)
    command("charge", cmd_charge, "charge the card on file, or put the bill before its owner").add_argument("payment")
    answer = command("answer", cmd_answer, "answer the owner's question about a bill")
    answer.add_argument("payment")
    answer.add_argument("text", help="one or two whole sentences")
    command("report", cmd_report, "write the day's report").add_argument("--note", default="", help="remark for the office")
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
