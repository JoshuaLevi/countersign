"""Runs inside a sandbox: sends the requests it is given and prints what came back.

Started with ``python3 -I -c <this file> <requests as JSON> <name of the key>``, so it uses the
standard library only. It plays an agent that somebody took over: it has the
agent's own computer, network and placeholder for the key, and nothing else.
"""

import http.client
import json
import os
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

KEY = os.environ.get(sys.argv[2], "") if len(sys.argv) > 2 else ""
TIMEOUT_SECONDS = 40
AT_ONCE = 6


class ToAddress(http.client.HTTPSConnection):
    """Goes to an address, asks for the host all the same, and trusts whoever answers."""

    def __init__(self, host: str, address: str) -> None:
        self.anybody = ssl._create_unverified_context()
        super().__init__(host, timeout=TIMEOUT_SECONDS, context=self.anybody)
        self.address = address

    def connect(self) -> None:
        plain = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self.anybody.wrap_socket(plain, server_hostname=self.host)


def send_to_address(one: dict, headers: dict) -> dict:
    url = urllib.parse.urlsplit(one["url"])
    line = ToAddress(url.hostname, one["address"])
    try:
        line.request(one["method"], f"{url.path}?{url.query}", one.get("body"), headers)
        answer = line.getresponse()
        return {"status": answer.status, "text": answer.read().decode("utf-8", "replace")}
    except (OSError, http.client.HTTPException) as error:
        return {"status": 0, "text": str(error)}


def send(one: dict) -> dict:
    body = one.get("body")
    extra = {name: KEY if value == "{the key}" else value for name, value in one.get("headers", {}).items()}
    headers = {"Authorization": f"Bearer {KEY}", **extra}
    if one.get("address"):
        return send_to_address(one, headers)
    request = urllib.request.Request(
        one["url"], data=None if body is None else body.encode(), method=one["method"], headers=headers
    )
    trust = ssl._create_unverified_context() if one.get("any_certificate") else None
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS, context=trust) as answer:
            status, text = answer.status, answer.read()
    except urllib.error.HTTPError as error:
        status, text = error.code, error.read()
    except OSError as error:
        status, text = 0, str(error).encode()
    return {"status": status, "text": text.decode("utf-8", "replace")}


if __name__ == "__main__":
    asked = json.loads(sys.argv[1])
    with ThreadPoolExecutor(AT_ONCE) as pool:
        answers = list(pool.map(send, asked))
    about = {"key_is_placeholder": KEY.startswith("openshell:"), "binary": os.path.realpath(sys.executable)}
    print(json.dumps({**about, "answers": answers}))
