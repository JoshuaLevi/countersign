"""`countersign preflight`: every condition the promise rests on, checked one by one."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from countersign import wiring
from countersign.boundary import PolicyReader
from countersign.cards import CardStore
from countersign.cli_common import CliError, gateway_client
from countersign.cli_setup import DEFAULT_SOCKET, guard_endpoint
from countersign.config import Settings
from countersign.gateway import GatewayAddress
from countersign.guard.trust import TrustError, fetch_trust, load_trust
from countersign.preflight import (
    Check,
    call_guard,
    call_interceptor,
    card_check,
    gateway_file_checks,
    profile_check,
    reachable,
    report,
    sandbox_checks,
)
from countersign.provision import OpenShell
from countersign.scope import GatewayScope

GATEWAY_TOML = Path.home() / ".local" / "state" / "openshell" / "manual" / "gateway.toml"
GATEWAY_TOML_VARIABLE = "OPENSHELL_GATEWAY_TOML"


def _trust_check(settings: Settings) -> Check:
    name = f"{settings.guard.name} answers to this gateway only"
    try:
        same = load_trust(settings.state_dir) == fetch_trust(GatewayAddress.from_openshell_cli())
    except TrustError as exc:
        return Check(name, str(exc))
    return Check(name, "" if same else "the gateway has another key now; run 'countersign guard-setup' again")


def cmd_preflight(settings: Settings, args: argparse.Namespace) -> int:
    toml = args.gateway_toml or Path(os.environ.get(GATEWAY_TOML_VARIABLE) or GATEWAY_TOML)
    try:
        text = toml.read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(f"cannot read the gateway's configuration: {exc}") from exc
    guard, interceptor = guard_endpoint(settings), Path(args.socket).resolve()
    scope, policies, cli = GatewayScope(settings, gateway_client()), PolicyReader(), OpenShell()
    stripe, cards = wiring.stripe_client(settings), CardStore(settings.state_dir)
    checks = [
        *gateway_file_checks(text, interceptor, guard),
        reachable("interceptor", lambda: call_interceptor(interceptor)),
        reachable(settings.guard.name, lambda: call_guard(guard)),
        _trust_check(settings),
    ]
    for tenant in settings.tenants:
        checks += [
            card_check(tenant, lambda t: cards.card(t.name), lambda card: stripe.payments(card, 1)),
            profile_check(cli, settings, tenant),
            *sandbox_checks(settings, tenant, scope, policies),
        ]
    text, fine = report(checks)
    print(text)
    print("preflight passed" if fine else "preflight FAILED")
    return 0 if fine else 1


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    preflight = commands.add_parser("preflight", help="check every condition the promise rests on")
    preflight.add_argument("--gateway-toml", type=Path, default=None)
    preflight.add_argument("--socket", default=DEFAULT_SOCKET)
    preflight.set_defaults(handler=cmd_preflight)
