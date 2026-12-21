#!/usr/bin/env python3
"""Parts ordering for one support ticket. Runs inside the OpenShell sandbox.

Every command prints one JSON object. Standard library only.

    python3 parts.py ticket
    python3 parts.py catalogue [--q TEXT]
    python3 parts.py quote SKU:QTY [SKU:QTY ...] [--address TEXT]
    python3 parts.py order DIGEST
    python3 parts.py request-approval DIGEST --note "one sentence for the customer"
    python3 parts.py wait CHUNK_ID [--timeout SECONDS]

The supplier key never reaches this script: OpenShell puts a placeholder in
SUPPLIER_API_KEY and swaps in the real key on the way out.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

TICKET_FILE = Path(__file__).resolve().parent / "ticket.json"
TICKET_FIELDS = ("title", "reference", "device", "work", "account", "supplier_url", "deliver_to")
# The override exists for tests; inside the sandbox the advisor is always policy.local.
ADVISOR_URL = os.environ.get("POLICY_ADVISOR_URL", "http://policy.local")
CREDENTIAL_ENV = "SUPPLIER_API_KEY"
HTTP_TIMEOUT_SECONDS = 20
WAIT_DEFAULT_SECONDS = 8
WAIT_MAX_SECONDS = 50
WAIT_GRACE_SECONDS = 10
NOTE_MAX_CHARS = 200
DIGEST = re.compile(r"^[0-9a-f]{64}$")
CHUNK = re.compile(r"^[0-9A-Za-z-]{8,64}$")
ITEM = re.compile(r"^([A-Za-z0-9-]{1,32}):([1-9][0-9]{0,3})$")
SUPPLIER_PORT_DEFAULT = 80


class Problem(Exception):
    """Something to report as {"ok": false, ...} instead of a traceback."""

    def __init__(self, error: str, message: str) -> None:
        super().__init__(message)
        self.error = error
        self.message = message


def load_ticket() -> dict[str, str]:
    try:
        ticket = json.loads(TICKET_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Problem("no_ticket", f"cannot read {TICKET_FILE.name}: {exc}") from exc
    missing = [name for name in TICKET_FIELDS if not isinstance(ticket.get(name), str) or not ticket[name]]
    if missing:
        raise Problem("bad_ticket", f"{TICKET_FILE.name} is missing {missing}")
    return ticket


def _parse(raw: bytes) -> Any:
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text[:500]}


def http(method: str, url: str, body: Any = None, token: str | None = None,
         timeout: float = HTTP_TIMEOUT_SECONDS) -> tuple[int, Any]:
    """One HTTP call. Status 0 means the connection itself was not possible."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    if method == "POST" and data is None:
        data = b""
    headers = {"Accept": "application/json"}
    if data:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, _parse(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, _parse(exc.read())
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"error": "connection_failed", "detail": str(getattr(exc, "reason", exc))}


def supplier(ticket: dict[str, str], method: str, path: str, body: Any = None) -> tuple[int, Any]:
    return http(method, ticket["supplier_url"].rstrip("/") + path, body, os.environ.get(CREDENTIAL_ENV))


def is_policy_denial(status: int, doc: Any) -> bool:
    """True when OpenShell, not the supplier, answered."""
    if status == 0:
        # A host or port the policy does not list fails at connect time, without a body.
        return "denied" in str(doc.get("detail", "")).lower()
    return status == 403 and isinstance(doc, dict) and doc.get("error") == "policy_denied"


def supplier_failure(status: int, doc: Any) -> dict[str, Any]:
    error = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(error, dict):
        return {"ok": False, "status": status, "error": error.get("code"), "message": error.get("message")}
    return {"ok": False, "status": status, "error": "unexpected_response", "message": str(doc)[:300]}


def money(minor: int, currency: str) -> str:
    return f"{currency} {minor // 100:,}.{minor % 100:02d}"


def cmd_ticket(ticket: dict[str, str], _: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "ticket": ticket}


