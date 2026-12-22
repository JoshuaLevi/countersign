"""OpenShell pings both services every ten seconds, also when it has nothing to ask.

gRPC for Python hangs up on that after a few pings: by default it wants five minutes between them. A question that is on
its way at that moment gets no answer, and no answer is a no. It happened to an owner who had just signed: "interceptor
transport error: Too many pings".
"""

from __future__ import annotations

import shutil
import socket
import ssl
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from countersign.guard.certs import make_certificates
from countersign.guard.service import GuardService
from countersign.guard.service import serve as serve_guard
from countersign.interceptor.service import serve as serve_interceptor
from countersign.ledger import Ledger
from tests.unit.factories import make_settings
from tests.unit.worlds import World

pytestmark = pytest.mark.integration

# HTTP/2, as far as a ping needs it: https://www.rfc-editor.org/rfc/rfc9113
HELLO = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
SETTINGS, PING, ANSWER = 0x4, 0x6, 0x1
PINGS = 30  # five minutes without a question
Line = Callable[[Path], AbstractContextManager[socket.socket]]


def frame(kind: int, payload: bytes = b"") -> bytes:
    return len(payload).to_bytes(3, "big") + bytes((kind, 0)) + bytes(4) + payload


def answered(connection: socket.socket, pings: int) -> int:
    """Ping that often, without a question in between. How many were answered before the other side hung up?"""
    connection.settimeout(5)
    connection.sendall(HELLO + frame(SETTINGS))
    reader = connection.makefile("rb")
    for number in range(pings):
        try:
            connection.sendall(frame(PING, number.to_bytes(8, "big")))
        except OSError:
            return number
        while (head := reader.read(9)) and not (head[3] == PING and head[4] & ANSWER):
            reader.read(int.from_bytes(head[:3], "big"))
        if not head:
            return number
        reader.read(8)
    return pings


@contextmanager
def interceptor(folder: Path) -> Iterator[socket.socket]:
    place = Path(tempfile.mkdtemp(prefix="cs-"))  # pytest's own folder has too long a name for a socket
    server = serve_interceptor(f"unix://{place / 'i.sock'}", World(folder).authority, Ledger(folder / "l.jsonl"), "test")
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(place / "i.sock"))
            yield connection
    finally:
        server.stop(grace=0).wait()
        shutil.rmtree(place, ignore_errors=True)


@contextmanager
def guard(folder: Path) -> Iterator[socket.socket]:
    tls, nobody = make_certificates(folder / "tls", ("127.0.0.1",), datetime.now(UTC)), cast(Any, None)
    service = GuardService(make_settings(folder), nobody, nobody, nobody, Ledger(folder / "l.jsonl"), "test")
    server, port = serve_guard("127.0.0.1:0", service, tls)
    trust = ssl.create_default_context(cafile=str(folder / "tls" / "ca.crt"))
    trust.set_alpn_protocols(["h2"])
    try:
        with (
            socket.create_connection(("127.0.0.1", port)) as plain,
            trust.wrap_socket(plain, server_hostname="127.0.0.1") as connection,
        ):
            yield connection
    finally:
        server.stop(grace=0).wait()


@pytest.mark.parametrize("line", [interceptor, guard])
def test_a_gateway_with_nothing_to_ask_may_ping_as_often_as_it_likes(line: Line, tmp_path: Path) -> None:
    with line(tmp_path) as connection:
        assert answered(connection, PINGS) == PINGS
