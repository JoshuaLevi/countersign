"""`countersign audit`: repeat the gateway's signature checks from the evidence log."""

from __future__ import annotations

import argparse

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
from countersign.config import Settings
from countersign.ledger import verify
from countersign.signing import PayerKey
from countersign.storage import PayerKeyStore, StorageError

PAYER_LEDGER_NAME = "ledger-payer.jsonl"
SUBJECT_SHOWN = 12
SOURCES = (
    (FROM_LOG, "with the public key in the log"),
    (ON_FILE, "with the key on file"),
    (ON_FILE_UNLOGGED, "with the key on file, enrolment not in this log"),
)


def _keys_on_file(settings: Settings) -> dict[str, tuple[PayerKey, ...]]:
    store = PayerKeyStore(settings.state_dir / "payers")
    try:
        return {tenant.name: store.keys(tenant.name) for tenant in settings.tenants}
    except StorageError as exc:
        raise AuditError(f"cannot read the keys on file: {exc}") from exc


def cmd_audit(settings: Settings, _: argparse.Namespace) -> int:
    path = settings.state_dir / PAYER_LEDGER_NAME
    if not path.exists():
        print(f"{PAYER_LEDGER_NAME}: not written yet")
        return 0
    chain = verify(path)
    print(f"{PAYER_LEDGER_NAME}: {chain.entries} entries, {chain.message}")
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


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    audit = commands.add_parser("audit", help="re-check every customer signature in the evidence log")
    audit.set_defaults(handler=cmd_audit)
