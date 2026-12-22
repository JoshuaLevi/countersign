"""One-time set-up of the guard: its address, its certificate, and the gateway it answers to."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from countersign.config import Settings
from countersign.files import FileError, read_json, write_json
from countersign.guard.certs import (
    CertificateError,
    Certificates,
    ensure_certificates,
    read_certificates,
)
from countersign.guard.trust import GatewayTrust, save_trust

GUARD_DIR = "guard"
TLS_DIR = "tls"
ADDRESS_FILE = "address.json"


class GuardSetupError(Exception):
    """The guard has not been set up, or could not be."""


@dataclass(frozen=True)
class GuardSetup:
    address: str
    tls: Certificates


def _folder(settings: Settings) -> Path:
    return settings.state_dir.absolute() / GUARD_DIR


def set_up(settings: Settings, address: str, trust: GatewayTrust, now: datetime) -> GuardSetup:
    """Safe to run again: a new address or a new gateway key replaces the old one."""
    folder = _folder(settings)
    try:
        tls = ensure_certificates(folder / TLS_DIR, (address,), now)
        write_json(folder / ADDRESS_FILE, {"address": address})
        save_trust(settings.state_dir, trust)
    except (CertificateError, FileError) as exc:
        raise GuardSetupError(str(exc)) from exc
    return GuardSetup(address, tls)


def current(settings: Settings) -> GuardSetup:
    folder = _folder(settings)
    try:
        doc = read_json(folder / ADDRESS_FILE)
        if not isinstance(doc, dict) or not isinstance(doc.get("address"), str):
            raise GuardSetupError("the guard has no address yet; run 'countersign guard-setup' first")
        return GuardSetup(doc["address"], read_certificates(folder / TLS_DIR))
    except (CertificateError, FileError) as exc:
        raise GuardSetupError(str(exc)) from exc
