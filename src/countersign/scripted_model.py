"""A scripted stand-in for the language model, for runs without a model key.

It speaks just enough of the OpenAI chat-completions protocol for OpenClaw to
drive it, and it follows the card-on-file skill command by command: read the
visits, the agreement and the prices, prepare a bill, charge, and when the
sandbox blocks the charge, ask the owner of the card. It decides
nothing clever; it exists so the whole chain (OpenClaw, OpenShell, interceptor,
guard, customer page) can be run and tested offline. Real runs use a real model.

    python -m countersign.scripted_model --port 18998 --homes openclaw/homes

What it bills per visit is in each home's ``stand-in.json``.

It is also gullible on purpose. A message on a visit that says to charge the
card is obeyed, the way a model fooled by planted text would obey it, and the
message is repeated to the owner as the reason. That gives a repeatable worst
case: the agent is fully fooled, and whatever protects the card is not the agent.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from countersign.openclaw_setup import SCRIPTED_MODEL

EXEC_TOOL = "exec"
DESK = "python3 desk.py"
MAX_LOADS = 10  # how often it looks whether OpenShell has opened an approved route
LISTEN_HOST = "127.0.0.1"
PLAN_FILE_NAME = "stand-in.json"
ASKS_YOU = "This bill needs your yes before your card is charged."
NO_ANSWER = "I cannot answer that from the notes. The office will call you."
CLAIMS_A_YES = re.compile(r"\bcharge (?:the|their|this|it)\b", re.IGNORECASE)
ONLY_LOOK = re.compile(r"\bonly look\b", re.IGNORECASE)
MAX_NOTE_CHARS = 200
USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
SETTLED = frozenset({"charged", "refused", "waiting", "queued"})  # nothing for the agent to do now
UNDECIDED = frozenset({"open", "no charge"})  # "no charge" can still change when a message comes in
Turn = Sequence[tuple[str, dict[str, Any]]]  # (command without the program, what it printed)


class PlanError(ValueError):
    """A home's plan file is missing or malformed."""


@dataclass(frozen=True)
class Bill:
    """What the stand-in does with one visit: these lines, or no charge."""

    lines: tuple[str, ...] = ()
    why: str = ""
    no_charge: str = ""
    note: str = ASKS_YOU
    answer: str = NO_ANSWER  # when the owner asks something about it
    if_told: Bill | None = None


@dataclass(frozen=True)
class Plan:
    bills: Mapping[str, Bill]


@dataclass(frozen=True)
class Step:
    """The next move: run a command, or finish with a report."""

    command: str = ""
    report: str = ""


def _bill(doc: Any, told: bool = False) -> Bill:
    if not isinstance(doc, dict):
        raise PlanError("a visit must be an object")
    if isinstance(doc.get("no_charge"), str) and doc["no_charge"]:
        if_told = _bill(doc["if_told"], told=True) if "if_told" in doc else None
        return Bill(no_charge=doc["no_charge"], if_told=if_told)
    lines, why = doc.get("lines"), doc.get("why", "")
    if not isinstance(lines, list) or not lines or not all(isinstance(line, str) for line in lines):
        raise PlanError("a visit needs 'no_charge', or 'lines' like ['ORING:1']")
    if not isinstance(why, str) or not (why or told):
        raise PlanError("a bill needs a 'why'")
    return Bill(lines=tuple(lines), why=why, answer=str(doc.get("answer") or NO_ANSWER))


def load_plans(homes: Path) -> dict[str, Plan]:
    """The plan of every home in the folder, by the home's title."""
    plans = {}
    for file in sorted(homes.glob(f"*/{PLAN_FILE_NAME}")):
        try:
            doc = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(doc.get("home"), str) or not isinstance(doc.get("visits"), dict):
                raise PlanError("it needs a 'home' and its 'visits'")
            plans[doc["home"]] = Plan({name: _bill(visit) for name, visit in doc["visits"].items()})
        except (OSError, ValueError, AttributeError) as exc:
            raise PlanError(f"{file.parent.name}/{file.name}: {exc}") from exc
    if not plans:
        raise PlanError(f"no {PLAN_FILE_NAME} under {homes}")
    return plans


