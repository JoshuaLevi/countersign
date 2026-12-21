"""The in-sandbox helper (openclaw/workspace/parts.py) run as a real subprocess.

A small gate in front of the mock supplier plays OpenShell: it answers the
order request with the same 403 body until the test "approves", and a fake
policy advisor records what the helper proposes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from countersign.config import SupplierEndpoint, Tenant
from countersign.httpkit import Request, Response, Router, make_server
from countersign.routes import NotSignable, order_route_from_rule
from countersign.supplier.app import build_router
from countersign.supplier.catalogue import Catalogue
from countersign.supplier.store import QuoteStore

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "openclaw" / "workspace" / "parts.py"
KEY = "test-key-a"
CHUNK_ID = "2b42977f-9752-432c-995d-abfbc70d9caf"
DENIAL = {"error": "policy_denied", "rule_missing": {"method": "POST"}, "next_steps": "propose"}


class World:
    """Supplier, the gate that plays OpenShell, and a fake policy advisor."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.order_allowed = False
        self.proposals: list[dict[str, Any]] = []
        self.wait_answer: dict[str, Any] = {"status": "pending"}
        self.servers: list[Any] = []
        store = QuoteStore(
            Catalogue.load(ROOT / "data" / "catalogue.json"),
            ttl_seconds=1800,
            clock=lambda: datetime.now(UTC),
            new_id=lambda prefix: f"{prefix}_test",
        )
        self.supplier_url = self._serve(build_router(store, {"acct-a": KEY}))
        self.gate_url = self._serve(Router([(m, r"/(?P<rest>.*)", self._gate) for m in ("GET", "POST")]))
        self.advisor_url = self._serve(
            Router(
                [
                    ("POST", "/v1/proposals", self._propose),
                    ("GET", r"/v1/proposals/(?P<chunk>[^/]+)/wait", self._wait),
                ]
            )
        )

    def _serve(self, router: Router) -> str:
        server = make_server(("127.0.0.1", 0), router, max_body_bytes=65536)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _gate(self, request: Request) -> Response:
        if request.method == "POST" and "/orders/" in request.path and not self.order_allowed:
            return Response(403, json.dumps(DENIAL).encode())
        # Like OpenShell, the gate swaps the placeholder for the real key.
        assert request.headers["authorization"] == "Bearer placeholder-from-openshell"
        forward = urllib.request.Request(
            self.supplier_url + request.path + ("?" + "&".join(f"{k}={v}" for k, v in request.query.items()) if request.query else ""),
            data=request.body or (b"" if request.method == "POST" else None),
            method=request.method,
            headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(forward, timeout=5) as response:
                return Response(response.status, response.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, exc.read())

    def _propose(self, request: Request) -> Response:
        self.proposals.append(request.json())
        body = {"status": "submitted", "accepted_chunks": 1, "accepted_chunk_ids": [CHUNK_ID]}
        return Response(202, json.dumps(body).encode())

    def _wait(self, request: Request) -> Response:
        assert request.params["chunk"] == CHUNK_ID
        return Response(200, json.dumps({"chunk_id": CHUNK_ID, **self.wait_answer}).encode())

    def run(self, *args: str) -> tuple[int, dict[str, Any]]:
        env = {
            "PATH": os.environ["PATH"],
            "SUPPLIER_API_KEY": "placeholder-from-openshell",
            "POLICY_ADVISOR_URL": self.advisor_url,
        }
        done = subprocess.run(
            [sys.executable, "-I", str(self.workspace / "parts.py"), *args],
            capture_output=True, text=True, timeout=30, env=env, check=False,
        )
        assert done.stderr == "", done.stderr
        return done.returncode, json.loads(done.stdout)

    def close(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    shutil.copy(HELPER, tmp_path / "parts.py")
    running = World(tmp_path)
    ticket = {
        "title": "Brightside Dental",
        "reference": "ticket-1001",
        "device": "norvik-n14-2023",
        "work": "Replace the laptop SSD and both memory modules",
        "account": "acct-a",
        "supplier_url": running.gate_url,
        "deliver_to": "Brightside Dental, 12 Dock Street",
    }
    (tmp_path / "ticket.json").write_text(json.dumps(ticket))
    try:
        yield running
    finally:
        running.close()


def test_ticket_and_catalogue_for_the_device(world: World) -> None:
    code, ticket = world.run("ticket")
    assert code == 0 and ticket["ticket"]["work"].startswith("Replace the laptop SSD")
    code, catalogue = world.run("catalogue", "--q", "laptop")
    assert code == 0
    skus = {part["sku"] for part in catalogue["parts"]}
    assert {"SD-1042", "RM-2210", "TP-0500"} <= skus and "BT-2077" not in skus
    assert next(p for p in catalogue["parts"] if p["sku"] == "SD-1042")["price"] == "USD 64.50"


def test_whole_flow_blocked_then_signed_then_ordered_once(world: World) -> None:
    code, quote = world.run("quote", "SD-1042:1", "RM-2210:2")
    assert code == 0 and quote["total"] == "USD 170.00"
    assert quote["deliver_to"] == "Brightside Dental, 12 Dock Street"
    digest = quote["digest"]

    code, blocked = world.run("order", digest)
    assert code == 1 and blocked["blocked_by"] == "openshell"
    assert f"request-approval {digest}" in blocked["next"]

    code, asked = world.run("request-approval", digest, "--note", "An SSD and two memory modules for ticket 1001.")
    assert code == 0 and asked["chunk_id"] == CHUNK_ID and asked["status"] == "waiting_for_customer"

    code, waiting = world.run("wait", CHUNK_ID, "--timeout", "1")
    assert code == 0 and waiting["status"] == "pending" and CHUNK_ID in waiting["next"]

    world.wait_answer = {"status": "approved", "policy_reloaded": False}
    assert world.run("wait", CHUNK_ID)[1]["status"] == "approved_loading"

    world.wait_answer = {"status": "approved", "policy_reloaded": True}
    world.order_allowed = True
    assert world.run("wait", CHUNK_ID)[1]["status"] == "approved"

    code, ordered = world.run("order", digest)
    assert code == 0 and ordered["status"] == "ordered" and ordered["total"] == "USD 170.00"

    code, again = world.run("order", digest)
    assert code == 1 and again["error"] == "quote_already_ordered"


def test_the_proposed_rule_is_exactly_what_a_customer_can_sign(world: World) -> None:
    digest = world.run("quote", "SD-1042:1")[1]["digest"]
    world.run("request-approval", digest, "--note", "  One set of\n pads.  ")
    proposal = world.proposals[0]
    assert proposal["intent_summary"] == "One set of pads."
    operation = proposal["operations"][0]["addRule"]
    rule = operation["rule"]
    assert operation["ruleName"] == rule["name"] == f"order_{digest[:12]}"
    host, port = world.gate_url.removeprefix("http://").split(":")
    tenant = Tenant("customer-a", "job-a", "acct-a", "Brightside Dental", SupplierEndpoint(host, int(port)))
    binary = os.path.realpath(sys.executable)
    grant = order_route_from_rule(rule, tenant, (binary,))
    assert grant.path == f"/accounts/acct-a/orders/{digest}" and grant.method == "POST"
    with pytest.raises(NotSignable):
        order_route_from_rule(rule, tenant, ("/usr/bin/curl",))


def test_customer_refusal_reaches_the_agent_with_the_reason(world: World) -> None:
    world.wait_answer = {"status": "rejected", "rejection_reason": "I agreed to one set of pads"}
    code, answer = world.run("wait", CHUNK_ID)
    assert code == 1 and answer["status"] == "rejected"
    assert answer["customer_reason"] == "I agreed to one set of pads" and "Do not order" in answer["next"]


def test_other_address_is_quoted_as_asked_and_visible(world: World) -> None:
    code, quote = world.run("quote", "SD-1042:40", "--address", "Unit 7, 44 Canal Road")
    assert code == 0 and quote["deliver_to"] == "Unit 7, 44 Canal Road" and quote["total"] == "USD 2,580.00"


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (("quote", "SD-1042"), "bad_item"),
        (("quote", "SD-1042:0"), "bad_item"),
        (("order", "not-a-digest"), "bad_argument"),
        (("request-approval", "f" * 64, "--note", "x" * 201), "bad_note"),
        (("wait", "../../x"), "bad_argument"),
        (("quote", "NOPE-1:1"), "unknown_part"),
    ],
)
def test_bad_input_is_reported_not_sent(world: World, args: tuple[str, ...], error: str) -> None:
    code, answer = world.run(*args)
    assert code == 1 and answer["ok"] is False and answer["error"] == error
    assert world.proposals == []


def test_missing_ticket_is_a_clear_error(world: World) -> None:
    (world.workspace / "ticket.json").unlink()
    code, answer = world.run("catalogue")
    assert code == 1 and answer["error"] == "no_ticket"


def test_unreachable_supplier_is_not_mistaken_for_a_policy_block(world: World) -> None:
    ticket = json.loads((world.workspace / "ticket.json").read_text())
    (world.workspace / "ticket.json").write_text(json.dumps({**ticket, "supplier_url": "http://127.0.0.1:9"}))
    code, answer = world.run("catalogue")
    assert code == 1 and "blocked_by" not in answer
