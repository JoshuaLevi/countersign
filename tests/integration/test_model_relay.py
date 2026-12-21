"""The model relay against a fake provider: scrubbing, key handling, spend guard."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from countersign.model_relay import Guard, Relay, local_replacements, make_handler, scrub

pytestmark = pytest.mark.integration

KEY = "sk-test-not-real"
REPLACEMENTS = (
    ("/Users/alex", "/home/user"),
    ("Alex's MacBook Pro", "workstation"),
    ("Alexs-MacBook-Pro", "workstation"),
    ("alex", "user"),
)
STREAM = (
    b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
    b'data: {"choices":[{"delta":{}}],"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15,"cost":0.0001}}\n\n'
    b"data: [DONE]\n\n"
)


class Provider:
    """A fake hosted provider that records what reaches it."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                provider.requests.append({"headers": dict(self.headers), "body": body.decode()})
                self.send_response(provider.status)
                self.send_header("Content-Type", "text/event-stream" if provider.status == 200 else "application/json")
                self.end_headers()
                self.wfile.write(STREAM if provider.status == 200 else b'{"error":{"message":"no credit"}}')

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"


class Running:
    def __init__(self, max_requests: int = 5) -> None:
        self.provider = Provider()
        self.log: list[dict[str, Any]] = []
        relay = Relay(self.provider.url, KEY, REPLACEMENTS, Guard(max_requests), self.log.append)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(relay))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"

    def ask(self, body: Any, headers: dict[str, str] | None = None) -> tuple[int, str]:
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer dummy", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def close(self) -> None:
        for server in (self.server, self.provider.server):
            server.shutdown()
            server.server_close()


@pytest.fixture
def relay() -> Iterator[Running]:
    running = Running()
    try:
        yield running
    finally:
        running.close()


PROMPT = {
    "model": "vendor/model-1",
    "stream": True,
    "messages": [
        {"role": "system", "content": "Runtime: host=Alex's MacBook Pro | workspace /Users/alex/work | os=macOS"},
        {"role": "user", "content": [{"type": "text", "text": "ALEX asked: order pads (see alexs-macbook-pro)"}]},
    ],
    "tools": [{"type": "function", "function": {"name": "exec", "description": "runs in /Users/alex/work"}}],
}


def test_private_terms_never_reach_the_provider(relay: Running) -> None:
    status, answer = relay.ask(PROMPT, headers={"HTTP-Referer": "https://example.test", "X-Custom": "alex"})
    assert status == 200 and answer == STREAM.decode()
    sent = relay.provider.requests[0]
    assert "alex" not in sent["body"].lower()
    forwarded = json.loads(sent["body"])
    assert forwarded["messages"][0]["content"] == "Runtime: host=workstation | workspace /home/user/work | os=macOS"
    assert forwarded["messages"][1]["content"][0]["text"] == "user asked: order pads (see workstation)"
    assert forwarded["tools"][0]["function"]["description"] == "runs in /home/user/work"
    assert forwarded["model"] == "vendor/model-1" and forwarded["stream"] is True


def test_only_the_relays_own_headers_and_key_go_out(relay: Running) -> None:
    relay.ask(PROMPT, headers={"HTTP-Referer": "https://example.test", "X-Custom": "alex"})
    headers = {k.lower(): v for k, v in relay.provider.requests[0]["headers"].items()}
    assert headers["authorization"] == f"Bearer {KEY}"
    assert "http-referer" not in headers and "x-custom" not in headers
    assert headers["user-agent"] == "agent-relay"


def test_each_request_is_logged_with_usage_but_without_content_or_key(relay: Running) -> None:
    relay.ask(PROMPT)
    entry = relay.log[0]
    assert entry["model"] == "vendor/model-1" and entry["status"] == 200 and entry["redactions"] == 5
    assert entry["usage"] == {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15, "cost": 0.0001}
    assert KEY not in json.dumps(relay.log) and "order pads" not in json.dumps(relay.log)


def test_no_credit_stops_all_further_requests_at_once(relay: Running) -> None:
    relay.provider.status = 402
    assert relay.ask(PROMPT)[0] == 402
    status, answer = relay.ask(PROMPT)
    assert status == 429 and "no credit" in answer
    assert len(relay.provider.requests) == 1


def test_request_budget_is_enforced_locally() -> None:
    running = Running(max_requests=2)
    try:
        assert [running.ask(PROMPT)[0] for _ in range(3)] == [200, 200, 429]
        assert len(running.provider.requests) == 2
    finally:
        running.close()


def test_malformed_requests_are_not_forwarded(relay: Running) -> None:
    assert relay.ask(["not", "an", "object"])[0] == 400
    assert relay.provider.requests == []


def test_scrub_is_case_insensitive_and_leaves_the_input_untouched() -> None:
    original = {"a": ["Alex", {"b": "ALEX's file in /users/ALEX/x"}], "n": 3, "ok": True}
    cleaned, count = scrub(original, REPLACEMENTS)
    assert cleaned == {"a": ["user", {"b": "user's file in /home/user/x"}], "n": 3, "ok": True}
    assert count == 3 and original["a"][0] == "Alex"


def test_this_machines_own_names_are_covered() -> None:
    import getpass
    import socket
    from pathlib import Path

    replacements = dict(local_replacements(["Example Corp"]))
    assert replacements[str(Path.home())] == "/home/user"
    assert getpass.getuser() in replacements and "Example Corp" in replacements
    host = socket.gethostname().removesuffix(".local")
    assert len(host) < 3 or host in replacements
    lengths = [len(old) for old in replacements]
    assert lengths == sorted(lengths, reverse=True)
