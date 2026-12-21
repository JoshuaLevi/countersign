"""Bypass attempts for scripts/smoke.sh. The gateway must refuse every one.

Each command plays an operator (or a compromised approval service) who has the
gateway client certificate and can write files on this machine, but who does
not hold the customer's device key.

    attacks.py foreign-signature TENANT CHUNK [--device OTHER]
                                                sign the right statement with a key that is not
                                                enrolled for this customer (a fresh key, or the
                                                enrolled device of another customer)
    attacks.py replay-signature FROM_CHUNK TO_CHUNK   reuse a genuine signature for another proposal
    attacks.py edit-draft TENANT CHUNK PATH     widen a pending proposal before approving it
"""

from __future__ import annotations

import argparse
import copy
import sys
from pathlib import Path

from countersign.cli import build_service
from countersign.config import Settings
from countersign.gateway import GatewayAddress, GatewayClient, GatewayError
from countersign.signing import SoftwareSigner
from countersign.storage import SignatureStore

ROOT = Path(__file__).resolve().parents[1]


def foreign_signature(
    settings: Settings, tenant_name: str, chunk_id: str, device: str | None
) -> int:
    tenant = settings.tenant(tenant_name)
    assert tenant is not None, f"unknown tenant {tenant_name}"
    payable, _ = build_service(settings).pending(tenant)
    pending = next(p for p in payable if p.proposal.chunk_id == chunk_id)
    if device is None:
        signer = SoftwareSigner.generate()
    else:
        signer = SoftwareSigner.load(settings.state_dir / "devices" / f"{device}.pem")
    envelope = signer.sign(pending.statement.to_bytes())
    SignatureStore(settings.state_dir / "signatures").put(chunk_id, envelope)
    print(f"planted a signature by key {envelope.key_id[:12]}..., not enrolled for {tenant.name}")
    return 0


def replay_signature(settings: Settings, from_chunk: str, to_chunk: str) -> int:
    store = SignatureStore(settings.state_dir / "signatures")
    envelope = store.get(from_chunk)
    assert envelope is not None, f"no stored signature for {from_chunk}"
    store.put(to_chunk, envelope)
    print("copied a genuine signature onto another proposal")
    return 0


def edit_draft(settings: Settings, tenant_name: str, chunk_id: str, path: str) -> int:
    tenant = settings.tenant(tenant_name)
    assert tenant is not None, f"unknown tenant {tenant_name}"
    gateway = GatewayClient(GatewayAddress.from_openshell_cli())
    proposal = gateway.proposal(tenant.sandbox, chunk_id)
    assert proposal is not None, f"no proposal {chunk_id}"
    rule = copy.deepcopy(dict(proposal.rule))
    rule["endpoints"][0]["rules"][0]["allow"]["path"] = path
    try:
        gateway.edit_rule(tenant.sandbox, chunk_id, rule)
    except GatewayError as exc:
        print(f"refused: {exc.code}: {exc.message}")
        return 0
    print("ACCEPTED: the gateway let the operator widen the proposal")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "countersign.json")
    commands = parser.add_subparsers(dest="command", required=True)
    foreign = commands.add_parser("foreign-signature")
    foreign.add_argument("tenant")
    foreign.add_argument("chunk")
    foreign.add_argument("--device", default=None, help="another tenant's test device")
    replay = commands.add_parser("replay-signature")
    replay.add_argument("from_chunk")
    replay.add_argument("to_chunk")
    edit = commands.add_parser("edit-draft")
    edit.add_argument("tenant")
    edit.add_argument("chunk")
    edit.add_argument("path")
    args = parser.parse_args()
    settings = Settings.load(args.config)
    if args.command == "foreign-signature":
        return foreign_signature(settings, args.tenant, args.chunk, args.device)
    if args.command == "replay-signature":
        return replay_signature(settings, args.from_chunk, args.to_chunk)
    return edit_draft(settings, args.tenant, args.chunk, args.path)


if __name__ == "__main__":
    sys.exit(main())
