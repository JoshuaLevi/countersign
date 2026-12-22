"""A stand-in for Telegram's Bot API on this machine: it takes messages and shows them to nobody."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BOT = {"id": 123456, "is_bot": True, "first_name": "Blue Heron Pools", "username": "blueheron_bot"}
NEWS_SECONDS = 5  # how long Telegram keeps a bot waiting that asks for news


@dataclass
class Telegram:
    address: str = ""
    messages: list[tuple[str, str]] = field(default_factory=list)  # (chat, text), as they came in

    def answer(self, method: str, asked: dict[str, Any]) -> Any:
        if method == "sendMessage":
            chat, text = str(asked["chat_id"]), str(asked["text"])
            self.messages.append((chat, text))
            sent = {"message_id": len(self.messages), "date": int(time.time()), "from": BOT, "text": text}
            return {**sent, "chat": {"id": int(chat), "type": "private"}}
        if method == "getUpdates":
            time.sleep(NEWS_SECONDS)
            return []
        return BOT if method == "getMe" else True


@contextmanager
def telegram() -> Iterator[Telegram]:
    taken = Telegram()

    class Api(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            method = self.path.partition("?")[0].rsplit("/", 1)[-1]
            asked = json.loads(body) if body.startswith(b"{") else {}
            raw = json.dumps({"ok": True, "result": taken.answer(method, asked)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST

        def log_message(self, format: str, *args: Any) -> None:
            """Quiet: what matters is on the page."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    server.daemon_threads = True
    taken.address = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield taken
    finally:
        server.shutdown()
        server.server_close()
