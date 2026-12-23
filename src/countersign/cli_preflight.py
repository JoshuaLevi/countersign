"""`countersign preflight`: every condition the promise rests on, checked one by one."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from countersign import wiring
from countersign.boundary import PolicyReader
from countersign.cards import CardStore
from countersign.cli_common import CliError, gateway_client
from countersign.cli_setup import DEFAULT_SOCKET, guard_endpoint
from countersign.config import Settings, Tenant
from countersign.gateway import GatewayAddress
from countersign.gateway_place import find_gateway
from countersign.guard.trust import TrustError, fetch_trust, load_trust
from countersign.preflight import (
    Check,
    call_guard,
    call_interceptor,
    card_check,
    gateway_file_checks,
    key_check,
    profile_check,
    reachable,
    report,
    sandbox_checks,
)
from countersign.provision import OpenShell
from countersign.scope import GatewayScope


def _trust_check(settings: Settings) -> Check:
    name = f"{settings.guard.name} answers to this gateway only"
    try:
        same = load_trust(settings.state_dir) == fetch_trust(GatewayAddress.from_openshell_cli())
    except TrustError as exc:
        return Check(name, str(exc))
    return Check(name, "" if same else "the gateway has another key now; run 'countersign guard-setup' again")


def _card(settings: Settings, tenant: Tenant) -> tuple[Check, ...]:
    if settings.service:
        return ()
    cards = CardStore(settings.state_dir)
    return (card_check(tenant, lambda t: cards.card(t.name), wiring.stripe_client(settings).check_customer),)


def cmd_preflight(settings: Settings, args: argparse.Namespace) -> int:
    toml = args.gateway_toml or find_gateway(os.environ, Path.home(), sys.platform).file
    try:
        text = toml.read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(f"cannot read the gateway's configuration: {exc}") from exc
    guard, interceptor = guard_endpoint(settings), Path(args.socket).resolve()
    gateway, policies, cli = gateway_client(), PolicyReader(), OpenShell()
    scope = GatewayScope(settings, gateway)
    checks = [
        *gateway_file_checks(text, interceptor, guard),
        reachable("interceptor", lambda: call_interceptor(interceptor)),
        reachable(settings.guard.name, lambda: call_guard(guard)),
        _trust_check(settings),
    ]
    for tenant in settings.tenants:
        checks += [
            *_card(settings, tenant),
            profile_check(cli, settings, tenant),
            key_check(gateway, settings, tenant),
            *sandbox_checks(settings, tenant, scope, policies, cli),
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
