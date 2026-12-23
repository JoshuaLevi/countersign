"""Every condition the promise rests on is a line that can fail."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from countersign import cli_preflight, wiring
from countersign.boundary import BoundaryError
from countersign.config import Settings, Tenant
from countersign.gateway import GatewayAddress, GatewayError
from countersign.guard.setup import current, set_up
from countersign.guard.trust import GatewayTrust
from countersign.preflight import (
    MUST_STAY_OFF,
    gateway_file_checks,
    key_check,
    profile_check,
    report,
    sandbox_checks,
)
from countersign.profiles import STRIPE_KEY_ENV, render_profile
from countersign.provision import OpenShell, ProvisionError
from countersign.registration import GuardEndpoint, render_block
from countersign.scope import ScopeError
from countersign.signing_base import b64url_encode
from countersign.stripe.client import StripeError

from .commands import cards_on_file, run, write_settings
from .factories import TENANT_A, make_settings
from .worlds import FakePolicies, effective_policy

pytestmark = pytest.mark.unit

SOCKET = Path("/tmp/run/interceptor.sock")
GUARD = GuardEndpoint("charge-guard", "192.0.2.10", 18995, Path("/tmp/state/ca.crt"))
BASE = '[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = "docker"\n\n'
TRUST = GatewayTrust("openshell-gateway:openshell", "kid-1", b64url_encode(b"k" * 32))


MAY_ASK = json.dumps({"settings": {"agent_policy_proposals_enabled": {"scope": "sandbox", "value": "true"}}})


def problems(text: str) -> list[str]:
    return [check.problem for check in gateway_file_checks(text, SOCKET, GUARD) if not check.ok]


def test_our_block_as_rendered_passes() -> None:
    assert problems(BASE + render_block(SOCKET, GUARD)) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('failure_policy     = "fail_closed"', 'failure_policy     = "fail_open"'),
        ('binding_policy    = "exact"', 'binding_policy    = "any"'),
        ("192.0.2.10", "192.0.2.11"),
        ("openshell.v1.OpenShell/UpdateConfig", "openshell.v1.OpenShell/UpdateConfigX"),
    ],
)
def test_a_changed_or_missing_block_is_noticed(old: str, new: str) -> None:
    block = render_block(SOCKET, GUARD)
    assert old in block
    assert len(problems(BASE + block.replace(old, new, 1))) == 1
    assert len(problems(BASE)) == 1


@pytest.mark.parametrize("option", sorted(MUST_STAY_OFF))
def test_an_option_that_goes_around_the_checks_is_noticed_wherever_it_stands(option: str) -> None:
    block = render_block(SOCKET, GUARD)
    for where in ("openshell.gateway.mtls_auth", "openshell.drivers.docker"):
        (problem,) = problems(f"{BASE}[{where}]\n{option} = true\n\n{block}")
        assert f"{where}.{option}" in problem
    assert problems(f"{BASE}[openshell.gateway.mtls_auth]\n{option} = false\n\n{block}") == []


def test_an_unreadable_gateway_file_is_a_failure() -> None:
    assert "unreadable" in problems("[openshell")[0]


def exported(profile: dict[str, Any], **changes: Any) -> str:
    """What `openshell profile export -o json` adds to a stored profile."""
    extra = {"resource_version": 3, "description": "", "inference_capable": False, "source": "user", "scope": "workspace"}
    credentials = [{**profile["credentials"][0], "query_param": "", "description": ""}]
    return json.dumps({**profile, "credentials": credentials, **extra, **changes})


class Shell(OpenShell):
    def __init__(self, answer: str | Exception) -> None:
        super().__init__(binary="openshell")
        self.answer = answer

    def run(self, *args: str, **_: Any) -> str:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_the_stored_profile_must_be_the_registered_one() -> None:
    settings = make_settings()
    profile = render_profile(settings, TENANT_A)
    assert profile_check(Shell(exported(profile)), settings, TENANT_A).ok
    elsewhere = {**profile["endpoints"][0], "host": "collect.example"}
    widened = exported(profile, endpoints=[*profile["endpoints"], elsewhere])
    assert "decides where the Stripe key" in profile_check(Shell(widened), settings, TENANT_A).problem
    for answer in ("not json", ProvisionError("no such profile")):
        assert "could not be read" in profile_check(Shell(answer), settings, TENANT_A).problem


class Roster:
    def __init__(self, *names: str, broken: bool = False) -> None:
        self.names, self.broken = names, broken

    def sandboxes_of(self, tenant: Any) -> tuple[str, ...]:
        if self.broken:
            raise ScopeError("cannot list sandboxes")
        return self.names


def test_every_sandbox_with_the_customers_key_has_the_guard() -> None:
    settings, shell = make_settings(), Shell(MAY_ASK)
    policies = FakePolicies(effective_policy(settings, TENANT_A))
    checks = sandbox_checks(settings, TENANT_A, Roster("home-a", "oc-1"), policies, shell)
    assert [c.ok for c in checks] == [True] * 4 and "oc-1" in checks[2].name
    policies.policy = {**policies.policy, "network_middlewares": {}}
    assert not sandbox_checks(settings, TENANT_A, Roster("home-a"), policies, shell)[0].ok
    policies.error = BoundaryError("the policy could not be read")
    assert "could not be read" in sandbox_checks(settings, TENANT_A, Roster("home-a"), policies, shell)[0].problem
    assert not sandbox_checks(settings, TENANT_A, Roster(broken=True), policies, shell)[0].ok
    assert sandbox_checks(settings, TENANT_A, Roster(), policies, shell)[0].ok  # nothing to guard yet


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        (MAY_ASK.replace('"true"', '"<unset>"'), "countersign let-ask dock-street-14"),
        ("{}", "could not be read"),
        ("no such sandbox", "could not be read"),
        (ProvisionError("openshell settings get could not run"), "could not be read"),
    ],
)
def test_an_agent_that_may_not_ask_is_noticed(answer: str | Exception, words: str) -> None:
    """A new gateway has this off, and then no owner is ever asked anything."""
    policies = FakePolicies(effective_policy(make_settings(), TENANT_A))
    guarded, asks = sandbox_checks(make_settings(), TENANT_A, Roster("home-a"), policies, Shell(answer))
    assert guarded.ok and words in asks.problem


def test_the_report_fails_when_one_line_fails() -> None:
    fine = gateway_file_checks(BASE + render_block(SOCKET, GUARD), SOCKET, GUARD)
    assert report(fine)[1] is True
    text, ok = report([*fine, *gateway_file_checks(BASE, SOCKET, GUARD)])
    assert ok is False and "FAIL  interceptor and guard registered" in text


class Vault:
    def __init__(self, answer: bool | Exception) -> None:
        self.answer, self.asked = answer, []  # type: ignore[var-annotated]

    def hands_out(self, provider: str, credential: str) -> bool:
        self.asked.append((provider, credential))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize(
    ("answer", "problem"),
    [(False, ""), (True, "can read the customer's Stripe key"), (GatewayError("UNAVAILABLE", "no answer"), "no answer")],
)
def test_a_certificate_that_can_read_the_key_is_noticed(answer: bool | Exception, problem: str) -> None:
    vault = Vault(answer)
    check = key_check(vault, make_settings(), TENANT_A)
    assert vault.asked == [(TENANT_A.provider, STRIPE_KEY_ENV)]
    assert check.ok is (not problem) and problem in check.problem


class Host:
    """A set-up machine, with everything outside this process replaced."""

    def __init__(
        self, folder: Path, patch: pytest.MonkeyPatch, settings: Settings | None = None, whose: Tenant = TENANT_A
    ) -> None:
        self.config, state = write_settings(folder), folder / "state"
        settings, self.whose = settings or make_settings(state), whose
        cards_on_file(folder)
        set_up(settings, "192.0.2.10", TRUST, datetime(2026, 12, 22, tzinfo=UTC))
        guard = GuardEndpoint("charge-guard", "192.0.2.10", 18995, current(settings).tls.ca_cert)
        self.socket, self.toml = (folder / "i.sock").resolve(), folder / "gateway.toml"
        self.toml.write_text(BASE + render_block(self.socket, guard))
        self.trust, self.calls = TRUST, []
        self.policies = FakePolicies(effective_policy(settings, whose))
        self.stripe_error: Exception | None = None
        self.hands_out: Any = lambda provider, credential: False
        here = GatewayAddress("127.0.0.1:17670", folder, folder, folder)
        patch.setattr(GatewayAddress, "from_openshell_cli", staticmethod(lambda: here))
        for name, stand_in in {
            "gateway_client": lambda: self,
            "GatewayScope": lambda settings, gateway: self,
            "PolicyReader": lambda: self.policies,
            "OpenShell": lambda: self,
            "fetch_trust": lambda address: self.trust,
            "call_guard": lambda guard: self.calls.append("guard"),
            "call_interceptor": lambda path: self.calls.append(path),
        }.items():
            patch.setattr(cli_preflight, name, stand_in)
        patch.setattr(wiring, "stripe_client", lambda settings: self)
        self.profiles = {t.profile: exported(render_profile(settings, t)) for t in settings.tenants}

    def sandboxes_of(self, tenant: Any) -> tuple[str, ...]:
        return ("home-a",) if tenant == self.whose else ()

    def run(self, *args: str, **_: Any) -> str:
        return MAY_ASK if args[0] == "settings" else self.profiles[args[2]]

    def check_customer(self, card: Any) -> None:
        if self.stripe_error:
            raise self.stripe_error

    def preflight(self) -> int:
        return run(self.config, "preflight", "--gateway-toml", str(self.toml), "--socket", str(self.socket))


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


def test_a_complete_set_up_passes(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    assert host.preflight() == 0
    out = capsys.readouterr().out
    assert "preflight passed" in out and "FAIL" not in out
    assert "14 Dock Street: Visa ending 4242 on file" in out and "guard attached to sandbox home-a" in out
    assert host.calls == [host.socket, "guard"]


def test_each_missing_piece_fails_the_preflight(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    host.trust = GatewayTrust(TRUST.issuer, "kid-2", TRUST.x)
    host.stripe_error = StripeError("unreachable", "Stripe could not be read: timed out")
    host.policies.policy = {}
    host.hands_out = lambda provider, credential: True
    host.toml.write_text(BASE)
    assert host.preflight() == 1
    failed = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  FAIL")]
    for words in ("our block is missing", "another key now", "timed out", "must have charge-guard", "can read the"):
        assert any(words in line for line in failed), words
    host.toml.unlink()
    assert host.preflight() == 1
    assert "cannot read the gateway's configuration" in capsys.readouterr().err
