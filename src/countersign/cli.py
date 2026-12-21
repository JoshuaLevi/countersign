"""Command line for operators, tests and the scripted demo.

    countersign init                 create local keys and state folders
    countersign provision TENANT     create the customer's sandbox in OpenShell
    countersign teardown TENANT      remove it again
    countersign enroll-test-device TENANT   enroll a software key as payer device
    countersign pending TENANT       show what is waiting for the customer
    countersign sign TENANT          sign with the software device and approve
    countersign reject TENANT CHUNK REASON
    countersign link TENANT [--invite] [--base URL]   the customer's page link
    countersign devices TENANT       the customer's signing devices
    countersign remove-device TENANT DEVICE   take one off file (a lost phone)
    countersign openclaw-setup TENANT [--models ID..] OpenClaw agent for this customer
    countersign openclaw-note TENANT [TEXT..|--clear]  notes on the job card
    countersign mandate draft|show|sign|withdraw|tick TENANT   standing permission
    countersign ledger               verify the evidence logs
    countersign audit                re-check every customer signature in the log
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from datetime import UTC, datetime
from pathlib import Path

from countersign import cli_audit, cli_devices, cli_mandate, cli_openclaw
from countersign.approvals import ApprovalError, ApprovalService
from countersign.audit import AuditError
from countersign.config import ConfigError, Settings, Tenant
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.interceptor.registration import (
    RegistrationError,
    is_registered,
    render_block,
    strip_block,
)
from countersign.ledger import Ledger, verify
from countersign.links import LINKS_FILE_NAME, LinkError, LinkStore
from countersign.mandate_office import MandateOfficeError
from countersign.openclaw_setup import SetupError
from countersign.provision import OpenShell, ProvisionError, provision, teardown
from countersign.scope import GatewayScope
from countersign.secrets_file import SecretsError, ensure_supplier_keys, load_supplier_keys
from countersign.signing import SoftwareSigner
from countersign.spend import SPEND_LEDGER_NAME
from countersign.storage import PayerKeyStore, SignatureStore
from countersign.supplier.client import SupplierClient, SupplierClientError

PAYER_LEDGER_NAME = "ledger-payer.jsonl"
GATEWAY_LEDGER_NAME = "ledger-gateway.jsonl"
DEFAULT_CONFIG = Path("countersign.json")
DESCRIPTION = "Payer-signed permissions for OpenShell sandboxes"


class CliError(Exception):
    """A problem to report to the person at the terminal."""


HANDLED_ERRORS = (
    CliError,
    ConfigError,
    SecretsError,
    ApprovalError,
    GatewayError,
    ProvisionError,
    RegistrationError,
    SupplierClientError,
    LinkError,
    SetupError,
    MandateOfficeError,
    cli_devices.DeviceError,
    AuditError,
)
LOCAL_BASES = ("http://127.0.0.1", "http://localhost")


def build_service(settings: Settings) -> ApprovalService:
    state = settings.state_dir
    supplier_url = settings.supplier.host_side_url()
    gateway = GatewayClient(GatewayAddress.from_openshell_cli())
    return ApprovalService(
        settings=settings,
        gateway=gateway,
        sandboxes_of=GatewayScope(settings, gateway).sandboxes_of,
        supplier=SupplierClient(supplier_url, load_supplier_keys(state)),
        keys=PayerKeyStore(state / "payers"),
        signatures=SignatureStore(state / "signatures"),
        ledger=Ledger(state / PAYER_LEDGER_NAME),
        clock=lambda: datetime.now(UTC),
    )


def _tenant(settings: Settings, name: str) -> Tenant:
    tenant = settings.tenant(name)
    if tenant is None:
        known = ", ".join(t.name for t in settings.tenants)
        raise CliError(f"unknown tenant {name!r}; known: {known}")
    return tenant


def _device_path(settings: Settings, tenant: Tenant) -> Path:
    return settings.state_dir / "devices" / f"{tenant.name}.pem"


def cmd_init(settings: Settings, _: argparse.Namespace) -> int:
    keys = ensure_supplier_keys(settings.state_dir, [t.account for t in settings.tenants])
    for folder in ("payers", "signatures", "devices", "profiles"):
        (settings.state_dir / folder).mkdir(parents=True, exist_ok=True)
    print(f"state folder: {settings.state_dir}")
    print(f"supplier keys present for: {', '.join(sorted(keys))} (values not shown)")
    return 0


def cmd_provision(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    key = load_supplier_keys(settings.state_dir).get(tenant.account)
    if key is None:
        raise CliError(f"no supplier key for {tenant.account}; run 'countersign init'")
    provision(
        OpenShell(), tenant, key, settings.agent_binaries, settings.state_dir / "profiles",
        image=args.image,
    )  # fmt: skip
    print(f"sandbox {tenant.sandbox} ready for {tenant.title}")
    return 0


def cmd_teardown(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    teardown(OpenShell(), tenant)
    print(f"removed sandbox, provider and profile of {tenant.name}")
    return 0


def cmd_enroll_test_device(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    path = _device_path(settings, tenant)
    if path.exists():
        raise CliError(f"{path} already exists; this tenant already has a test device")
    path.parent.mkdir(parents=True, exist_ok=True)
    signer = SoftwareSigner.generate()
    key = build_service(settings).enroll(tenant, signer.public_jwk(), args.label)
    signer.save(path)
    print(f"enrolled software device '{key.label}' for {tenant.title}, key id {key.key_id}")
    return 0


def cmd_pending(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    payable, unpayable = build_service(settings).pending(tenant)
    if args.json:
        views = {"payable": [p.to_view() for p in payable], "unpayable": [u.to_view() for u in unpayable]}
        print(json.dumps(views, indent=2))
        return 0
    print(f"{tenant.title}: {len(payable)} order(s) to sign, {len(unpayable)} refused request(s)")
    for item in payable:
        view = item.to_view()
        print(f"  chunk {view['chunk_id']}: {view['total']} -> {view['order']['delivery_address']}")
        for line in view["order"]["items"]:
            print(f"    {line['quantity']} x {line['name']} ({line['sku']})")
    for refused in unpayable:
        print(f"  chunk {refused.proposal.chunk_id}: REFUSED, {refused.reason}")
    return 0


def cmd_sign(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    device = _device_path(settings, _tenant(settings, args.device or args.tenant))
    if not device.exists():
        raise CliError(f"no test device at {device}; run 'countersign enroll-test-device'")
    service = build_service(settings)
    payable, _ = service.pending(tenant)
    chosen = [p for p in payable if args.chunk in (None, p.proposal.chunk_id)]
    if len(chosen) != 1:
        raise CliError(f"expected exactly one order to sign, found {len(chosen)}")
    pending = chosen[0]
    envelope = SoftwareSigner.load(device).sign(pending.statement.to_bytes())
    approved = service.submit(tenant, envelope)
    print(f"signed and approved: chunk {approved.chunk_id}, policy version {approved.policy_version}")
    if args.close:
        outcome = service.close_route(tenant, approved, pending.statement.route.order_digest)
        print(f"route {approved.rule_name} closed ({outcome})")
    return 0


def cmd_reject(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant(settings, args.tenant)
    build_service(settings).reject(tenant, args.chunk, args.reason)
    print(f"rejected chunk {args.chunk}")
    return 0


def cmd_link(settings: Settings, args: argparse.Namespace) -> int:
    """Print the customer's page link; with --invite it can set up one signing device."""
    tenant = _tenant(settings, args.tenant)
    # By default the first address passkeys work at (a name, never a bare IP address).
    base = (args.base or settings.passkey_origins[0]).rstrip("/")
    # Browsers only offer the signing key API over https or on this machine.
    if not base.startswith("https://") and not base.startswith(LOCAL_BASES):
        raise CliError("--base must be an https:// address (or localhost)")
    links = LinkStore(settings.state_dir / LINKS_FILE_NAME)
    url = f"{base}/c/{links.page_token(tenant.name)}"
    if args.invite:
        url = f"{url}#invite={links.new_invite(tenant.name)}"
    print(url)
    return 0