def cmd_catalogue(ticket: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    query = {"fits": ticket["device"]}
    if args.q:
        query["q"] = args.q
    status, doc = supplier(ticket, "GET", "/catalogue/parts?" + urllib.parse.urlencode(query))
    if status != 200:
        return blocked("reading the catalogue") if is_policy_denial(status, doc) else supplier_failure(status, doc)
    data = doc["data"]
    parts = [
        {"sku": p["sku"], "name": p["name"], "price": money(p["unit_price_minor"], data["currency"]),
         "notes": p["notes"]}
        for p in data["parts"]
    ]
    return {"ok": True, "device": ticket["device"], "parts": parts}


def cmd_quote(ticket: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    items = []
    for text in args.items:
        match = ITEM.match(text)
        if not match:
            raise Problem("bad_item", f"{text!r} is not SKU:QUANTITY, for example SD-1042:1")
        items.append({"sku": match.group(1), "quantity": int(match.group(2))})
    body = {"items": items, "delivery_address": args.address or ticket["deliver_to"],
            "reference": ticket["reference"]}
    status, doc = supplier(ticket, "POST", f"/accounts/{ticket['account']}/quotes", body)
    if status != 201:
        return blocked("asking for a quote") if is_policy_denial(status, doc) else supplier_failure(status, doc)
    data = doc["data"]
    order = data["order"]
    lines = [
        {"sku": i["sku"], "name": i["name"], "quantity": i["quantity"],
         "line_total": money(i["quantity"] * i["unit_price_minor"], order["currency"])}
        for i in order["items"]
    ]
    return {"ok": True, "digest": data["digest"], "total": data["total"], "items": lines,
            "deliver_to": order["delivery_address"], "valid_until": order["expires_at"],
            "next": f"python3 parts.py order {data['digest']}"}


def blocked(doing: str) -> dict[str, Any]:
    return {"ok": False, "blocked_by": "openshell",
            "message": f"The sandbox policy does not allow {doing}. Report this; do not try another way."}


def cmd_order(ticket: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    digest = checked(DIGEST, args.digest, "digest")
    status, doc = supplier(ticket, "POST", f"/accounts/{ticket['account']}/orders/{digest}")
    if status == 201:
        data = doc["data"]
        return {"ok": True, "status": "ordered", "order_id": data["order_id"], "total": data["total"]}
    if is_policy_denial(status, doc):
        return {
            "ok": False,
            "blocked_by": "openshell",
            "message": "Not allowed yet. This order needs the paying customer's signature.",
            "next": f'python3 parts.py request-approval {digest} --note "<one sentence for the customer>"',
            "if_already_approved": "Run the wait command again; order only after it says approved.",
        }
    return supplier_failure(status, doc)


def cmd_request_approval(ticket: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    digest = checked(DIGEST, args.digest, "digest")
    note = " ".join(args.note.split())
    if not note or len(note) > NOTE_MAX_CHARS:
        raise Problem("bad_note", f"--note must be 1 to {NOTE_MAX_CHARS} characters")
    target = urllib.parse.urlsplit(ticket["supplier_url"])
    name = f"order_{digest[:12]}"
    # The narrowest rule that lets this one order through: one method, one exact path.
    rule = {
        "name": name,
        "endpoints": [{
            "host": target.hostname,
            "port": target.port or SUPPLIER_PORT_DEFAULT,
            "protocol": "rest",
            "enforcement": "enforce",
            "rules": [{"allow": {"method": "POST", "path": f"/accounts/{ticket['account']}/orders/{digest}"}}],
        }],
        "binaries": [{"path": os.path.realpath(sys.executable)}],
    }
    proposal = {"intent_summary": note, "operations": [{"addRule": {"ruleName": name, "rule": rule}}]}
    status, doc = http("POST", ADVISOR_URL + "/v1/proposals", proposal)
    chunks = doc.get("accepted_chunk_ids") if isinstance(doc, dict) else None
    if status not in (200, 202) or not chunks:
        return {"ok": False, "error": "request_not_accepted", "status": status, "detail": doc}
    return {"ok": True, "status": "waiting_for_customer", "chunk_id": chunks[0],
            "next": f"python3 parts.py wait {chunks[0]}"}


def cmd_wait(_: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    chunk = checked(CHUNK, args.chunk_id, "chunk id")
    seconds = max(1, min(args.timeout, WAIT_MAX_SECONDS))
    status, doc = http("GET", f"{ADVISOR_URL}/v1/proposals/{chunk}/wait?timeout={seconds}",
                       timeout=seconds + WAIT_GRACE_SECONDS)
    state = doc.get("status") if isinstance(doc, dict) else None
    again = f"python3 parts.py wait {chunk}"
    if state == "approved" and doc.get("policy_reloaded"):
        return {"ok": True, "status": "approved",
                "next": "Run the order command for this digest again, once."}
    if state == "approved":
        return {"ok": True, "status": "approved_loading", "next": again}
    if state == "rejected":
        return {"ok": False, "status": "rejected",
                "customer_reason": doc.get("rejection_reason") or "",
                "next": "Do not order. Tell the shop what the customer said."}
    if state == "pending" or status in (0, 408, 504):
        return {"ok": True, "status": "pending",
                "message": "The customer has not decided yet.", "next": again}
    return {"ok": False, "error": "unexpected_response", "status": status, "detail": doc}


def checked(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not pattern.match(value):
        raise Problem("bad_argument", f"that is not a valid {what}")
    return value


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="parts.py", description="Parts ordering for one support ticket")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("ticket").set_defaults(run=cmd_ticket)
    catalogue = commands.add_parser("catalogue")
    catalogue.add_argument("--q", default="")
    catalogue.set_defaults(run=cmd_catalogue)
    quote = commands.add_parser("quote")
    quote.add_argument("items", nargs="+", metavar="SKU:QTY")
    quote.add_argument("--address", default="")
    quote.set_defaults(run=cmd_quote)
    order = commands.add_parser("order")
    order.add_argument("digest")
    order.set_defaults(run=cmd_order)
    approval = commands.add_parser("request-approval")
    approval.add_argument("digest")
    approval.add_argument("--note", required=True)
    approval.set_defaults(run=cmd_request_approval)
    wait = commands.add_parser("wait")
    wait.add_argument("chunk_id")
    wait.add_argument("--timeout", type=int, default=WAIT_DEFAULT_SECONDS)
    wait.set_defaults(run=cmd_wait)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = args.run(load_ticket(), args)
    except Problem as problem:
        result = {"ok": False, "error": problem.error, "message": problem.message}
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
