"""`countersign mandate ...`: the standing permission a customer can sign once.

    countersign mandate draft TENANT --budget 200 --max-per-part 2 --days 7 --address "..."
    countersign mandate show TENANT
    countersign mandate sign TENANT          sign the draft with the software test device
    countersign mandate withdraw TENANT
    countersign mandate tick TENANT [--close]   approve waiting orders that fit, once
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from countersign.approvals import ApprovalService
from countersign.config import Settings
from countersign.gateway import GatewayAddress, GatewayClient
from countersign.ledger import Ledger
from countersign.mandate_decisions import build_gate
from countersign.mandate_office import MandateOffice, MandateOfficeError
from countersign.orders import MINOR_UNITS_PER_MAJOR
from countersign.scope import GatewayScope
from countersign.secrets_file import load_supplier_keys
from countersign.signing import SoftwareSigner
from countersign.supplier.client import SupplierClient

PAYER_LEDGER_NAME = "ledger-payer.jsonl"
DEFAULT_CURRENCY = "USD"
DEFAULT_DAYS = 7


def _now() -> datetime:
    return datetime.now(UTC)


def build_office(settings: Settings, service: ApprovalService) -> MandateOffice:
    """The mandate office on the real gateway, files and prover."""
    state = settings.state_dir
    gateway = GatewayClient(GatewayAddress.from_openshell_cli())
    supplier = SupplierClient(settings.supplier.host_side_url(), load_supplier_keys(state))
    return MandateOffice(
        gate=build_gate(settings, supplier, _now),
        gateway=gateway,
        pending=service.pending,
        sandboxes_of=GatewayScope(settings, gateway).sandboxes_of,
        ledger=Ledger(state / PAYER_LEDGER_NAME),
    )


def to_minor(amount: str) -> int:
    """'200' or '199.50' as a whole number of minor units."""
    try:
        minor = Decimal(amount) * MINOR_UNITS_PER_MAJOR
    except InvalidOperation as exc:
        raise MandateOfficeError(f"{amount!r} is not an amount") from exc
    if minor != minor.to_integral_value() or minor <= 0:
        raise MandateOfficeError(f"{amount!r} is not a positive amount with at most two decimals")
    return int(minor)


def _office(settings: Settings) -> tuple[MandateOffice, ApprovalService]:
    from countersign.cli import build_service  # the two modules register each other's commands

    service = build_service(settings)
    return build_office(settings, service), service


def _tenant(settings: Settings, name: str):
    tenant = settings.tenant(name)
    if tenant is None:
        raise MandateOfficeError(f"unknown tenant {name!r}")
    return tenant


def cmd_draft(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    office, _ = _office(settings)
    mandate = office.draft(
        tenant, budget_minor=to_minor(args.budget), max_line_quantity=args.max_per_part,
        days=args.days, delivery_address=args.address, currency=args.currency,
    )  # fmt: skip
    print(f"drafted {mandate.mandate_id} for {tenant.title}; it waits for the customer's signature")
    print(f"boundary fingerprint: {mandate.boundary_sha256[:12]}")
    return 0


def cmd_show(settings: Settings, args: argparse.Namespace) -> int:
    office, _ = _office(settings)
    print(json.dumps(office.view(_tenant(settings, args.tenant)), indent=2))
    return 0


def cmd_sign(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    device = settings.state_dir / "devices" / f"{_tenant(settings, args.device or args.tenant).name}.pem"
    if not device.exists():
        raise MandateOfficeError(f"no test device at {device}; run 'countersign enroll-test-device'")
    office, _ = _office(settings)
    draft = office.gate.store.draft(tenant.name)
    if draft is None:
        raise MandateOfficeError("there is no standing permission waiting for a signature")
    mandate = office.sign(tenant, SoftwareSigner.load(device).sign(draft.to_bytes()))
    print(f"signed: {mandate.mandate_id} is in force until {mandate.expires_at}")
    return 0


def cmd_withdraw(settings: Settings, args: argparse.Namespace) -> int:
    office, _ = _office(settings)
    mandate_id = office.withdraw(_tenant(settings, args.tenant))
    print(f"withdrawn: {mandate_id}" if mandate_id else "no standing permission was in force")
    return 0


def cmd_tick(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    office, service = _office(settings)
    accepted = office.approve_inside(tenant)
    print(f"approved inside the standing permission: {len(accepted)} order(s)")
    for approved, digest in accepted:
        print(f"  chunk {approved.chunk_id}, policy version {approved.policy_version}")
        if args.close:
            print(f"  route {approved.rule_name} closed ({service.close_route(tenant, approved, digest)})")
    return 0


def register(commands: argparse._SubParsersAction) -> None:
    mandate = commands.add_parser("mandate", help="a customer's standing permission")
    actions = mandate.add_subparsers(dest="mandate_action", required=True)
    draft = actions.add_parser("draft")
    draft.add_argument("tenant")
    draft.add_argument("--budget", required=True, help="total, for example 200 or 199.50")
    draft.add_argument("--max-per-part", type=int, required=True, help="most units of any one part")
    draft.add_argument("--address", required=True, help="the one delivery address")
    draft.add_argument("--days", type=int, default=DEFAULT_DAYS)
    draft.add_argument("--currency", default=DEFAULT_CURRENCY)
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