def cmd_show(settings: Settings, args: argparse.Namespace) -> int:
    """Print a tenant's settings as shell assignments, for the scripts."""
    tenant = _tenant(settings, args.tenant)
    values = {
        "SANDBOX": tenant.sandbox,
        "ACCOUNT": tenant.account,
        "SUPPLIER_HOST": tenant.supplier.host,
        "SUPPLIER_PORT": str(tenant.supplier.port),
        "AGENT_BINARY": settings.agent_binaries[0],
        "PROFILE_ID": tenant.profile,
        "PROVIDER": tenant.provider,
        "PROFILE_FILE": str(settings.state_dir / "profiles" / f"{tenant.profile}.yaml"),
    }
    for name, value in values.items():
        print(f"{name}={shlex.quote(value)}")
    return 0


def cmd_orders(settings: Settings, args: argparse.Namespace) -> int:
    """Count the orders the supplier really received, optionally for one digest."""
    tenant = _tenant(settings, args.tenant)
    supplier = SupplierClient(
        tenant.supplier.host_side_url(), load_supplier_keys(settings.state_dir)
    )
    placed = supplier.placed_orders(tenant.account)
    matching = [digest for digest in placed if args.digest in (None, digest)]
    print(f"orders placed: {len(matching)}")
    return 0


