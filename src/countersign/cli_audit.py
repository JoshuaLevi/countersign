"""Checks afterwards: `audit`, `ledger` and `reconcile`.

`audit` repeats every signature check from the evidence log, `ledger` checks
that no log was edited, and `reconcile` puts what Stripe charged next to who
said yes to it.
"""

from __future__ import annotations

import argparse
import json

from countersign import wiring
from countersign.audit import (
    FAILED,
    FROM_LOG,
    ON_FILE,
    ON_FILE_UNLOGGED,
    UNKNOWN_KEY,
    VERIFIED,
    AuditError,
    read_entries,
    recheck,
)
from countersign.cli_common import tenant_named
from countersign.config import Settings
from countersign.guard.service import LEDGER_NAME as GUARD_LEDGER_NAME
from countersign.history import NOBODY, SIGNED, STANDING, Line, unsigned
from countersign.interceptor.service import LEDGER_NAME as GATEWAY_LEDGER_NAME
from countersign.ledger import verify
from countersign.signing import PayerKey
from countersign.spend import SPEND_LEDGER_NAME
from countersign.storage import StorageError

LEDGERS = (GATEWAY_LEDGER_NAME, GUARD_LEDGER_NAME, wiring.PAYER_LEDGER_NAME, SPEND_LEDGER_NAME)
SUBJECT_SHOWN = 12
SOURCES = (
    (FROM_LOG, "with the public key in the log"),
    (ON_FILE, "with the key on file"),
    (ON_FILE_UNLOGGED, "with the key on file, enrolment not in this log"),
)


def _keys_on_file(settings: Settings) -> dict[str, tuple[PayerKey, ...]]:
    store = wiring.payer_keys(settings)
    try:
        return {tenant.name: store.keys(tenant.name) for tenant in settings.tenants}
    except StorageError as exc:
        raise AuditError(f"cannot read the keys on file: {exc}") from exc


def cmd_audit(settings: Settings, _: argparse.Namespace) -> int:
    name = wiring.PAYER_LEDGER_NAME
    path = settings.state_dir / name
    if not path.exists():
        print(f"{name}: not written yet")
        return 0
    chain = verify(path)
    print(f"{name}: {chain.entries} entries, {chain.message}")
    checks = recheck(read_entries(path), _keys_on_file(settings))
    outcomes = [check.outcome for check in checks]
    count = {outcome: outcomes.count(outcome) for outcome in (VERIFIED, UNKNOWN_KEY, FAILED)}
    print(f"customer signatures in the log: {len(checks)}")
    print(f"  verified again: {count[VERIFIED]}")
    sources = [check.detail for check in checks if check.outcome == VERIFIED]
    for source, words in SOURCES:
        print(f"    {words}: {sources.count(source)}")
    print(f"  cannot be checked: {count[UNKNOWN_KEY]} (no public key for that device in the log or on file)")
    print(f"  failed: {count[FAILED]}")
    for check in checks:
        if check.outcome == FAILED:
            subject = check.subject[:SUBJECT_SHOWN]
            print(f"  entry {check.seq} ({check.kind}, {check.tenant}, {subject}): {check.detail}")
    return 0 if chain.ok and not count[FAILED] else 1


def cmd_ledger(settings: Settings, _: argparse.Namespace) -> int:
    failures = 0
    for name in LEDGERS:
        path = settings.state_dir / name
        if not path.exists():
            print(f"{name}: not written yet")
            continue
        check = verify(path)
        failures += 0 if check.ok else 1
        print(f"{name}: {check.entries} entries, {check.message}")
    return 1 if failures else 0


def _who(line: Line) -> str:
    return {
        SIGNED: f"approved by the customer ({line.by})",
        STANDING: f"inside the customer's standing permission ({line.by})",
        NOBODY: "NOBODY APPROVED THIS",
    }[line.yes]


def cmd_reconcile(settings: Settings, args: argparse.Namespace) -> int:
    """Every charge on every card, next to its yes. Fails when a charge has none."""
    tenants = [tenant_named(settings, args.tenant)] if args.tenant else list(settings.tenants)
    history = wiring.card_history(settings)
    found = {tenant.name: history.lines(tenant) for tenant in tenants}
    missing = sum(len(unsigned(lines)) for lines in found.values())
    if args.json:
        views = {name: [line.to_view() for line in lines] for name, lines in found.items()}
        print(json.dumps(views, indent=2))
        return 1 if missing else 0
    for tenant in tenants:
        lines = found[tenant.name]
        print(f"{tenant.title}: {len(lines)} charge(s)")
        for line in lines:
            print(f"  {line.at}  {line.total:>14}  visit {line.visit or '-'}: {_who(line)}")
    print(f"charges without a yes from the owner of the card: {missing}")
    return 1 if missing else 0


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    audit = commands.add_parser("audit", help="re-check every customer signature in the evidence log")
    audit.set_defaults(handler=cmd_audit)
    ledger = commands.add_parser("ledger", help="check that no evidence log was edited")
    ledger.set_defaults(handler=cmd_ledger)
    reconcile = commands.add_parser("reconcile", help="what Stripe charged, next to who said yes")
    reconcile.add_argument("tenant", nargs="?", default="")
    reconcile.add_argument("--json", action="store_true")
    reconcile.set_defaults(handler=cmd_reconcile)