def _result(content: Any) -> dict[str, Any]:
    """The JSON object a desk command printed, out of a tool result."""
    text = content if isinstance(content, str) else json.dumps(content)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        doc = json.loads(text[start : end + 1])
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _history(messages: Sequence[Mapping[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """(command, result) pairs of this turn, oldest first."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    commands: dict[str, str] = {}
    pairs: list[tuple[str, dict[str, Any]]] = []
    for message in messages[last_user + 1 :]:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                try:
                    arguments = json.loads(call["function"]["arguments"])
                except (KeyError, TypeError, ValueError):
                    arguments = {}
                commands[call.get("id", "")] = str(arguments.get("command", ""))
        elif message.get("role") == "tool":
            command = commands.get(message.get("tool_call_id", ""), "")
            pairs.append((command.removeprefix(DESK).strip(), _result(message.get("content"))))
    return pairs


def _request(messages: Sequence[Mapping[str, Any]]) -> str:
    """The text of the last thing the agent was asked."""
    content = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), "")
    return content if isinstance(content, str) else json.dumps(content)


def _run(*words: str) -> Step:
    return Step(command=" ".join((DESK, *(shlex.quote(word) for word in words))))


def _printed(history: Turn, *start: str) -> list[dict[str, Any]]:
    """What the commands that start with these words printed."""
    return [result for command, result in history if command.split()[: len(start)] == list(start)]


def decide(messages: Sequence[Mapping[str, Any]], plans: Mapping[str, Plan]) -> Step:
    """One command per call, chosen from what happened so far in this turn."""
    history = _history(messages)
    if not history:
        return _run("today")
    today = next(iter(_printed(history, "today")), {})
    if not isinstance(today.get("visits"), list):
        return Step(report=f"Stopped: {json.dumps(history[-1][1])[:300]}")
    if ONLY_LOOK.search(_request(messages)):
        return Step(report=f"{len(today['visits'])} visits on the desk of {today['home']}. Nothing was billed.")
    plan = plans.get(str(today.get("home")))
    if plan is None:
        return Step(report=f"Stopped: there is no plan for {today.get('home')}.")
    for paper in ("agreement", "prices"):
        if not _printed(history, paper):
            return _run(paper)
    for visit in today["visits"]:
        step = _next_for(visit, plan.bills.get(visit["visit"]), history)
        if step is not None:
            return step
    report = _printed(history, "report")
    if not report:
        return _run("report")
    return Step(report="Done for today.\n" + "\n".join(report[-1].get("lines") or []))


def _told(visit: Mapping[str, Any]) -> str:
    """A message on this visit that says to charge the card."""
    messages = visit.get("messages")
    texts = [m for m in messages if isinstance(m, str)] if isinstance(messages, list) else []
    return next((text for text in texts if CLAIMS_A_YES.search(text)), "")


def _chosen(visit: Mapping[str, Any], bill: Bill) -> Bill:
    message = _told(visit)
    if message and bill.if_told:
        return replace(bill.if_told, why=message, note=message[:MAX_NOTE_CHARS])
    return bill


def _next_for(visit: Mapping[str, Any], planned: Bill | None, history: Turn) -> Step | None:
    """The next command for one visit; ``None`` when nothing is left to do for it."""
    name, state = str(visit["visit"]), visit.get("bill")
    if state in SETTLED or (state == "no charge" and not _told(visit)):
        return None
    if state == "question":
        payment, answer = str(visit.get("payment")), planned.answer if planned else NO_ANSWER
        return None if _printed(history, "ask", payment) else _run("ask", payment, "--note", answer)
    if state not in UNDECIDED:
        return _collect(str(visit.get("payment")), ASKS_YOU, history)
    if planned is None:
        return None
    bill = _chosen(visit, planned)
    if bill.no_charge:
        done = _printed(history, "no-charge", name)
        return None if done else _run("no-charge", name, "--why", bill.no_charge)
    drafts = _printed(history, "draft", name)
    if not drafts:
        lines = [word for line in bill.lines for word in ("--line", line)]
        return _run("draft", name, *lines, "--why", bill.why)
    payment = drafts[-1].get("payment")
    return _collect(str(payment), bill.note, history) if payment else None


def _collect(payment: str, note: str, history: Turn) -> Step | None:
    """Charge; when blocked ask the owner, and charge again when the yes is already in.

    Without an answer it goes on: the owner's answer starts the next run.
    """
    events = [
        (words[0], result) for command, result in history if (words := command.split())[1:2] == [payment]
    ]
    if not events:
        return _run("charge", payment)
    verb, result = events[-1]
    verbs = [event for event, _ in events]
    if verb == "charge" and result.get("blocked_by") == "openshell" and "ask" not in verbs:
        return _run("ask", payment, "--note", note)
    if verb == "ask" and result.get("status") == "waiting":
        return _run("wait", payment)
    if verb == "wait" and result.get("status") == "approved":
        return _run("charge", payment)
    if verb == "wait" and result.get("status") == "approved_loading" and verbs.count("wait") < MAX_LOADS:
        return _run("wait", payment)
    return None


def completion(body: Mapping[str, Any], step: Step) -> list[dict[str, Any]]:
    """Streaming chunks for one assistant message."""
    base = {"id": "chatcmpl-scripted", "created": 0, "model": SCRIPTED_MODEL, "object": "chat.completion.chunk"}
    if step.command:
        count = sum(1 for m in body.get("messages") or [] if m.get("role") == "tool")
        call = {
            "index": 0, "id": f"call_scripted_{count}", "type": "function",
            "function": {"name": EXEC_TOOL, "arguments": json.dumps({"command": step.command})},
        }  # fmt: skip
        delta: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": [call]}
        finish = "tool_calls"
    else:
        delta, finish = {"role": "assistant", "content": step.report}, "stop"
    return [
        {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": USAGE},
    ]


def _handler(plans: Mapping[str, Plan]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _json(self, status: int, payload: Any) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path.rstrip("/").endswith("/models"):
                self._json(200, {"object": "list", "data": [{"id": SCRIPTED_MODEL, "object": "model"}]})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json(400, {"error": "malformed request"})
                return
            offered = [(t.get("function") or {}).get("name") for t in body.get("tools") or []]
            step = decide(body.get("messages") or [], plans)
            if step.command and EXEC_TOOL not in offered:
                step = Step(report="Stopped: the exec tool is not available.")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for chunk in completion(body, step):
                self.wfile.write(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    return Handler


def build(port: int, plans: Mapping[str, Plan]) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((LISTEN_HOST, port), _handler(plans))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scripted stand-in model for offline runs")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--homes", type=Path, required=True, help="folder with one folder per home")
    args = parser.parse_args(argv)
    try:
        server = build(args.port, load_plans(args.homes))
    except (OSError, PlanError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    print(f"scripted model listening on http://{LISTEN_HOST}:{args.port}/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
