"""One home, its billing agent's desk, and a little OpenShell around it.

The desk helper runs as a real process. Everything it sends to Stripe passes
the same two checks as in a real sandbox: the network rules of the customer's
profile plus the routes that were approved, and then the real guard. The
gateway's approval is judged by the real interceptor code, and Stripe is the
stand-in that behaves like Stripe's test mode.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.parse
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from countersign.config import Processor
from countersign.guard.judge import ChargeGuard
from countersign.httpkit import Response, Router, make_server
from countersign.ledger import Ledger
from countersign.mandate_office import MandateOffice
from countersign.openclaw_setup import Layout, Runtime, install, render_customer
from countersign.stripe.client import StripeClient
from countersign.stripe.double import StripeDouble, build_router
from tests.unit.factories import CARD_A, CARD_B, TENANT_A
from tests.unit.test_approvals import Desk

from .little_openshell import LittleOpenShell
from .serving import serving

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE, PAPERS = ROOT / "openclaw" / "workspace", ROOT / "examples" / "pools"
KEY = "sk_test_offline_street"
PLACEHOLDER = "openshell:resolve:env:STRIPE_API_KEY"
SANDBOX = TENANT_A.sandbox


class Street(LittleOpenShell, Desk):
    """The agent's surroundings, with the real guard and the real interceptor rules."""

    def __init__(self, state: Path, gate: str, stripe: str, double: StripeDouble, workspace: Path) -> None:
        address = urllib.parse.urlsplit(gate)
        super().__init__(
            state,
            payments=StripeClient(stripe, KEY),
            processor=Processor(str(address.hostname), int(address.port or 80)),
            agent_binaries=(os.path.realpath(sys.executable),),
        )
        self.double, self.workspace, self.advisor = double, workspace, ""
        self.guard = ChargeGuard(self.drafts, self.evidence, self.standing)
        self.put_a_network_around(TENANT_A, stripe, KEY, PLACEHOLDER)

    def put_before_owner(self, rule: dict[str, Any], chunk: str, words: str) -> None:
        self.ask(rule, SANDBOX, chunk, words)

    # the agent's helper, and the owner's phone

    def run(self, *args: str) -> dict[str, Any]:
        code, doc = self.run_helper(args)
        assert (code == 0) == bool(doc["ok"]), doc
        return doc

    def run_helper(self, args: Sequence[str]) -> tuple[int, dict[str, Any]]:
        done = subprocess.run(
            [sys.executable, "-I", str(self.workspace / "desk.py"), *args],
            capture_output=True, text=True, timeout=30, check=False,
            env={"PATH": os.environ["PATH"], "STRIPE_API_KEY": PLACEHOLDER, "POLICY_ADVISOR_URL": self.advisor},
        )  # fmt: skip
        assert done.stderr == "", done.stderr
        return done.returncode, json.loads(done.stdout)

    def says_yes(self) -> str:
        return self.yes().about

    def says_no(self, reason: str) -> None:
        self.service.reject(TENANT_A, self.waiting().proposal.chunk_id, reason)

    def approve_what_fits(self) -> None:
        """What the customer page's clerk does every two seconds, once."""
        MandateOffice(
            gate=self.gate, drafts=self.drafts, gateway=self.gateway, pending=self.service.pending,
            sandboxes_of=self.sandboxes_of, ledger=Ledger(self.ledger_path),
        ).approve_inside(TENANT_A)  # fmt: skip

    def signatures_on_file(self) -> list[Path]:
        return sorted((self.state / "signatures").glob("*.json"))

    def charged(self) -> list[int]:
        """What Stripe really took from the card, in cents."""
        return [i.amount_received for i in self.double.intents.values() if i.amount_received]


def furnish(folder: Path, stripe_url: str) -> Path:
    """The workspace as `openclaw-setup` writes it."""
    layout = Layout(folder / "workspace", folder / "profile")
    runtime = Runtime(Path("openshell"), folder, folder / "policy.yaml", 18801)
    home = render_customer(TENANT_A, CARD_A, "Blue Heron Pools", stripe_url)
    install(TENANT_A, home, layout, runtime, TEMPLATE, PAPERS)
    return layout.workspace


def _lossy(server: ThreadingHTTPServer, held: list[Street]) -> ThreadingHTTPServer:
    """OpenShell drops open connections when it loads a policy: Stripe did it, nobody heard."""

    class Lossy(server.RequestHandlerClass):  # type: ignore[name-defined, misc]
        def _send(self, response: Response) -> None:
            if held[0].loses[:1] == [self.command]:
                held[0].loses.pop(0)
                self.close_connection = True
                return
            super()._send(response)

    server.RequestHandlerClass = Lossy
    return server


@contextmanager
def open_street(folder: Path) -> Iterator[Street]:
    double = StripeDouble([KEY])  # by the clock of this machine, as the agent's desk
    double.know(CARD_A)
    double.know(CARD_B)
    held: list[Street] = []
    gate = Router([(m, r"/v1/.*", lambda r: held[0].answers(r)) for m in ("GET", "POST")])
    advisor = Router(
        [
            ("POST", "/v1/proposals", lambda r: held[0].proposed(r)),
            ("GET", r"/v1/proposals/(?P<chunk>[^/]+)/wait", lambda r: held[0].decision(r)),
        ]
    )
    size = 65536
    with (
        serving(make_server(("127.0.0.1", 0), build_router(double), max_body_bytes=size)) as stripe_url,
        serving(_lossy(make_server(("127.0.0.1", 0), gate, max_body_bytes=size), held)) as gate_url,
        serving(make_server(("127.0.0.1", 0), advisor, max_body_bytes=size)) as advisor_url,
    ):
        street = Street(folder / "state", gate_url, stripe_url, double, furnish(folder, gate_url))
        street.advisor = advisor_url
        held.append(street)
        yield street
