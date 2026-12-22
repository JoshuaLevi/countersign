"""The office's login to OpenClaw's own chat.

OpenClaw's own login makes its holder an administrator: they can switch the sandbox off and open a
terminal on the gateway's machine. That login stays on that machine. The office comes in through the
sign-in its company already has, which runs there too and passes on who somebody is. OpenClaw gives
everybody who comes in that way one role. It reads and writes in the chat, and nothing else. The agent
answers them from its own sandbox. OpenClaw could give each person a sandbox of their own, but the desk isn't there.
"""

from __future__ import annotations

from typing import Any

ROLE, AGENT = "office", "main"
MAY = ("operator.sessions.read", "operator.sessions.write")
# What a sign-in says about a visitor. It has to overwrite these headers, not pass on what the visitor sent.
WHO, ALSO = "x-forwarded-user", ("x-forwarded-proto", "x-forwarded-host")
THIS_MACHINE = ("127.0.0.1", "::1")


def login_settings(secret: str, address: str = "") -> dict[str, Any]:
    """The part of OpenClaw's gateway settings that says who gets in and what they may do.

    ``address`` is where the company's sign-in shows the chat. Without one, nobody gets in who can't
    read the secret on this machine.
    """
    if not address:
        return {"auth": {"mode": "token", "token": secret}}
    role = {"scopes": list(MAY), "agents": [AGENT], "sessions": {"others": "view"}}
    sign_in = {
        "userHeader": WHO,
        "requiredHeaders": list(ALSO),
        "allowLoopback": True,
        "deviceAutoApprove": {"enabled": True, "scopes": list(MAY)},
    }
    return {
        "auth": {"mode": "trusted-proxy", "password": secret, "trustedProxy": sign_in},  # a password: for this machine
        "trustedProxies": list(THIS_MACHINE),
        "controlUi": {"allowedOrigins": [address]},
        "roles": {"default": ROLE, "definitions": {ROLE: role}},
    }


def secret_in(gateway: Any) -> str:
    """The secret of an earlier set-up, whichever way in that one had. Empty when there is none."""
    auth = gateway.get("auth") if isinstance(gateway, dict) else None
    secret = (auth.get("token") or auth.get("password")) if isinstance(auth, dict) else None
    return secret if isinstance(secret, str) else ""
