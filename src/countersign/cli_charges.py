"""The customer's side from the terminal: see what waits, sign it with a test device, refuse it.

Real customers use the page. These commands exist for tests, for the scripted
demo, and to show that the operator's own seat has no way around a signature.
"""

from __future__ import annotations

import argparse
import json

from countersign import wiring
from countersign.approvals import PendingCharge, Unsignable
from countersign.charges import format_money
from countersign.cli_common import (
    CliError,
    device_path,
    gateway_client,
    software_device,
    tenant_named,
)
from countersign.config import Settings
from countersign.links import LINKS_FILE_NAME, LinkStore
from countersign.request_approvals import PendingRequest
from countersign.signing import SoftwareSigner

LOCAL_BASES = ("http://127.0.0.1", "http://localhost")


def cmd_enroll_test_device(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    path = device_path(settings, tenant)
    if path.exists():
        raise CliError(f"{path} already exists; this customer already has a test device")
    path.parent.mkdir(parents=True, exist_ok=True)
    signer = SoftwareSigner.generate()
    key = wiring.devices(settings).enroll(tenant, signer.public_jwk(), args.label, None)
    signer.save(path)
    print(f"enrolled software device '{key.label}' for {tenant.title}, key id {key.key_id}")
    return 0


def _show_charge(item: PendingCharge) -> None:
    charge, view = item.statement.charge, item.to_view()
    print(f"  chunk {view['chunk_id']}: {view['total']} on {charge.card}, visit {charge.visit}")
    for line in charge.items:
        print(f"    {format_money(line.amount_minor, charge.currency)}  {line.text}")
    print(f"    {charge.description}")


def _show_request(item: PendingRequest) -> None:
    route = item.statement.route
    print(f"  chunk {item.proposal.chunk_id}: {item.statement.says}")
    print(f"    {route.method} {route.path} at {route.host}")
    if item.proposal.rationale:
        print(f"    the agent's note, not checked: {item.proposal.rationale}")


def _show_refused(item: Unsignable) -> None:
    print(f"  chunk {item.proposal.chunk_id}: REFUSED, {item.reason}")


def cmd_pending(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    payable, unpayable = wiring.desk(settings, gateway_client()).pending(tenant)
    if args.json:
        views = {"payable": [p.to_view() for p in payable], "unpayable": [u.to_view() for u in unpayable]}
        print(json.dumps(views, indent=2))
        return 0
    if settings.service:
        print(f"{tenant.title}: {len(payable)} request(s) to sign, {len(unpayable)} that nobody can sign")
    else:
        print(f"{tenant.title}: {len(payable)} charge(s) to sign, {len(unpayable)} request(s) nobody can sign")
    for item in payable:
        _show_request(item) if isinstance(item, PendingRequest) else _show_charge(item)
    for refused in unpayable:
        _show_refused(refused)
    return 0


def cmd_sign(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    signer = software_device(settings, args.device or args.tenant)
    service = wiring.desk(settings, gateway_client())
    payable, _ = service.pending(tenant)
    chosen = [p for p in payable if args.chunk in (None, p.proposal.chunk_id)]
    if len(chosen) != 1:
        raise CliError(f"expected exactly one {'request' if settings.service else 'charge'} to sign, found {len(chosen)}")
    approved = service.submit(tenant, signer.sign(chosen[0].statement.to_bytes()))
    print(f"signed and approved: chunk {approved.chunk_id}, policy version {approved.policy_version}")
    if args.close:
        print(f"route {approved.rule_name} closed ({service.close_route(tenant, approved)})")
    return 0


def cmd_reject(settings: Settings, args: argparse.Namespace) -> int:
    tenant = tenant_named(settings, args.tenant)
    wiring.desk(settings, gateway_client()).reject(tenant, args.chunk, args.reason)
    print(f"refused chunk {args.chunk}")
    return 0


def cmd_link(settings: Settings, args: argparse.Namespace) -> int:
    """Print the customer's page link; with --invite it can set up one signing device, with six digits."""
    tenant = tenant_named(settings, args.tenant)
    # By default the first address passkeys work at (a name, never a bare IP address).
    base = (args.base or settings.passkey_origins[0]).rstrip("/")
    # Browsers only offer the signing key API over https or on this machine.
    if not base.startswith("https://") and not base.startswith(LOCAL_BASES):
        raise CliError("--base must be an https:// address (or localhost)")
    links = LinkStore(settings.state_dir / LINKS_FILE_NAME)
    url = f"{base}/c/{links.page_token(tenant.name)}"
    if not args.invite:
        print(url)
        return 0
    invite = links.new_invite(tenant.name)
    print(f"{url}#invite={invite.code}")
    # Whoever passes the link on must not be able to use it.
    print(f"digits: {invite.digits[:3]} {invite.digits[3:]} (tell the owner yourself, not in the message with the link)")
    return 0


def cmd_sandboxes(settings: Settings, args: argparse.Namespace) -> int:
    for name in wiring.roster(settings, gateway_client()).sandboxes_of(tenant_named(settings, args.tenant)):
        print(name)
    return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    enroll = commands.add_parser("enroll-test-device", help="put a software key on file as a customer's device")
    enroll.add_argument("tenant")
    enroll.add_argument("--label", default="software test device")
    enroll.set_defaults(handler=cmd_enroll_test_device)
    sandboxes = commands.add_parser("sandboxes", help="a customer's running sandboxes")
    sandboxes.add_argument("tenant")
    sandboxes.set_defaults(handler=cmd_sandboxes)
    pending = commands.add_parser("pending", help="what is waiting for a customer")
    pending.add_argument("tenant")
    pending.add_argument("--json", action="store_true")
    pending.set_defaults(handler=cmd_pending)
    sign = commands.add_parser("sign", help="sign with the software test device and approve")
    sign.add_argument("tenant")
    sign.add_argument("--chunk", default=None)
    sign.add_argument("--device", default=None, help="sign with another customer's test device")
    sign.add_argument("--close", action="store_true", help="wait for the charge, then close the route")
    sign.set_defaults(handler=cmd_sign)
    reject = commands.add_parser("reject", help="refuse a charge; the agent gets the reason")
    reject.add_argument("tenant")
    reject.add_argument("chunk")
    reject.add_argument("reason")
    reject.set_defaults(handler=cmd_reject)
    link = commands.add_parser("link", help="a customer's own page link")
    link.add_argument("tenant")
    link.add_argument("--invite", action="store_true", help="add a one-time device set-up code")
    link.add_argument("--base", default=None, help="public https address of the customer page")
    link.set_defaults(handler=cmd_link)
