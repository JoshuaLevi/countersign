#!/usr/bin/env python3
"""One agent's way to one service, such as GitHub. Runs inside the OpenShell sandbox.

Every command prints one JSON object. Standard library only.

    python3 request.py may                              whom you work for, and what needs their yes
    python3 request.py asked                            what you asked them, and what came of it
    python3 request.py check                            whether a request gets all the way to the service
    python3 request.py GET /repos/a/b/branches --fields name,commit.sha
    python3 request.py DELETE /repos/a/b/git/refs/heads/old --why 'one plain sentence for them'

The key never reaches this script: OpenShell puts a placeholder in the environment and swaps in the
real key on the way out. What this script checks is for the agent's convenience; what protects the
service is outside the sandbox.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HOME = Path(__file__).resolve().parent
SERVICE_FILE, ASKED_FILE = HOME / "service.json", HOME / "asked.json"
# The override exists for tests; inside the sandbox the advisor is always policy.local.
ADVISOR_URL = os.environ.get("POLICY_ADVISOR_URL", "http://policy.local")
RUN = "python3 request.py"
JSON_HEADERS = {"Content-Type": "application/json"}
HTTP_TIMEOUT_SECONDS = 30
# OpenShell drops open connections while it loads a changed policy, and a service turns away what comes too fast.
RETRY_PAUSES = (0.5, 1.5, 3)
OWNER_SECONDS, GRACE_SECONDS = 6, 10
ROUTE_LOOKS, ROUTE_PAUSE = 12, 1  # after a yes OpenShell needs up to ten seconds to open the route
MOST_WHY, MOST_ANSWER = 240, 12_000
A_NO_HOLDS_SECONDS = 24 * 60 * 60
GO_ON = "Go on with the rest of your task, and tell them that this waits."
SIGNABLE = re.compile(r"(?:/[A-Za-z0-9._~-]+)+")  # what a yes can cover: an address with one meaning


class Problem(Exception):
    """Something to report as {"ok": false, ...} instead of a traceback."""

    def __init__(self, error: str, message: str, **more: Any) -> None:
        super().__init__(message)
        self.answer = {"ok": False, "error": error, "message": message, **more}


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: str
    body: bytes | None

    @property
    def name(self) -> str:
        return f"{self.method} {self.path}"


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Problem("bad_file", f"cannot read {path.name}: {exc}") from exc


def load_asked() -> dict[str, dict[str, Any]]:
    """What was put before the person this agent works for, by request."""
    return dict(read_json(ASKED_FILE)) if ASKED_FILE.exists() else {}


def remember(name: str, chunk: str, why: str) -> None:
    """The newest question comes last."""
    others = {request: item for request, item in load_asked().items() if request != name}
    asked = {**others, name: {"chunk": chunk, "why": why, "at": time.time()}}
    ASKED_FILE.write_text(json.dumps(asked, indent=2) + "\n", encoding="utf-8")


# Talking to the service and to OpenShell


def patiently(attempt: Callable[[], tuple[int, Any]], after: tuple[str, ...]) -> tuple[int, Any]:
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
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, {"text": raw.decode("utf-8", "replace")[:300]}


def once(service: dict[str, Any], asked: Request) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {os.environ.get(service['key'], '')}", "Accept": "application/json"}
    if asked.body is not None:
        headers = {**headers, **JSON_HEADERS}
    query = f"?{asked.query}" if asked.query else ""
    url = f"{service['url']}{asked.path}{query}"
    status, doc = http(asked.method, url, asked.body, headers, HTTP_TIMEOUT_SECONDS)
    if status == 429 or (status == 403 and word(doc, "error") == "middleware_failed"):
        raise Problem("busy", "The service cannot be reached for a moment. Nothing was changed. Stop here and say so.")
    return status, doc


def word(doc: Any, name: str) -> str:
    value = doc.get(name) if isinstance(doc, dict) else None
    return value if isinstance(value, str) else ""


def send(service: dict[str, Any], asked: Request) -> tuple[int, Any]:
    """The service's answer; raises ``Problem`` with who refused, and why."""
    reads = asked.method in ("GET", "HEAD")
    try:
        status, doc = patiently(lambda: once(service, asked), ("busy", "no_connection") if reads else ("busy",))
    except Problem as problem:
        if reads or problem.answer["error"] != "no_connection":
            raise
        message = "The connection was lost, so it may have happened. Look at the service before you try again."
        raise Problem("no_answer", message) from problem
    if status < 400:
        return status, doc
    error = word(doc, "error")
    if status == 403 and error == "policy_denied":
        raise Problem("policy_denied", "The sandbox does not allow this request.", blocked_by="openshell")
    if status == 403 and error.startswith("middleware"):
        reason = word(doc, "reason_code") or error
        message = "The guard in front of the service refused this. Report it; do not try another way."
        raise Problem(reason, message, blocked_by="guard")
    raise Problem(f"http_{status}", (word(doc, "message") or json.dumps(doc))[:300])


