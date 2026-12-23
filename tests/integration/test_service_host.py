"""The services on this host when the settings name a service other than Stripe."""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest

from countersign.config import Settings
from countersign.github_standin import STANDIN_TOKEN
from countersign.guard.setup import current, set_up
from countersign.guard.trust import GatewayTrust
from countersign.preflight import call_guard, call_interceptor
from countersign.registration import GuardEndpoint
from countersign.signing_base import b64url_encode
from tests.unit.factories import AGENT_BINARIES
from tests.unit.service_world import AS_SETTINGS

from .test_services import Host, free_port, status, until_it_answers

pytestmark = pytest.mark.integration

SHOP = {"name": "ada/shop", "branches": [{"name": "main"}], "pulls": [], "comments": {}}


class ServiceHost(Host):
    """A set-up machine without a card, a price list or a key of Stripe."""

    def __init__(self, folder: Path) -> None:
        self.port, self.guard_port, self.page_port = free_port(), free_port(), free_port()
        self.home, self.config = folder / "xdg", folder / "countersign.json"
        here = {"host": "host.openshell.internal", "port": self.port, "local_url": f"http://127.0.0.1:{self.port}"}
        self.config.write_text(json.dumps({
            "state_dir": "state", "papers": "papers", "company": "My own agent", "payer_port": self.page_port,
            "agent_binaries": list(AGENT_BINARIES), "guard": {"name": "request-guard", "port": self.guard_port},
            "tenants": [{"name": "me", "sandbox": "my-agent", "title": "Me"}], "service": {**AS_SETTINGS, **here},
        }))  # fmt: skip
        (folder / "papers").mkdir()
        (folder / "papers" / "repository.json").write_text(json.dumps(SHOP))
        self.settings = Settings.load(self.config)
        trust = GatewayTrust("openshell-gateway:openshell", "kid-1", b64url_encode(b"k" * 32))
        set_up(self.settings, "127.0.0.1", trust, datetime.now(UTC))
        self._register(folder / "gateway-tls")


@pytest.fixture
def host(tmp_path: Path) -> ServiceHost:
    return ServiceHost(tmp_path)


def test_the_stand_in_for_github_reads_its_repository_from_the_papers(host: ServiceHost) -> None:
    url = f"http://127.0.0.1:{host.port}/repos/ada/shop/branches"
    with host.running("github_standin") as service:
        until_it_answers(service, lambda: status(url))
        assert status(url) == 401
        assert status(url, {"Authorization": f"Bearer {STANDIN_TOKEN}"}) == 200


def test_the_guard_the_interceptor_and_the_page_start_without_a_card(host: ServiceHost, short_folder: Path) -> None:
    guard = GuardEndpoint("request-guard", "127.0.0.1", host.guard_port, current(host.settings).tls.ca_cert)
    path = short_folder / "i.sock"
    with (
        host.running("guard") as first,
        host.running("interceptor", "--listen", f"unix://{path}") as second,
        host.running("payer") as third,
    ):
        until_it_answers(first, lambda: call_guard(guard))
        until_it_answers(second, lambda: call_interceptor(path))
        until_it_answers(third, lambda: status(f"http://127.0.0.1:{host.page_port}/health"))


def test_the_scripted_model_needs_no_plans_when_there_are_no_bills(host: ServiceHost) -> None:
    port = free_port()
    with host.running("scripted_model", "--port", str(port), settings=False) as service:
        until_it_answers(service, lambda: socket.create_connection(("127.0.0.1", port), timeout=1).close())
