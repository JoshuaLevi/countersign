"""One-time set-up: Stripe's test mode, the guard, the sandboxes and the gateway's own file."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

from countersign import wiring
from countersign.cards import CardStore
from countersign.cli_common import CliError, key_for_openshell, tenant_named
from countersign.config import HTTPS_PORT, Settings, Tenant
from countersign.gateway import GatewayAddress
from countersign.gateway_place import find_gateway
from countersign.guard.certs import own_address
from countersign.guard.setup import current, set_up
from countersign.guard.trust import fetch_trust
from countersign.moments import now_utc
from countersign.provision import DEFAULT_IMAGE, OpenShell, provision, teardown
from countersign.registration import GuardEndpoint, is_registered, render_block, strip_block
from countersign.storage import MandateStore
from countersign.stripe.keys import (
    OFFLINE_PREFIX,
    KeyFileError,
    load_key,
    new_offline_key,
    read_key_file,
    save_key,
)
from countersign.stripe.setup import DEFAULT_CURRENCY, make_offline_cards, put_cards_on_file

DEFAULT_SOCKET = "run/interceptor.sock"
STRIPE = {"host": "api.stripe.com", "port": HTTPS_PORT}


def _offline_key(settings: Settings) -> str:
    """Keep the stand-in's key when there is one: running sandboxes already hold it."""
    try:
        key = load_key(settings.state_dir)
    except KeyFileError:
        return new_offline_key()
    return key if key.startswith(OFFLINE_PREFIX) else new_offline_key()


def _stripe_key(settings: Settings, key_file: Path | None) -> str:
    """From the file when one is given; otherwise the key an earlier set-up stored."""
    if key_file is not None:
        return read_key_file(key_file)
    try:
        key = load_key(settings.state_dir)
    except KeyFileError:
        key = OFFLINE_PREFIX
    if key.startswith(OFFLINE_PREFIX):
        raise CliError("give --key-file: a file with a line STRIPE_TEST_KEY=...")
    return key


def cmd_at_stripe(settings: Settings, args: argparse.Namespace) -> int:
    """The same company at Stripe itself. Cards and evidence of the stand-in stay where they are."""
    if not settings.processor.local_url:
        raise CliError("these settings name no stand-in, so they are at Stripe already")
    doc = json.loads(args.config.read_text(encoding="utf-8"))
    own = {"state_dir": f"{settings.state_dir.resolve()}-stripe", "papers": str(settings.papers.resolve())}
    file = Path("run").resolve() / f"{args.config.stem}.stripe.json"
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps({**doc, **own, "processor": STRIPE}, indent=2) + "\n", encoding="utf-8")
    print(file)
    return 0


def _end_permissions(settings: Settings) -> None:
    """A standing permission is for one card. With a new card on file it covers nothing."""
    store = MandateStore(settings.state_dir / "mandates")
    for tenant in settings.tenants:
        mandate_id = store.withdraw(tenant.name)
        if mandate_id is not None:
            record = {"tenant": tenant.name, "mandate_id": mandate_id}
            wiring.payer_ledger(settings).append("mandate_withdrawn", record)
            print(f"  {tenant.name}: standing permission withdrawn, it was for the previous card")


def cmd_stripe_setup(settings: Settings, args: argparse.Namespace) -> int:
    offline = bool(settings.processor.local_url)
    if args.offline != offline:
        raise CliError("--offline goes with settings that name a local stand-in, and the other way around")
    save_key(settings.state_dir, _offline_key(settings) if offline else _stripe_key(settings, args.key_file))
    store = CardStore(settings.state_dir)
    if offline:
        cards = make_offline_cards(settings, store, args.currency, fresh=args.fresh)
    else:
        stripe = wiring.stripe_client(settings)
        cards = put_cards_on_file(stripe, settings, store, args.currency, fresh=args.fresh)
    print(f"{'offline stand-in' if offline else 'Stripe test mode'}: key on file (not shown)")
    for card in cards:
        print(f"  {card.tenant}: {card.label}, {card.currency.upper()}")
    if args.fresh:
        _end_permissions(settings)
    return 0


def cmd_guard_setup(settings: Settings, args: argparse.Namespace) -> int:
    """Make the guard's certificate and remember which gateway it answers to."""
    trust = fetch_trust(GatewayAddress.from_openshell_cli())
    setup = set_up(settings, args.address or own_address(), trust, now_utc())
    print(f"{settings.guard.name} will listen on {setup.address}:{settings.guard.port}")
    print(f"it answers only to {trust.issuer}, key {trust.kid}")
    return 0


