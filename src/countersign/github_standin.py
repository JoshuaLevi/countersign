"""A small stand-in for GitHub: one repository's branches, pull requests and comments.

    python -m countersign.github_standin --config countersign.branches.offline.json

It is there to try the example with branches without an account or a network. What
the repository holds is in repository.json, next to the example's other papers.
Paths, answers and errors are GitHub's own as far as the example needs them, and
so is the shape of that file. What changed is forgotten when it stops.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from countersign.config import ConfigError, Settings
from countersign.httpkit import Request, Response, Router, make_server
from countersign.moments import now_utc

STANDIN_TOKEN = "stand-in-token-not-a-secret"
LISTEN_HOST = "127.0.0.1"
REPOSITORY_FILE_NAME = "repository.json"  # in the folder with papers
MAX_BODY_BYTES = 64 * 1024
REPOSITORY = r"/repos/(?P<owner>[^/]+)/(?P<name>[^/]+)"


def _answer(status: int, doc: Any) -> Response:
    return Response(status, json.dumps(doc).encode())


def _error(status: int, message: str) -> Response:
    return _answer(status, {"message": message, "documentation_url": "https://docs.github.com/rest", "status": str(status)})


class GitHubDouble:
    """One repository, and the only token that opens it."""

    def __init__(self, doc: Mapping[str, Any], token: str) -> None:
        self._name, self._token = str(doc["name"]), token
        self._pulls, self._comments = tuple(doc["pulls"]), dict(doc["comments"])
        self._lock = threading.Lock()
        self._branches = tuple(doc["branches"])

    def _open(self, act: Callable[[Request], Response]) -> Callable[[Request], Response]:
        def guarded(request: Request) -> Response:
            if request.headers.get("authorization") != f"Bearer {self._token}":
                return _error(401, "Bad credentials")
            if f"{request.params['owner']}/{request.params['name']}" != self._name:
                return _error(404, "Not Found")
            return act(request)

        return guarded

    def _list_branches(self, _: Request) -> Response:
        return _answer(200, self._branches)

    def _list_pulls(self, _: Request) -> Response:
        return _answer(200, self._pulls)

    def _list_comments(self, request: Request) -> Response:
        return _answer(200, self._comments.get(request.params["number"], []))

    def _delete_branch(self, request: Request) -> Response:
        with self._lock:
            left = tuple(branch for branch in self._branches if branch["name"] != request.params["branch"])
            if left == self._branches:
                return _error(422, "Reference does not exist")
            self._branches = left
        return Response(204, b"")

    def routes(self) -> tuple[tuple[str, str, Callable[[Request], Response]], ...]:
        return (
            ("GET", f"{REPOSITORY}/branches", self._open(self._list_branches)),
            ("GET", f"{REPOSITORY}/pulls", self._open(self._list_pulls)),
            ("GET", rf"{REPOSITORY}/issues/(?P<number>\d+)/comments", self._open(self._list_comments)),
            ("DELETE", f"{REPOSITORY}/git/refs/heads/(?P<branch>.+)", self._open(self._delete_branch)),
        )


def build_router(double: GitHubDouble) -> Router:
    return Router(double.routes())


def read_repository(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return {name: doc[name] for name in ("name", "branches", "pulls", "comments")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError(f"{path} does not describe a repository: {exc!r}") from exc


def _log(entry: Mapping[str, Any]) -> None:
    print(json.dumps({"ts": now_utc().strftime("%H:%M:%S"), "github-stand-in": "request", **entry}), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stand-in for GitHub")
    parser.add_argument("--config", type=Path, required=True, help="path to the settings that name this stand-in")
    args = parser.parse_args(argv)
    try:
        settings = Settings.load(args.config)
        router = build_router(GitHubDouble(read_repository(settings.papers / REPOSITORY_FILE_NAME), STANDIN_TOKEN))
        address = LISTEN_HOST, settings.processor.port
        server = make_server(address, router, max_body_bytes=MAX_BODY_BYTES, access_log=_log)
    except (ConfigError, OSError) as exc:
        print(f"cannot start: {exc}", file=sys.stderr)
        return 2
    print(f"stand-in for GitHub listening on port {address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
