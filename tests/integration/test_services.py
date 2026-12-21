"""The four services, started from their own command lines as `scripts/services.sh` starts them."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import grpc
import pytest

from countersign import protos
from countersign.config import Settings
from countersign.guard.certs import make_certificates
from countersign.guard.setup import current, set_up
from countersign.guard.trust import GatewayTrust
from countersign.preflight import call_guard, call_interceptor
from countersign.registration import GuardEndpoint
from countersign.signing_base import b64url_encode
from countersign.stripe.keys import load_key, new_offline_key, save_key
from tests.unit.commands import cards_on_file, write_settings
from tests.unit.factories import CARD_A

pytestmark = pytest.mark.integration

STARTED = 15.0


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Host:
    """A set-up machine: settings, cards, key, certificates, and a gateway registration nobody answers."""

    def __init__(self, folder: Path) -> None:
        self.stripe_port, self.guard_port, self.page_port = free_port(), free_port(), free_port()
        address = f"http://127.0.0.1:{self.stripe_port}"
        self.config = write_settings(
            folder,
            processor={"host": "host.docker.internal", "port": self.stripe_port, "local_url": address},
            guard={"name": "charge-guard", "port": self.guard_port},
            payer_port=self.page_port,
        )
        self.settings = Settings.load(self.config)
        cards_on_file(folder)
        save_key(self.settings.state_dir, new_offline_key())
        trust = GatewayTrust("openshell-gateway:openshell", "kid-1", b64url_encode(b"k" * 32))
        set_up(self.settings, "127.0.0.1", trust, datetime.now(UTC))
        self.home = folder / "xdg"
        self._register(folder / "gateway-tls")

    def _register(self, folder: Path) -> None:
        tls = make_certificates(folder, ("127.0.0.1",), datetime.now(UTC))
        gateway = self.home / "openshell" / "gateways" / "test"
        (gateway / "mtls").mkdir(parents=True)
        for source, name in ((tls.ca_cert, "ca.crt"), (tls.server_cert, "tls.crt"), (tls.server_key, "tls.key")):
            shutil.copy(source, gateway / "mtls" / name)
        address = f"https://127.0.0.1:{free_port()}"
        (gateway / "metadata.json").write_text(json.dumps({"gateway_endpoint": address, "auth_mode": "mtls"}))
        (self.home / "openshell" / "active_gateway").write_text("test")

    def command(self, module: str, *args: str) -> list[str]:
        return [sys.executable, "-m", f"countersign.{module}", "--config", str(self.config), *args]

    @property
    def environment(self) -> dict[str, str]:
        return {**os.environ, "XDG_CONFIG_HOME": str(self.home)}

    @contextmanager
    def running(self, module: str, *args: str) -> Iterator[subprocess.Popen[str]]:
        service = subprocess.Popen(
            self.command(module, *args), env=self.environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )  # fmt: skip
        try:
            yield service
        finally:
            service.send_signal(signal.SIGTERM)
            service.wait(timeout=10)
            service.stdout.close()  # type: ignore[union-attr]

    def refusal(self, module: str, *args: str) -> tuple[int, str]:
        done = subprocess.run(
            self.command(module, *args), env=self.environment, text=True, capture_output=True, timeout=30, check=False
        )
        return done.returncode, done.stderr


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def until_it_answers(service: subprocess.Popen[str], ask: object) -> None:
    deadline = time.monotonic() + STARTED
    while True:
        try:
            ask()  # type: ignore[operator]
            return
        except OSError:
            assert service.poll() is None, service.communicate()[0]
            assert time.monotonic() < deadline, "the service did not start"
            time.sleep(0.05)


def status(url: str, headers: dict[str, str] | None = None) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_the_stand_in_knows_the_cards_on_file_and_only_its_own_key(host: Host) -> None:
    url = f"http://127.0.0.1:{host.stripe_port}/v1/payment_intents?customer={CARD_A.customer}"
    with host.running("stripe.standin") as service:
        until_it_answers(service, lambda: status(url))
        assert status(url) == 401
        assert status(url, {"Authorization": f"Bearer {load_key(host.settings.state_dir)}"}) == 200


def test_the_guard_answers_on_its_own_certificate(host: Host) -> None:
    guard = GuardEndpoint("charge-guard", "127.0.0.1", host.guard_port, current(host.settings).tls.ca_cert)
    with host.running("guard") as service:
        until_it_answers(service, lambda: call_guard(guard))
        with socket.create_connection(("127.0.0.1", host.guard_port), timeout=5) as plain:
            plain.sendall(b"GET / HTTP/1.1\r\n\r\n")  # without TLS there is no conversation
            assert not plain.recv(100).startswith(b"HTTP/1.1 200")


def test_the_interceptor_describes_itself_on_its_socket(host: Host) -> None:
    folder = Path(tempfile.mkdtemp(prefix="cs-"))  # a socket path has room for about 100 characters
    path = folder / "i.sock"
    try:
        with host.running("interceptor", "--listen", f"unix://{path}") as service:
            until_it_answers(service, lambda: call_interceptor(path))
            with grpc.insecure_channel(f"unix:{path}") as channel:
                request = protos.interceptor.DescribeRequest(
                    gateway=protos.extension.PeerMetadata(protocol_version=protos.extension.ProtocolVersion(major=1))
                )
                manifest = protos.interceptor_grpc.GatewayInterceptorStub(channel).Describe(request, timeout=5)
        assert manifest.name == "payer-signature" and manifest.failure_policy == "fail_closed"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_the_customer_page_is_up_even_when_the_gateway_is_not(host: Host) -> None:
    url = f"http://127.0.0.1:{host.page_port}"
    with host.running("payer") as service:
        until_it_answers(service, lambda: status(f"{url}/health"))
        assert status(f"{url}/c/not-a-real-link") == 404


SERVICES = [("stripe.standin", ()), ("guard", ()), ("interceptor", ("--listen", "unix:///tmp/x.sock")), ("payer", ())]


@pytest.mark.parametrize(("module", "args"), SERVICES, ids=[name for name, _ in SERVICES])
def test_a_service_without_a_key_says_what_is_missing(host: Host, module: str, args: tuple[str, ...]) -> None:
    (host.settings.state_dir / "stripe-key.json").unlink()
    code, error = host.refusal(module, *args)
    assert code == 2 and "stripe-setup" in error and "Traceback" not in error


def test_the_stand_in_never_takes_a_real_test_key(host: Host) -> None:
    save_key(host.settings.state_dir, "sk_test_0123456789")
    code, error = host.refusal("stripe.standin")
    assert code == 2 and "real test key" in error and "0123456789" not in error