def cmd_provision(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    if settings.service is None:
        CardStore(settings.state_dir).card(tenant.name)  # no card, no sandbox
    provision(OpenShell(), settings, tenant, key_for_openshell(settings, args.key_file), image=args.image)
    print(f"sandbox {tenant.sandbox} ready for {tenant.title}, with {settings.guard.name} attached")
    return 0


def cmd_teardown(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    teardown(OpenShell(), tenant)
    print(f"removed sandbox, provider and profile of {tenant.name}")
    return 0


def _where_it_works(settings: Settings, tenant: Tenant) -> dict[str, str]:
    host, port = settings.processor.host, str(settings.processor.port)
    if settings.service:
        return {"HOST": host, "PORT": port, "KEY_NAME": settings.service.key}
    card = CardStore(settings.state_dir).card(tenant.name)
    return {
        "STRIPE_HOST": host, "STRIPE_PORT": port, "STRIPE_CUSTOMER": card.customer,
        "STRIPE_CARD": card.payment_method, "CURRENCY": card.currency,
    }  # fmt: skip


def cmd_show(settings: Settings, args: argparse.Namespace) -> int:
    """Print a customer's settings as shell assignments, for the scripts. Nothing here is secret."""
    tenant = tenant_named(settings, args.tenant)
    folder = settings.state_dir.absolute() / "openshell" / tenant.name
    values = {
        "TITLE": tenant.title,
        "SANDBOX": tenant.sandbox,
        "PROFILE_ID": tenant.profile,
        "PROVIDER": tenant.provider,
        "PROFILE_FILE": str(folder / "profile.yaml"),
        "POLICY_FILE": str(folder / "policy.yaml"),
        **_where_it_works(settings, tenant),
        "AGENT_BINARY": settings.agent_binaries[0],
    }
    for name, value in values.items():
        print(f"{name}={shlex.quote(value)}")
    return 0


def guard_endpoint(settings: Settings) -> GuardEndpoint:
    setup = current(settings)
    return GuardEndpoint(settings.guard.name, setup.address, settings.guard.port, setup.tls.ca_cert)


def cmd_gateway_block(settings: Settings, args: argparse.Namespace) -> int:
    """Print the gateway's TOML with our block added or removed (stdin to stdout)."""
    if args.action == "where":
        place = find_gateway(os.environ, Path.home(), sys.platform)
        print(place.file, place.restart, sep="\n")
        return 0
    if args.action == "check":
        return 0 if is_registered(sys.stdin.read()) else 1
    if args.action == "remove":
        sys.stdout.write(strip_block(sys.stdin.read()))
        return 0
    block = render_block(Path(args.socket).resolve(), guard_endpoint(settings))
    if args.action == "only":
        sys.stdout.write(block)
        return 0
    stripped = strip_block(sys.stdin.read())
    separator = "" if stripped.endswith("\n\n") or not stripped else "\n"
    sys.stdout.write(stripped + separator + block)
    return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    stripe = commands.add_parser("stripe-setup", help="put a test card on file for every customer")
    stripe.add_argument("--key-file", type=Path, default=None, help="file with a line STRIPE_TEST_KEY=...")
    stripe.add_argument("--offline", action="store_true", help="use the local stand-in instead of Stripe")
    stripe.add_argument("--currency", default=DEFAULT_CURRENCY)
    stripe.add_argument("--fresh", action="store_true", help="new test customers, with no charges yet")
    stripe.set_defaults(handler=cmd_stripe_setup)
    moved = commands.add_parser("at-stripe", help="these settings with Stripe itself in the place of the stand-in")
    moved.set_defaults(handler=cmd_at_stripe)
    guard = commands.add_parser("guard-setup", help="certificate and gateway key for the guard")
    guard.add_argument("--address", default="", help="address that this host and its containers can both reach")
    guard.set_defaults(handler=cmd_guard_setup)
    make = commands.add_parser("provision", help="create a customer's sandbox in OpenShell")
    make.add_argument("tenant")
    make.add_argument("--image", default=DEFAULT_IMAGE, help="sandbox image reference")
    make.add_argument("--key-file", type=Path, default=None, help="at another service: a file with a line NAME=...")
    make.set_defaults(handler=cmd_provision)
    for name, handler, words in (
        ("teardown", cmd_teardown, "remove a customer's sandbox, provider and profile"),
        ("show", cmd_show, "a customer's settings as shell assignments"),
    ):
        command = commands.add_parser(name, help=words)
        command.add_argument("tenant")
        command.set_defaults(handler=handler)
    block = commands.add_parser("gateway-block", help="our part of the gateway's configuration file")
    block.add_argument("action", choices=["add", "remove", "only", "check", "where"])
    block.add_argument("--socket", default=DEFAULT_SOCKET)
    block.set_defaults(handler=cmd_gateway_block)
