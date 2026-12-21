"""A local relay between OpenClaw and a hosted model provider.

Why it exists:

* Privacy. OpenClaw writes the computer's name and host paths into the prompt
  it sends to the model. The relay removes the computer name, the login name
  and the home folder from every request before it leaves this machine.
* The model key lives only in this process. OpenClaw talks to the relay with
  a dummy key, so neither OpenClaw's files nor the agent ever hold the key.
* A spend guard. It stops after a fixed number of requests and stops at once
  when the provider says there is no credit, instead of retrying.

It speaks the OpenAI chat-completions protocol on both sides and passes
streamed answers through unchanged.

    OPENROUTER_API_KEY=... python -m countersign.model_relay --port 18997
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_UPSTREAM = "https://openrouter.ai/api/v1"
KEY_ENV = "OPENROUTER_API_KEY"
LISTEN_HOST = "127.0.0.1"
DEFAULT_MAX_REQUESTS = 80
MAX_BODY_BYTES = 8 * 1024 * 1024
UPSTREAM_TIMEOUT_SECONDS = 300
SCUTIL = "/usr/sbin/scutil"
SCUTIL_NAMES = ("ComputerName", "LocalHostName", "HostName")
MIN_TERM_CHARS = 3
NEUTRAL_HOST = "workstation"
NEUTRAL_USER = "user"
NEUTRAL_HOME = "/home/user"
NO_CREDIT_STATUS = 402
READ_CHUNK_BYTES = 4096
CLIENT_NAME = "agent-relay"

Replacement = tuple[str, str]


def _scutil(name: str) -> str:
    try:
        done = subprocess.run(
            [SCUTIL, "--get", name], capture_output=True, text=True, timeout=2, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def local_replacements(extra: Sequence[str] = ()) -> tuple[Replacement, ...]:
    """What identifies this machine and its user, with a neutral stand-in for each."""
    hosts = {_scutil(name) for name in SCUTIL_NAMES} | {socket.gethostname()}
    hosts |= {host.removesuffix(".local") for host in hosts}
    pairs: list[Replacement] = [(str(Path.home()), NEUTRAL_HOME)]
    pairs += [(host, NEUTRAL_HOST) for host in hosts]
    pairs += [(getpass.getuser(), NEUTRAL_USER)]
    pairs += [(term, "[removed]") for term in extra]
    usable = {old: new for old, new in pairs if len(old) >= MIN_TERM_CHARS}
    # Longest first, so a full computer name goes before the login name inside it.
    return tuple(sorted(usable.items(), key=lambda pair: -len(pair[0])))


def _scrub_text(text: str, replacements: Sequence[Replacement]) -> tuple[str, int]:
    count = 0
    for old, new in replacements:
        lowered, needle = text.lower(), old.lower()
        if needle not in lowered:
            continue
        pieces, start = [], 0
        while (index := lowered.find(needle, start)) >= 0:
            pieces += [text[start:index], new]
            start = index + len(needle)
            count += 1
        text = "".join([*pieces, text[start:]])
    return text, count


def scrub(value: Any, replacements: Sequence[Replacement]) -> tuple[Any, int]:
    """Copy of a JSON value with every private term replaced; also how many were found."""
    if isinstance(value, str):
        return _scrub_text(value, replacements)
    if isinstance(value, list):
        items = [scrub(item, replacements) for item in value]
        return [item for item, _ in items], sum(count for _, count in items)
    if isinstance(value, dict):
        pairs = {key: scrub(item, replacements) for key, item in value.items()}
        return {key: item for key, (item, _) in pairs.items()}, sum(c for _, c in pairs.values())
    return value, 0


@dataclass
class Guard:
    """Counts requests and remembers when the provider refused for lack of credit."""

    max_requests: int
    sent: int = 0
    no_credit: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def admit(self) -> str:
        """Empty string when the request may go out; otherwise why not."""
        with self.lock:
            if self.no_credit:
                return "the model provider reported that the account has no credit"
            if self.sent >= self.max_requests:
                return f"this relay run already sent its {self.max_requests} requests"
            self.sent += 1
            return ""

    def saw_status(self, status: int) -> None:
        if status == NO_CREDIT_STATUS:
            with self.lock:
                self.no_credit = True


@dataclass(frozen=True)
class Relay:
    upstream: str
    key: str
    replacements: tuple[Replacement, ...]
    guard: Guard
    log: Callable[[dict[str, Any]], None]

    def forward(self, body: dict[str, Any]) -> tuple[int, Any, dict[str, Any]]:
        """Send one scrubbed request upstream; returns (status, response or error bytes, log entry)."""
        clean, found = scrub(body, self.replacements)
        data = json.dumps(clean).encode("utf-8")
        entry = {"model": clean.get("model"), "request_bytes": len(data), "redactions": found}
        refusal = self.guard.admit()
        if refusal:
            error = json.dumps({"error": {"message": f"relay: {refusal}", "type": "relay_guard"}})
            return 429, error.encode("utf-8"), {**entry, "status": 429, "refused_by": "relay"}
        request = urllib.request.Request(
            self.upstream.rstrip("/") + "/chat/completions",
            data=data,
            method="POST",
            # Only these headers leave the machine; nothing from the caller is passed on.
            headers={
                "Authorization": f"Bearer {self.key}",
                "Content-Type": "application/json",
                "User-Agent": CLIENT_NAME,
            },
        )
        try:
            response = urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            self.guard.saw_status(exc.code)
            return exc.code, exc.read(), {**entry, "status": exc.code}
        except (urllib.error.URLError, OSError) as exc:
            error = json.dumps({"error": {"message": f"relay: provider unreachable ({exc})"}})
            return 502, error.encode("utf-8"), {**entry, "status": 502}
        return response.status, response, {**entry, "status": response.status}


def _usage_from(tail: bytes) -> dict[str, Any] | None:
    """Token usage out of the last part of an answer (JSON body or event stream)."""
    for line in reversed(tail.decode("utf-8", errors="replace").splitlines()):
        text = line.removeprefix("data:").strip()
        if '"usage"' not in text:
            continue
        try:
            usage = json.loads(text).get("usage")
        except ValueError:
            continue
        if isinstance(usage, dict):
            return {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens", "cost") if k in usage}
    return None


def make_handler(relay: Relay) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, status: int, payload: bytes, content_type: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._send(200, json.dumps({"object": "list", "data": []}).encode("utf-8"))

        def do_POST(self) -> None:
            started = time.monotonic()
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= MAX_BODY_BYTES:
                    raise ValueError("bad length")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or not self.path.rstrip("/").endswith("/chat/completions"):
                    raise ValueError("not a chat completion request")
            except ValueError:
                self._send(400, json.dumps({"error": {"message": "relay: malformed request"}}).encode("utf-8"))
                return
            status, answer, entry = relay.forward(body)
            if isinstance(answer, bytes):
                self._send(status, answer)
                tail = answer[-READ_CHUNK_BYTES:]
            else:
                tail = self._stream(status, answer)
            relay.log({**entry, "usage": _usage_from(tail), "ms": int((time.monotonic() - started) * 1000)})

        def _stream(self, status: int, response: Any) -> bytes:
            """Pass the provider's answer through as it arrives; returns its last bytes."""
            self.send_response(status)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            tail = b""
            with response:
                while chunk := response.read1(READ_CHUNK_BYTES):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    tail = (tail + chunk)[-2 * READ_CHUNK_BYTES :]
            return tail

    return Handler