def decision(chunk: str, seconds: int = 1) -> tuple[str, str]:
    """What they decided about one request, and the reason of a no."""
    if not chunk:
        return "unknown", ""
    url = f"{ADVISOR_URL}/v1/proposals/{chunk}/wait?timeout={seconds}"
    status, doc = patiently(lambda: http("GET", url, None, {}, seconds + GRACE_SECONDS), ("no_connection",))
    state = word(doc, "status")
    if state == "approved":
        return ("approved" if doc.get("policy_reloaded") else "approved_loading"), ""
    if state == "rejected":
        reason = word(doc, "rejection_reason")
        # OpenShell drops a request itself when a newer one comes in. That is not their no.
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


# What needs a yes, and asking for it


def stars(pattern: str, name: str) -> tuple[str, ...] | None:
    """What each star of a pattern such as "GET /repos/*/pulls" stands for; ``None`` for another request."""
    shape = re.escape(pattern).replace(r"\*\*", "(.+)").replace(r"\*", "([^/]+)")
    found = re.fullmatch(shape, name)
    return found.groups() if found else None


def words_for(service: dict[str, Any], asked: Request) -> str:
    """What they read on their phone about this request; empty when no yes covers it."""
    for pattern, words in service["needs_a_yes"].items():
        found = stars(pattern, asked.name)
        if found is not None:
            for number, value in enumerate(found, start=1):
                words = words.replace(f"{{{number}}}", value)
            return str(words)
    return ""


def still_waiting(name: str) -> str:
    """The request that they are looking at now, or nothing when they can be asked."""
    others = ((request, item["chunk"]) for request, item in load_asked().items() if request != name)
    return next((request for request, chunk in others if decision(chunk)[0] == "waiting"), "")


def put_before_them(service: dict[str, Any], asked: Request, why: str) -> str:
    """Ask OpenShell for the one route this request needs. The person this agent works for decides about it.

    OpenShell keeps one request per destination, so a newer one replaces the one before it.
    """
    target, name = urllib.parse.urlsplit(service["url"]), f"ask_{time.time_ns():x}"
    # The narrowest rule that lets this one request through: one method, one exact path.
    rule = {
        "name": name,
        "endpoints": [{
            "host": target.hostname, "port": target.port or (443 if target.scheme == "https" else 80),
            "protocol": "rest", "enforcement": "enforce",
            "rules": [{"allow": {"method": asked.method, "path": asked.path}}],
        }],
        "binaries": [{"path": os.path.realpath(sys.executable)}],
    }  # fmt: skip
    proposal = {"intent_summary": why, "operations": [{"addRule": {"ruleName": name, "rule": rule}}]}
    status, doc = http("POST", f"{ADVISOR_URL}/v1/proposals", json.dumps(proposal).encode(), JSON_HEADERS, HTTP_TIMEOUT_SECONDS)
    chunks = doc.get("accepted_chunk_ids") if isinstance(doc, dict) else None
    if status not in (200, 202) or not chunks:
        raise Problem("not_accepted", f"OpenShell did not take the request: {json.dumps(doc)[:300]}")
    remember(asked.name, str(chunks[0]), why)
    return str(chunks[0])


