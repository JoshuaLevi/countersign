"""`countersign devices` and `remove-device`: the signing devices a customer has on file.

Removing a device is how a lost phone is handled. From that moment its
signatures stop counting at the gateway, including a standing permission it
signed, because the gateway looks the key up again on every decision.
"""

from __future__ import annotations

import argparse

from countersign.approvals import KIND_PASSKEY, device_kind
from countersign.config import Settings
from countersign.ledger import Ledger
from countersign.signing import PayerKey
from countersign.storage import PayerKeyStore

PAYER_LEDGER_NAME = "ledger-payer.jsonl"
KEY_ID_SHOWN = 12


class DeviceError(Exception):
    """The device named on the command line cannot be found, or is not unique."""


def _store(settings: Settings) -> PayerKeyStore:
    return PayerKeyStore(settings.state_dir / "payers")


def _tenant_name(settings: Settings, name: str) -> str:
    if settings.tenant(name) is None:
        known = ", ".join(tenant.name for tenant in settings.tenants)
        raise DeviceError(f"unknown customer {name!r} (known: {known})")
    return name


def describe(key: PayerKey) -> str:
    kind = device_kind(key)
    how = f"passkey at {kind['origin']}" if kind["kind"] == KIND_PASSKEY else kind["kind"]
    return f"{key.key_id[:KEY_ID_SHOWN]}  {key.label}  ({how}, set up {key.enrolled_at})"


def cmd_devices(settings: Settings, args: argparse.Namespace) -> int:
    keys = _store(settings).keys(_tenant_name(settings, args.tenant))
    if not keys:
        print("no signing device is set up for this customer")
    for key in keys:
        print(describe(key))
    return 0


def find_device(keys: tuple[PayerKey, ...], wanted: str) -> PayerKey:
    """The one device whose key id starts with ``wanted`` or whose label is ``wanted``."""
    matches = [key for key in keys if key.key_id.startswith(wanted) or key.label == wanted]
    if not matches:
        raise DeviceError(f"no device matches {wanted!r}; see `countersign devices`")
    if len(matches) > 1:
        raise DeviceError(f"more than one device matches {wanted!r}; give more of the key id")
    return matches[0]


def cmd_remove_device(settings: Settings, args: argparse.Namespace) -> int:
    tenant = _tenant_name(settings, args.tenant)
    store = _store(settings)
    key = find_device(store.keys(tenant), args.device)
    store.remove(tenant, key.key_id)
    record = {"tenant": tenant, "key_id": key.key_id, "label": key.label, **device_kind(key)}
    Ledger(settings.state_dir / PAYER_LEDGER_NAME).append("device_removed", record)
    print(f"removed: {describe(key)}")
    return 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    devices = commands.add_parser("devices", help="list a customer's signing devices")
    devices.add_argument("tenant")
    devices.set_defaults(handler=cmd_devices)
    remove = commands.add_parser("remove-device", help="take a signing device off file")
    remove.add_argument("tenant")
    remove.add_argument("device", help="start of the key id, or the device's name")
    remove.set_defaults(handler=cmd_remove_device)
