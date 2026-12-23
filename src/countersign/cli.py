"""Command line for the host, for tests and for the scripted demo.

Set up, once:
    countersign stripe-setup --key-file FILE | --offline [--fresh]   a test card for every customer
    countersign guard-setup [--address IP]   certificate and gateway key for the guard
    countersign gateway-block add|remove|only|check   our part of the gateway's configuration
    countersign preflight            check every condition the promise rests on

Per customer:
    countersign provision TENANT     create the customer's sandbox in OpenShell
                                     (--key-file FILE at a service other than Stripe)
    countersign teardown TENANT      remove it again
    countersign openclaw-setup TENANT [--models ID..]   an OpenClaw agent for this customer
    countersign openclaw-jobs TENANT [--every 5m] | --off   start the agent daily, and on news
    countersign openclaw-note TENANT VISIT TEXT | --clear   a message on a visit
    countersign link TENANT [--invite] [--base URL]   the customer's page link
    countersign devices TENANT       the customer's signing devices
    countersign remove-device TENANT DEVICE   take one off file (a lost phone)
    countersign mandate draft|show|sign|withdraw|tick TENANT   standing permission

Without a phone (software test device):
    countersign enroll-test-device TENANT
    countersign sandboxes TENANT     the customer's running sandboxes
    countersign pending TENANT       what is waiting for the customer
    countersign sign TENANT          sign it and approve
    countersign reject TENANT CHUNK REASON

While it runs, and afterwards:
    countersign watch TENANT [--since 10m] [--once]   what is tried, refused, asked and approved
    countersign reconcile [TENANT]   what Stripe charged, next to who said yes
    countersign audit                re-check every customer signature in the log
    countersign ledger               check that no evidence log was edited
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from countersign import (
    cli_audit,
    cli_charges,
    cli_devices,
    cli_mandate,
    cli_openclaw,
    cli_preflight,
    cli_rounds,
    cli_setup,
    cli_watch,
)
from countersign.approvals import ApprovalError
from countersign.audit import AuditError
from countersign.cards import CardError
from countersign.cli_common import CliError
from countersign.config import ConfigError, Settings
from countersign.enrolment import EnrolmentError
from countersign.gateway import GatewayError
from countersign.guard.certs import CertificateError
from countersign.guard.setup import GuardSetupError
from countersign.guard.trust import TrustError
from countersign.history import HistoryError
from countersign.ledger import LedgerError
from countersign.links import LinkError
from countersign.mandate_office import MandateOfficeError
from countersign.openclaw_setup import SetupError
from countersign.provision import ProvisionError
from countersign.registration import RegistrationError
from countersign.storage import StorageError
from countersign.stripe.client import StripeError
from countersign.stripe.keys import KeyFileError
from countersign.verdicts import Refused

DEFAULT_CONFIG, IN_USE = Path("countersign.json"), Path("run") / "settings"  # in the project's folder
DESCRIPTION = "Card charges that only the owner of the card can approve, enforced by OpenShell"
ONLY_CARDS = frozenset(
    {"stripe-setup", "at-stripe", "mandate", "reconcile", "openclaw-note", "openclaw-jobs", "openclaw-rounds"}
)  # fmt: skip
MODULES = (
    cli_setup, cli_preflight, cli_openclaw, cli_rounds, cli_charges, cli_devices, cli_mandate, cli_watch, cli_audit,
)  # fmt: skip
HANDLED_ERRORS = (
    CliError, ConfigError, ApprovalError, AuditError, CardError, CertificateError, EnrolmentError,
    GatewayError, GuardSetupError, HistoryError, KeyFileError, LedgerError, LinkError,
    MandateOfficeError, ProvisionError, Refused, RegistrationError, SetupError, StorageError,
    StripeError, TrustError,
)  # fmt: skip


def settings_in_use() -> Path:
    """What scripts/setup.sh set up last. Stripe's test mode and the stand-in can't run side by side."""
    try:
        return Path(IN_USE.read_text(encoding="utf-8").strip())
    except OSError:
        return DEFAULT_CONFIG


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="countersign", description=DESCRIPTION)
    parser.add_argument("--config", type=Path, default=settings_in_use(), help="default: what was set up last")
    commands = parser.add_subparsers(dest="command", required=True)
    for module in MODULES:
        module.register(commands)
    return parser


def _settings_for(args: argparse.Namespace) -> Settings:
    settings = Settings.load(args.config)
    if settings.service and args.command in ONLY_CARDS:
        raise CliError(f"'{args.command}' is about cards, and these settings are about {settings.place}")
    return settings


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.handler(_settings_for(args), args)
    except HANDLED_ERRORS as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
