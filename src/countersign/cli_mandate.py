"""`countersign mandate ...`: the standing permission a customer can sign once.

    countersign mandate draft TENANT --daily 100 --monthly 250 [--days 30]
    countersign mandate show TENANT
    countersign mandate sign TENANT          sign the draft with the software test device
    countersign mandate withdraw TENANT
    countersign mandate tick TENANT [--close]   approve waiting charges that fit, once
"""

from __future__ import annotations

import argparse
import json
from decimal import Decimal, InvalidOperation

from countersign import wiring
from countersign.charges import MINOR_UNITS_PER_MAJOR
from countersign.cli_common import CliError, gateway_client, software_device, tenant_named
from countersign.config import Settings
from countersign.mandate_office import MandateOffice

DEFAULT_DAYS = 30


def to_minor(amount: str) -> int:
    """'200' or '199.50' as a whole number of cents."""
    try:
        minor = Decimal(amount) * MINOR_UNITS_PER_MAJOR
        whole = minor == minor.to_integral_value()
    except InvalidOperation as exc:
        raise CliError(f"{amount!r} is not an amount") from exc
    if not whole or minor <= 0:
        raise CliError(f"{amount!r} is not a positive amount with at most two decimals")
    return int(minor)


def _office(settings: Settings) -> MandateOffice:
    return wiring.mandate_office(settings, gateway_client())


def cmd_draft(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    mandate = _office(settings).draft(
        tenant, daily_minor=to_minor(args.daily), monthly_minor=to_minor(args.monthly), days=args.days
    )
    print(f"drafted {mandate.mandate_id} for {tenant.title}; it waits for the customer's signature")
    print(f"boundary fingerprint: {mandate.boundary_sha256[:12]}")
    return 0


def cmd_show(settings: Settings, args: argparse.Namespace) -> int:
    print(json.dumps(_office(settings).view(tenant_named(settings, args.tenant)), indent=2))
    return 0


def cmd_sign(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    signer, office = software_device(settings, args.device or args.tenant), _office(settings)
    draft = office.gate.standing.store.draft(tenant.name)
    if draft is None:
        raise CliError("there is no standing permission waiting for a signature")
    mandate = office.sign(tenant, signer.sign(draft.to_bytes()))
    print(f"signed: {mandate.mandate_id} is in force until {mandate.expires_at}")
    return 0


def cmd_withdraw(settings: Settings, args: argparse.Namespace) -> int:
    mandate_id = _office(settings).withdraw(tenant_named(settings, args.tenant))
    print(f"withdrawn: {mandate_id}" if mandate_id else "no standing permission was in force")
    return 0


def cmd_tick(settings: Settings, args: argparse.Namespace) -> int:
    """What the customer page does every two seconds, once."""
    tenant = tenant_named(settings, args.tenant)
    accepted = _office(settings).approve_inside(tenant)
    print(f"approved inside the standing permission: {len(accepted)} charge(s)")
    for approved in accepted:
        print(f"  chunk {approved.chunk_id}, policy version {approved.policy_version}")
        if args.close:
            outcome = wiring.approvals(settings, gateway_client()).close_route(tenant, approved)
            print(f"  route {approved.rule_name} closed ({outcome})")
    return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    mandate = commands.add_parser("mandate", help="a customer's standing permission")
    actions = mandate.add_subparsers(dest="mandate_action", required=True)
    draft = actions.add_parser("draft")
    draft.add_argument("tenant")
    draft.add_argument("--daily", required=True, help="most per calendar day (UTC), for example 100 or 99.50")
    draft.add_argument("--monthly", required=True, help="most per calendar month (UTC), for example 250")
    draft.add_argument("--days", type=int, default=DEFAULT_DAYS)
    draft.set_defaults(handler=cmd_draft)
    for name, handler in (("show", cmd_show), ("withdraw", cmd_withdraw)):
        action = actions.add_parser(name)
        action.add_argument("tenant")
        action.set_defaults(handler=handler)
    sign = actions.add_parser("sign")
    sign.add_argument("tenant")
    sign.add_argument("--device", default=None, help="sign with another customer's test device")
    sign.set_defaults(handler=cmd_sign)
    tick = actions.add_parser("tick")
    tick.add_argument("tenant")
    tick.add_argument("--close", action="store_true", help="wait and close each route after use")
    tick.set_defaults(handler=cmd_tick)
