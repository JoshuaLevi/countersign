"""Who gets into OpenClaw's own chat, and what they may do there."""

from __future__ import annotations

from typing import Any

import pytest

from countersign.office_login import login_settings

pytestmark = pytest.mark.unit

ADDRESS, SECRET = "https://dock-street-14.desk.example", "s" * 32


@pytest.fixture
def office() -> dict[str, Any]:
    return login_settings(SECRET, ADDRESS)


def test_without_an_address_only_who_holds_the_secret_gets_in() -> None:
    assert login_settings(SECRET) == {"auth": {"mode": "token", "token": SECRET}}


def test_whoever_signs_in_at_the_company_may_chat_and_nothing_else(office: dict[str, Any]) -> None:
    role = office["roles"]["definitions"][office["roles"]["default"]]
    assert role["scopes"] == ["operator.sessions.read", "operator.sessions.write"]
    assert role["agents"] == ["main"]
    assert office["auth"]["trustedProxy"]["deviceAutoApprove"] == {"enabled": True, "scopes": role["scopes"]}
    assert "operator.admin" not in str(office) and "identityScopes" not in office["auth"]


def test_the_office_works_in_the_sandbox_of_the_agent_itself(office: dict[str, Any]) -> None:
    """With a sandbox of their own they would find an empty desk: OpenClaw keeps the agent's files out of it."""
    assert "sandbox" not in office["roles"]["definitions"]["office"]


def test_a_name_only_counts_when_the_sign_in_on_this_machine_passes_it_on(office: dict[str, Any]) -> None:
    assert office["trustedProxies"] == ["127.0.0.1", "::1"]
    assert office["auth"]["mode"] == "trusted-proxy" and office["auth"]["trustedProxy"]["userHeader"]
    assert office["controlUi"] == {"allowedOrigins": [ADDRESS]}


def test_the_commands_on_the_machine_itself_keep_the_secret(office: dict[str, Any]) -> None:
    """OpenClaw refuses to start with a token next to a sign-in, and takes a password from its own machine."""
    assert office["auth"]["password"] == SECRET and "token" not in office["auth"]