def cmd_ledger(settings: Settings, _: argparse.Namespace) -> int:
    failures = 0
    for name in (GATEWAY_LEDGER_NAME, PAYER_LEDGER_NAME, SPEND_LEDGER_NAME):
        path = settings.state_dir / name
        if not path.exists():
            print(f"{name}: not written yet")
            continue
        check = verify(path)
        failures += 0 if check.ok else 1
        print(f"{name}: {check.entries} entries, {check.message}")
    return 1 if failures else 0


def cmd_gateway_block(_: Settings, args: argparse.Namespace) -> int:
    """Print the gateway TOML with our block added or removed (stdin -> stdout)."""
    if args.action == "only":
        sys.stdout.write(render_block(Path(args.socket).resolve()))
        return 0
    current = sys.stdin.read()
    if args.action == "check":
        return 0 if is_registered(current) else 1
    stripped = strip_block(current)
    if args.action == "add":
        socket = Path(args.socket).resolve()
        separator = "" if stripped.endswith("\n\n") or not stripped else "\n"
        sys.stdout.write(stripped + separator + render_block(socket))
    else:
        sys.stdout.write(stripped)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="countersign", description=DESCRIPTION)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").set_defaults(handler=cmd_init)
    provision_cmd = commands.add_parser("provision")
    provision_cmd.add_argument("tenant")
    provision_cmd.add_argument("--image", default=None, help="sandbox image reference")
    provision_cmd.set_defaults(handler=cmd_provision)
    teardown_cmd = commands.add_parser("teardown")
    teardown_cmd.add_argument("tenant")
    teardown_cmd.set_defaults(handler=cmd_teardown)
    enroll_cmd = commands.add_parser("enroll-test-device")
    enroll_cmd.add_argument("tenant")
    enroll_cmd.add_argument("--label", default="software test device")
    enroll_cmd.set_defaults(handler=cmd_enroll_test_device)
    pending_cmd = commands.add_parser("pending")
    pending_cmd.add_argument("tenant")
    pending_cmd.add_argument("--json", action="store_true")
    pending_cmd.set_defaults(handler=cmd_pending)
    sign_cmd = commands.add_parser("sign")
    sign_cmd.add_argument("tenant")
    sign_cmd.add_argument("--chunk", default=None)
    sign_cmd.add_argument("--device", default=None, help="sign with another tenant's test device")
    sign_cmd.add_argument("--close", action="store_true", help="wait for the order, then close the route")
    sign_cmd.set_defaults(handler=cmd_sign)
    reject_cmd = commands.add_parser("reject")
    reject_cmd.add_argument("tenant")
    reject_cmd.add_argument("chunk")
    reject_cmd.add_argument("reason")
    reject_cmd.set_defaults(handler=cmd_reject)
    link_cmd = commands.add_parser("link")
    link_cmd.add_argument("tenant")
    link_cmd.add_argument("--invite", action="store_true", help="add a one-time device set-up code")
    link_cmd.add_argument("--base", default=None, help="public https address of the payer page")
    link_cmd.set_defaults(handler=cmd_link)
    show_cmd = commands.add_parser("show")
    show_cmd.add_argument("tenant")
    show_cmd.set_defaults(handler=cmd_show)
    orders_cmd = commands.add_parser("orders")
    orders_cmd.add_argument("tenant")
    orders_cmd.add_argument("--digest", default=None)
    orders_cmd.set_defaults(handler=cmd_orders)
    commands.add_parser("ledger").set_defaults(handler=cmd_ledger)
    block_cmd = commands.add_parser("gateway-block")
    block_cmd.add_argument("action", choices=["add", "remove", "only", "check"])
    block_cmd.add_argument("--socket", default="run/interceptor.sock")
    block_cmd.set_defaults(handler=cmd_gateway_block)
    cli_openclaw.register(commands)
    cli_mandate.register(commands)
    cli_devices.register(commands)
    cli_audit.register(commands)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = Settings.load(args.config)
        return args.handler(settings, args)
    except HANDLED_ERRORS as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