def plain(why: str) -> str:
    words = " ".join(why.split())
    if not words or len(words) > MOST_WHY:
        message = f"This needs a yes. Say why with --why '...', in one plain sentence of at most {MOST_WHY} characters."
        raise Problem("why", message)
    return words


def done(asked: Request, status: int, doc: Any, fields: str) -> dict[str, Any]:
    answer = picked(doc, fields) if fields else doc
    size = len(json.dumps(answer, ensure_ascii=False))
    if size > MOST_ANSWER:
        step = f"{RUN} {asked.method} '{asked.path}' --fields name,another.name"
        raise Problem("too_long", f"The answer has {size:,} characters. Ask for the fields you need.",
                      fields=field_names(doc), next=step)  # fmt: skip
    return {"ok": True, "status": "done", "http": status, "answer": answer}


def done_with_yes(service: dict[str, Any], asked: Request, status: int, doc: Any) -> dict[str, Any]:
    """Who said yes, and where. Without that an agent reports that it needed no yes, or that it gave one itself."""
    message = f"{service['whose']} said yes to this on their phone: {words_for(service, asked)}. That yes is used up now."
    answer = doc if len(json.dumps(doc)) <= MOST_ANSWER else None  # it happened, so a long answer is no reason to ask again
    return {"ok": True, "status": "done", "http": status, "answer": answer, "message": message}


def done_if_allowed(service: dict[str, Any], asked: Request) -> dict[str, Any] | None:
    """The request, or nothing when it needs a yes first."""
    try:
        return done_with_yes(service, asked, *send(service, asked))
    except Problem as problem:
        if problem.answer["error"] != "policy_denied":
            raise
        return None


def with_their_yes(service: dict[str, Any], asked: Request, why: str) -> dict[str, Any]:
    """OpenShell stopped this request: use the yes that is there, or ask for one."""
    item = load_asked().get(asked.name, {})
    state, reason = decided(item.get("chunk", ""))
    if state == "approved":  # the yes came in just now, or it was used up and has to be given again
        happened, state = done_if_allowed(service, asked), "unknown"
        if happened:
            return happened
    if state == "refused" and time.time() - item["at"] > A_NO_HOLDS_SECONDS:
        state = "unknown"
    if state != "unknown":
        return not_done(service, asked, state, reason)
    why, first = plain(why), still_waiting(asked.name)
    if first:
        message = f"They have not answered '{first}' yet, and get one question at a time. Try this one later. {GO_ON}"
        return {"ok": True, "status": "queued", "message": message}
    state, reason = decided(put_before_them(service, asked, why), OWNER_SECONDS)
    happened = done_if_allowed(service, asked) if state == "approved" else None
    return happened or not_done(service, asked, state, reason)


def not_done(service: dict[str, Any], asked: Request, state: str, reason: str) -> dict[str, Any]:
    if state == "refused":
        message = "They said no. Leave it, and do not ask again unless they bring it up themselves."
        raise Problem("refused", message, they_say=reason)
    again = f"{RUN} {asked.name}"
    if state == "unknown":
        raise Problem("not_asked", "OpenShell dropped this request before anybody answered it.", next=again)
    answer = {"ok": True, "blocked_by": "openshell", "they_read": words_for(service, asked)}
    if state == "waiting":
        message = f"The sandbox let nothing through: they have not said yes. The question is on their phone. {GO_ON}"
        return {**answer, "status": "waiting", "message": message}
    return {**answer, "status": "approved", "message": "They said yes. The route is not open yet.", "next": again}


# Reading an answer


def field(doc: Any, path: str) -> Any:
    for part in path.split("."):
        doc = doc.get(part) if isinstance(doc, dict) else None
    return doc


def picked(doc: Any, fields: str) -> Any:
    names = [name.strip() for name in fields.split(",") if name.strip()]
    if isinstance(doc, list):
        return [{name: field(item, name) for name in names} for item in doc]
    return {name: field(doc, name) for name in names}


def field_names(doc: Any) -> list[str]:
    """The names to choose from: what the first item holds, and what is one step deeper."""
    first = doc[0] if isinstance(doc, list) and doc else doc
    if not isinstance(first, dict):
        return []
    deeper = [f"{name}.{under}" for name, value in first.items() if isinstance(value, dict)
              for under, leaf in value.items() if not isinstance(leaf, (dict, list))]  # fmt: skip
    return [name for name, value in first.items() if not isinstance(value, dict)] + deeper


