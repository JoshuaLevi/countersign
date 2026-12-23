"""Settings file parsing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from countersign.config import ConfigError, Contact, Settings

pytestmark = pytest.mark.unit

VALID: dict[str, Any] = {
    "agent_binaries": ["/usr/bin/bash"],
    "processor": {"host": "api.stripe.com", "port": 443},
    "tenants": [
        {"name": "dock-street-14", "sandbox": "home-a", "title": "14 Dock Street"},
        {"name": "ferry-lane-3", "sandbox": "home-b"},
    ],
}
HOME = VALID["tenants"][0]


def test_valid_settings(tmp_path: Path) -> None:
    settings = Settings.from_dict(VALID, tmp_path)
    assert settings.state_dir == tmp_path / "state"
    assert settings.statement_ttl_seconds == 600
    assert settings.tenant("ferry-lane-3").title == "ferry-lane-3"  # type: ignore[union-attr]
    assert settings.tenant_for_profile("card-on-file-dock-street-14") == settings.tenants[0]
    assert settings.tenant_for_profile("nope") is None
    assert settings.tenants[1].provider == "stripe-ferry-lane-3"
    assert (settings.guard.name, settings.guard.port) == ("charge-guard", 18995)
    assert settings.company == "The company" and settings.payer_port == 18991
    assert settings.papers == tmp_path / "papers"


def test_where_openclaw_reaches_an_owner(tmp_path: Path) -> None:
    told = {**VALID, "tenants": [{**HOME, "tell": "telegram:123456789"}, VALID["tenants"][1]]}
    settings = Settings.from_dict(told, tmp_path)
    assert [tenant.tell for tenant in settings.tenants] == [Contact("telegram", "123456789"), None]


@pytest.mark.parametrize("value", ["", "123456789", "telegram:", ":123", "Tele gram:1", "telegram:1 2", 7, ["telegram:1"]])
def test_a_contact_that_openclaw_could_not_use(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ConfigError, match="telegram:123456789"):
        Settings.from_dict({**VALID, "tenants": [{**HOME, "tell": value}]}, tmp_path)


def test_where_the_office_opens_the_chat(tmp_path: Path) -> None:
    address = "https://dock-street-14.desk.example"
    settings = Settings.from_dict({**VALID, "tenants": [{**HOME, "chat": address}, VALID["tenants"][1]]}, tmp_path)
    assert [tenant.chat for tenant in settings.tenants] == [address, ""]


@pytest.mark.parametrize("value", ["", "desk.example", "http://desk.example", "https://desk.example/chat", "https://*.desk.example", 7])
def test_an_address_that_the_chat_can_not_have(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ConfigError, match="tenant.chat"):
        Settings.from_dict({**VALID, "tenants": [{**HOME, "chat": value}]}, tmp_path)


def test_the_papers_of_the_company_are_where_the_settings_say(tmp_path: Path) -> None:
    assert Settings.from_dict({**VALID, "papers": "examples/pools"}, tmp_path).papers == tmp_path / "examples" / "pools"
    assert Settings.from_dict({**VALID, "papers": "/abs/papers"}, tmp_path).papers == Path("/abs/papers")


@pytest.mark.parametrize(
    ("processor", "url"),
    [
        ({"host": "api.stripe.com", "port": 443}, "https://api.stripe.com"),
        ({"host": "stripe.test", "port": 8443}, "https://stripe.test:8443"),
        ({"host": "host.docker.internal", "port": 18990, "local_url": "http://127.0.0.1:18990/"},
         "http://127.0.0.1:18990"),
    ],
)  # fmt: skip
def test_where_this_host_reaches_stripe(tmp_path: Path, processor: dict[str, Any], url: str) -> None:
    settings = Settings.from_dict({**VALID, "processor": processor}, tmp_path)
    assert settings.processor.host_side_url() == url


def test_load_from_file(tmp_path: Path) -> None:
    path = tmp_path / "countersign.json"
    path.write_text(json.dumps({**VALID, "state_dir": "/abs/state"}))
    assert Settings.load(path).state_dir == Path("/abs/state")
    with pytest.raises(ConfigError):
        Settings.load(tmp_path / "missing.json")


@pytest.mark.parametrize(
    "change",
    [
        {"tenants": []},
        {"tenants": [HOME, HOME]},
        {"tenants": [{**HOME, "name": "bad name"}]},
        {"tenants": [{**HOME, "name": "Upper"}]},
        {"tenants": [{**HOME, "title": " "}]},
        {"agent_binaries": []},
        {"agent_binaries": ["/usr/bin/*"]},
        {"agent_binaries": ["bash"]},
        {"processor": {"host": "*.stripe.com", "port": 443}},
        {"processor": {"host": "API.stripe.com", "port": 443}},
        {"processor": {"host": "h", "port": 0}},
        {"processor": {"host": "h", "port": 80, "local_url": "ftp://x"}},
        {"processor": None},
        {"guard": {"name": "Guard 1"}},
        {"guard": {"port": 0}},
        {"guard": []},
        {"statement_ttl_seconds": 0},
        {"company": ""},
        {"papers": ""},
        {"papers": 7},
        {"state_dir": ""},
        {"payer_port": 70000},
        {"payer_origins": "https://pay.example"},
        {"payer_origins": ["http://127.0.0.1:18991"]},
        {"payer_origins": ["http://pay.example"]},
        {"payer_origins": ["https://pay.example/c/token"]},
        {"payer_origins": [7]},
    ],
)
def test_invalid_settings_are_rejected(tmp_path: Path, change: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_dict({**VALID, **change}, tmp_path)


def test_passkeys_work_on_localhost_unless_other_addresses_are_listed(tmp_path: Path) -> None:
    assert Settings.from_dict(VALID, tmp_path).passkey_origins == ("http://localhost:18991",)
    moved = Settings.from_dict({**VALID, "payer_port": 19000}, tmp_path)
    assert moved.passkey_origins == ("http://localhost:19000",)
    listed = ["https://pay.blueheron.example", "http://localhost:18991"]
    public = Settings.from_dict({**VALID, "payer_origins": listed}, tmp_path)
    assert public.passkey_origins == tuple(listed)


def test_repository_settings_file_is_valid() -> None:
    settings = Settings.load(Path(__file__).resolve().parents[2] / "countersign.json")
    assert [tenant.sandbox for tenant in settings.tenants] == ["home-a", "home-b"]


GITHUB_AGENT: dict[str, Any] = {
    "company": "My own agent",
    "agent_binaries": ["/usr/bin/curl"],
    "tenants": [{"name": "me", "sandbox": "my-agent", "title": "Me"}],
    "service": {
        "name": "github", "host": "api.github.com", "port": 443, "key": "GITHUB_TOKEN",
        "open": ["GET /repos/*/*/branches"],
        "needs_a_yes": {"DELETE /repos/*/*/git/refs/heads/**": "Delete the branch {3} of {1}/{2}"},
    },
}  # fmt: skip


def test_another_service_in_the_place_of_stripe(tmp_path: Path) -> None:
    settings = Settings.from_dict(GITHUB_AGENT, tmp_path)
    me = settings.tenants[0]
    assert settings.service is not None and settings.service.name == "github"
    assert (settings.processor.host, settings.processor.port) == ("api.github.com", 443)
    assert (me.provider, me.profile) == ("github-me", "signed-github-me")
    assert settings.tenant_for_profile("signed-github-me") == me
    assert settings.place == "api.github.com"
    assert Settings.from_dict(VALID, tmp_path).service is None
    assert Settings.from_dict(VALID, tmp_path).place == "Stripe"


def test_a_stand_in_on_this_machine_can_play_the_service(tmp_path: Path) -> None:
    stand_in = {"host": "host.openshell.internal", "port": 18990, "local_url": "http://127.0.0.1:18990/"}
    settings = Settings.from_dict({**GITHUB_AGENT, "service": {**GITHUB_AGENT["service"], **stand_in}}, tmp_path)
    assert settings.processor.local_url == "http://127.0.0.1:18990" and settings.processor.port == 18990


@pytest.mark.parametrize(
    "change",
    [
        {"processor": VALID["processor"]},
        {"service": None},
        {"service": {**GITHUB_AGENT["service"], "host": "*.github.com"}},
        {"service": {**GITHUB_AGENT["service"], "host": "api.stripe.com"}},
        {"service": {**GITHUB_AGENT["service"], "port": 0}},
        {"service": {**GITHUB_AGENT["service"], "key": ""}},
        {"service": {**GITHUB_AGENT["service"], "port": 8080}},  # its key would travel in the open
        {"service": {**GITHUB_AGENT["service"], "local_url": "file:///etc"}},
    ],
)
def test_a_service_that_cannot_be_guarded(tmp_path: Path, change: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_dict({**GITHUB_AGENT, **change}, tmp_path)
