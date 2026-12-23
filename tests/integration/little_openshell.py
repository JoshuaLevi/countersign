"""The network around a sandbox, as OpenShell runs it: the rules, the real guard, the key, and somebody to ask."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from countersign.config import Settings, Tenant
from countersign.guard.requests import Asked
from countersign.guard.service import Judge
from countersign.httpkit import Request, Response
from countersign.profiles import render_profile
from countersign.verdicts import Refused
from tests.unit.worlds import FakeGateway


def _fits(pattern: str, path: str) -> bool:
    return re.fullmatch(re.escape(pattern).replace(r"\*", "[^/]+"), path) is not None


class LittleOpenShell(ABC):
    """For a world that has settings, a gateway and a guard: what happens to a request that leaves the sandbox."""

    settings: Settings
    gateway: FakeGateway
    guard: Judge

    def put_a_network_around(self, whose: Tenant, behind: str, key: str, placeholder: str) -> None:
        self.whose, self.behind, self.key, self.placeholder = whose, behind, key, placeholder
        self.refused: list[str] = []
        self.sent: list[tuple[str, str]] = []
        self.loses: list[str] = []  # methods whose next answer never reaches the sandbox
        self.too_busy = 0  # how many of the next requests the service turns away for coming too fast
        self.guard_restarts = 0  # how many of the next requests find no guard, so OpenShell stops them
        self.meanwhile: Callable[[], object] = lambda: None  # what others do while the agent waits for a decision
        self.loading = 0  # how many of the next answers say that an approved route is not open yet

    @abstractmethod
    def put_before_owner(self, rule: dict[str, Any], chunk: str, words: str) -> None: ...

    # what the sandbox's network does

    def _open_routes(self) -> list[dict[str, str]]:
        profile = render_profile(self.settings, self.whose)
        endpoints = list(profile["endpoints"])
        removed = {name for _, name in self.gateway.removed}
        for item in self.gateway.items:
            if item.status == "approved" and item.rule_name not in removed:
                endpoints += item.rule["endpoints"]
        return [rule["allow"] for endpoint in endpoints for rule in endpoint["rules"]]

    def answers(self, request: Request) -> Response:
        assert request.headers.get("authorization") == f"Bearer {self.placeholder}"  # never the key itself
        allowed = any(r["method"] == request.method and _fits(r["path"], request.path) for r in self._open_routes())
        if not allowed:
            return self._no({"error": "policy_denied", "next_steps": "submit a proposal"})
        if self.guard_restarts:
            self.guard_restarts -= 1
            return self._no({"error": "middleware_failed"})
        headers = tuple((k, v) for k, v in request.headers.items() if k != "authorization")
        asked = Asked(request.method, request.path, urllib.parse.urlencode(request.query), headers, request.body)
        try:
            forward = self.guard.judge(self.whose, self.whose.sandbox, asked)
        except Refused as refused:
            return self._no({"error": "middleware_denied", "reason_code": refused.code})
        self.sent.append((request.method, request.path))
        if self.too_busy:
            self.too_busy -= 1
            return Response(429, json.dumps({"error": {"code": "rate_limit", "message": "Slow down."}}).encode())
        query = f"?{urllib.parse.urlencode(request.query)}" if request.query else ""
        out = urllib.request.Request(
            f"{self.behind}{request.path}{query}", data=forward.body, method=request.method,
            headers={**forward.headers, "Authorization": f"Bearer {self.key}"},
        )  # fmt: skip
        try:
            with urllib.request.urlopen(out, timeout=5) as answer:
                return Response(answer.status, answer.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, exc.read())

    def _no(self, doc: dict[str, str]) -> Response:
        self.refused.append(doc.get("reason_code") or doc["error"])
        return Response(403, json.dumps(doc).encode())

    # what OpenShell's policy advisor does

    def proposed(self, request: Request) -> Response:
        body = request.json()
        rule, chunk = body["operations"][0]["addRule"]["rule"], f"chunk-{len(self.gateway.items):04d}"
        self.put_before_owner(rule, chunk, body["intent_summary"])
        return Response(202, json.dumps({"accepted_chunk_ids": [chunk]}).encode())

    def decision(self, request: Request) -> Response:
        chunk = request.params["chunk"]
        if self._status(chunk) == "pending":
            self.meanwhile()
        status = self._status(chunk)
        if status is None:
            return Response(404, json.dumps({"error": "chunk_not_found"}).encode())
        reason = next((r for _, c, r in self.gateway.rejected if c == chunk), "")
        loaded = status == "approved" and not self.loading
        if status == "approved" and self.loading:
            self.loading -= 1
        doc = {"chunk_id": chunk, "status": status, "policy_reloaded": loaded, "rejection_reason": reason}
        return Response(200, json.dumps(doc).encode())

    def _status(self, chunk: str) -> str | None:
        return next((p.status for p in self.gateway.items if p.chunk_id == chunk), None)