# The commands


def cmd_may(service: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, **{name: service[name] for name in ("whose", "url", "open", "needs_a_yes")}}


def cmd_asked() -> dict[str, Any]:
    items = []
    for name, item in load_asked().items():
        state, reason = decision(item["chunk"])
        said = {"they_say": reason} if reason else {}
        items.append({"request": name, "why": item["why"], "status": state.removesuffix("_loading"), **said})
    return {"ok": True, "asked": items}


def cmd_check(service: dict[str, Any]) -> dict[str, Any]:
    """Past the sandbox's rules, the guard and the key. Whether there is anything at this address doesn't matter."""
    readable = next((pattern for pattern in service["open"] if pattern.startswith("GET ")), "")
    if not readable:
        raise Problem("nothing_open", "There is nothing here that you may read, so there is nothing to check with.")
    address = re.sub(r"\*+", "first-look", readable.removeprefix("GET "))
    try:
        status, _ = send(service, Request("GET", address, "", None))
    except Problem as problem:
        error = problem.answer["error"]
        if not error.startswith("http_") or error == "http_401":  # no answer from the service, or it doesn't know the key
            raise
        status = int(error.removeprefix("http_"))
    return {"ok": True, "status": "reached", "http": status}


def cmd_request(service: dict[str, Any], asked: Request, why: str, fields: str) -> dict[str, Any]:
    covered = bool(words_for(service, asked))
    if covered and (asked.query or asked.body is not None):
        message = "Their yes covers an address and nothing else: leave out --json, and everything after the question mark."
        raise Problem("bare_only", message)
    try:
        return done_with_yes(service, asked, *send(service, asked)) if covered else done(asked, *send(service, asked), fields)
    except Problem as problem:
        if problem.answer["error"] != "policy_denied":
            raise
    if not covered:
        message = f"The sandbox blocks this, and it is not something they can say yes to. See '{RUN} may'. Leave it and say so."
        raise Problem("not_possible", message, blocked_by="openshell")
    if not SIGNABLE.fullmatch(asked.path):
        message = "The sandbox blocks this, and nobody can say yes to it: only letters, digits and . _ ~ - can be signed."
        raise Problem("not_signable", message, blocked_by="openshell")
    return with_their_yes(service, asked, why)


def request_from(args: argparse.Namespace) -> Request:
    address = urllib.parse.urlsplit(args.path)
    if not args.path.startswith("/") or address.netloc:
        raise Problem("path", f"Give the path only, for example: {RUN} GET /repos/owner/name/branches")
    try:
        body = json.dumps(json.loads(args.json)).encode() if args.json else None
    except ValueError as exc:
        raise Problem("json", f"--json is not JSON: {exc}") from exc
    return Request(args.what.upper(), address.path, address.query, body)


def run(args: argparse.Namespace) -> dict[str, Any]:
    if args.what == "asked":
        return cmd_asked()
    service = read_json(SERVICE_FILE)
    if args.what in ("may", "check"):
        return cmd_may(service) if args.what == "may" else cmd_check(service)
    return cmd_request(service, request_from(args), args.why, args.fields)


def parser() -> argparse.ArgumentParser:
    about = "Requests to one service. Read skills/ask-first/SKILL.md first."
    root = argparse.ArgumentParser(prog="request.py", description=about)
    root.add_argument("what", metavar="may | asked | check | METHOD", help="what you may do, what you asked, or a request")
    root.add_argument("path", nargs="?", default="", help="for a request: its path, such as /repos/owner/name/branches")
    root.add_argument("--why", default="", help="for a request that needs a yes: one plain sentence for whoever decides")
    root.add_argument("--fields", default="", help="only these fields of the answer, for example name,commit.sha")
    root.add_argument("--json", default="", help="the body of a request that needs no yes")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        answer = run(args)
    except Problem as problem:
        answer = problem.answer
    print(json.dumps(answer, indent=2, ensure_ascii=False))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