def _file_logger(path: Path) -> Callable[[dict[str, Any]], None]:
    lock = threading.Lock()

    def write(entry: dict[str, Any]) -> None:
        stamped = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **entry}
        with lock, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(stamped) + "\n")

    return write


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-scrubbing relay to a hosted model provider")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--log", type=Path, default=Path("logs/model-relay.jsonl"))
    parser.add_argument("--redact", action="append", default=[], help="extra text to remove")
    args = parser.parse_args(argv)
    key = os.environ.get(KEY_ENV, "")
    if not key:
        print(f"cannot start: {KEY_ENV} is not set", file=sys.stderr)
        return 2
    if not args.upstream.startswith("https://") and not args.upstream.startswith("http://127.0.0.1"):
        print("cannot start: the upstream must be an https address", file=sys.stderr)
        return 2
    args.log.parent.mkdir(parents=True, exist_ok=True)
    replacements = local_replacements(args.redact)
    relay = Relay(args.upstream, key, replacements, Guard(args.max_requests), _file_logger(args.log))
    server = ThreadingHTTPServer((LISTEN_HOST, args.port), make_handler(relay))
    print(
        f"model relay on http://{LISTEN_HOST}:{args.port}/v1, removing {len(replacements)} private "
        f"term(s), at most {args.max_requests} requests",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
