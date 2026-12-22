"""A very small JSON-over-HTTP layer on the standard library.

Used by the payer page and the offline stand-in for Stripe, so the project runs
without a web framework. Every JSON response uses one envelope: ``{ok, data, error}``.
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

JSON_TYPE = "application/json"
LISTEN_BACKLOG = 128


class HttpError(Exception):
    """An error that maps directly to an HTTP status and a stable error code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: Mapping[str, str]
    headers: Mapping[str, str]
    body: bytes
    params: Mapping[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise HttpError(400, "malformed_json", "request body is not valid JSON") from exc


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    content_type: str = JSON_TYPE
    headers: tuple[tuple[str, str], ...] = ()


def ok(data: Any, status: int = 200) -> Response:
    payload = {"ok": True, "data": data, "error": None}
    return Response(status, json.dumps(payload).encode("utf-8"))


def failure(status: int, code: str, message: str) -> Response:
    payload = {"ok": False, "data": None, "error": {"code": code, "message": message}}
    return Response(status, json.dumps(payload).encode("utf-8"))


Handler = Callable[[Request], Response]
AccessLog = Callable[[Mapping[str, Any]], None]


class Router:
    """Immutable list of (method, path pattern, handler)."""

    def __init__(self, routes: Sequence[tuple[str, str, Handler]]) -> None:
        self._routes = tuple(
            (method.upper(), re.compile(f"^{pattern}$"), handler)
            for method, pattern, handler in routes
        )

    def dispatch(self, request: Request) -> Response:
        path_matched = False
        for method, pattern, handler in self._routes:
            match = pattern.match(request.path)
            if not match:
                continue
            path_matched = True
            if method == request.method:
                params = match.groupdict()
                return handler(
                    Request(
                        request.method,
                        request.path,
                        request.query,
                        request.headers,
                        request.body,
                        params,
                    )
                )
        if path_matched:
            raise HttpError(405, "method_not_allowed", f"{request.method} not allowed here")
        raise HttpError(404, "not_found", "no such resource")


def _handle(router: Router, request: Request) -> Response:
    try:
        return router.dispatch(request)
    except HttpError as exc:
        if exc.status >= 500 and exc.__cause__ is not None:  # the visitor gets plain words, the log the reason
            print(f"{exc.code}: {exc.__cause__}", file=sys.stderr, flush=True)
        return failure(exc.status, exc.code, exc.message)
    except Exception:  # noqa: BLE001 - last line of defence; details stay server-side
        traceback.print_exc(file=sys.stderr)
        return failure(500, "internal_error", "the server could not process this request")


def make_server(
    address: tuple[str, int],
    router: Router,
    *,
    max_body_bytes: int,
    access_log: AccessLog | None = None,
) -> ThreadingHTTPServer:
    """Build a threaded HTTP server; the caller runs ``serve_forever``."""

    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _serve(self) -> None:
            parts = urlsplit(self.path)
            headers = {key.lower(): value for key, value in self.headers.items()}
            request = Request(
                self.command, parts.path, dict(parse_qsl(parts.query)), headers, b""
            )
            try:
                length = int(headers.get("content-length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                response = failure(400, "bad_content_length", "invalid Content-Length")
            elif length > max_body_bytes:
                response = failure(413, "body_too_large", f"body exceeds {max_body_bytes} bytes")
                # The unread body would be parsed as the next request.
                self.close_connection = True
            else:
                body = self.rfile.read(length) if length else b""
                request = Request(
                    request.method, request.path, request.query, request.headers, body
                )
                response = _handle(router, request)
            self._send(response)
            if access_log is not None:
                access_log({"method": request.method, "path": request.path, "status": response.status})

        def _send(self, response: Response) -> None:
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in response.headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.body)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

        def log_message(self, format: str, *args: Any) -> None:
            return  # access logging is structured and optional, see access_log

    return _Server(address, RequestHandler)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # The default backlog of 5 resets connections when many clients arrive at
    # once, which is exactly the simultaneous-replay case we need to answer.
    request_queue_size = LISTEN_BACKLOG
