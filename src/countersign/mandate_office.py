"""The payer side of a standing permission: draft, show, sign, withdraw, use.

The shop drafts a mandate (budget, most of any one part, address, end date);
the customer reads it on their own device and signs it with their enrolled
key, or declines. While it is in force, a clerk asks the gateway to approve
pending orders that fit it. The clerk's opinion is only a filter: the gateway
interceptor judges every approval again on its own.
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from countersign.approvals import Approved, PendingOrder
from countersign.boundary import BoundaryError, boundary_for, boundary_hash
from countersign.config import Tenant
from countersign.gateway import GatewayError
from countersign.ledger import Ledger
from countersign.mandate_decisions import MandateGate, boundary_file
from countersign.mandates import Mandate, MandateError, breaches, new_mandate
from countersign.orders import Order, format_money
from countersign.scope import ScopeError
from countersign.signing import Envelope, SignatureError, b64url_encode, verify_envelope
from countersign.spend import SpendError
from countersign.storage import StorageError

FILE_MODE = 0o600
ID_BYTES = 6
RULE_LINE = re.compile(r"^\s+(?:- )?(method|path|host|port):\s*(\S+)\s*$")
PLAIN_WORDS = (
    (re.compile(r"^GET /catalogue/"), "look up parts in the supplier's catalogue"),
    (re.compile(r"^GET /accounts/[^/]+/quotes/"), "read the quotes it asked for"),
    (re.compile(r"^POST /accounts/[^/]+/quotes$"), "ask the supplier for a quote"),
    (re.compile(r"^POST /accounts/[^/]+/orders/"), "place an order on your account, within the limits above"),
)


class MandateOfficeError(Exception):
    """The request about a standing permission cannot be carried out."""


class Approver(Protocol):
    def approve(self, sandbox: str, chunk_id: str, review_token: str) -> tuple[int, str]: ...


def describe_boundary(boundary_yaml: str) -> list[dict[str, str]]:
    """The network rules of a boundary, each with a plain-words reading where one is known."""
    described: list[dict[str, str]] = []
    method = ""
    for line in boundary_yaml.splitlines():
        match = RULE_LINE.match(line)
        if not match:
            continue
        name, value = match.groups()
        if name == "method":
            method = value
        elif name == "path" and method:
            rule = f"{method} {value}"
            plain = next((words for pattern, words in PLAIN_WORDS if pattern.match(rule)), "")
            described.append({"rule": rule, "plain": plain})
            method = ""
    return described


@dataclass
class MandateOffice:
    gate: MandateGate
    gateway: Approver
    pending: Callable[[Tenant], tuple[Sequence[PendingOrder], Sequence[Any]]]
    sandboxes_of: Callable[[Tenant], Sequence[str]]
    ledger: Ledger
    new_id: Callable[[], str] = lambda: "m-" + secrets.token_hex(ID_BYTES)
    # chunk id -> fingerprint of the sandbox policy the gateway refused it under
    _refused: dict[str, str] = field(default_factory=dict)

    def _policy_fingerprint(self, sandbox: str) -> str:
        """Changes when the sandbox's effective policy changes; empty while it cannot be read."""
        try:
            return boundary_hash(self.gate.policies.effective_policy(sandbox))
        except BoundaryError:
            return ""

    def _still_refused(self, sandbox: str, chunk_id: str) -> bool:
        """A refused request is only worth repeating once the sandbox's policy has changed."""
        if chunk_id not in self._refused:
            return False
        return self._refused[chunk_id] == self._policy_fingerprint(sandbox)

    def draft(
        self, tenant: Tenant, *, budget_minor: int, max_line_quantity: int, days: int,
        delivery_address: str, currency: str,
    ) -> Mandate:  # fmt: skip
        """Prepare a mandate, and the boundary it names, for the customer to read."""
        gate = self.gate
        try:
            sandboxes = tuple(self.sandboxes_of(tenant))
            if not sandboxes:
                raise MandateOfficeError("no sandbox holds this customer's supplier credential yet")
            boundary = boundary_for(
                gate.policies.effective_policy(sandboxes[0]), tenant, gate.settings.agent_binaries
            )
            path = boundary_file(gate.settings.state_dir, boundary_hash(boundary))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(boundary, encoding="utf-8")
            os.chmod(path, FILE_MODE)
            for sandbox in sandboxes:
                proof = gate.prover.check(path, gate.policies.effective_policy(sandbox))
                if not proof.within:
                    raise MandateOfficeError(f"sandbox {sandbox} is already outside the boundary: {proof.detail}")
            mandate = new_mandate(
                tenant=tenant, mandate_id=self.new_id(), boundary_sha256=boundary_hash(boundary),
                currency=currency, budget_minor=budget_minor, max_line_quantity=max_line_quantity,
                delivery_address=delivery_address, now=gate.clock(), days=days,
            )  # fmt: skip
            gate.store.save_draft(mandate)
        except (BoundaryError, MandateError, StorageError, ScopeError, OSError) as exc:
            raise MandateOfficeError(f"the standing permission could not be drafted: {exc}") from exc
        self.ledger.append("mandate_drafted", {"tenant": tenant.name, **mandate.to_dict()})
        return mandate

    def sign(self, tenant: Tenant, envelope: Envelope) -> Mandate:
        """Put the drafted mandate in force with the customer's signature."""
        gate = self.gate
        try:
            draft = gate.store.draft(tenant.name)
            if draft is None:
                raise MandateOfficeError("there is no standing permission waiting for a signature")
            if envelope.statement != draft.to_bytes():
                raise MandateOfficeError("that is not the standing permission that was shown")
            if draft.expired(gate.clock()):
                raise MandateOfficeError("this standing permission has already run out")
            key = gate.keys.find(tenant.name, envelope.key_id)
            if key is None:
                raise MandateOfficeError("this device is not enrolled for this customer")
            verify_envelope(envelope, key)
            gate.store.put_signed(tenant.name, envelope)
        except (SignatureError, StorageError) as exc:
            raise MandateOfficeError(f"the signature was not accepted: {exc}") from exc
        self.ledger.append(
            "mandate_signed",
            {
                "tenant": tenant.name,
                "mandate_id": draft.mandate_id,
                **envelope.to_dict(),
            },
        )
        return draft

    def decline(self, tenant: Tenant) -> None:
        try:
            draft = self.gate.store.draft(tenant.name)
            self.gate.store.discard_draft(tenant.name)
        except StorageError as exc:
            raise MandateOfficeError(f"the records are unreadable: {exc}") from exc
        if draft is not None:
            self.ledger.append("mandate_declined", {"tenant": tenant.name, "mandate_id": draft.mandate_id})

    def withdraw(self, tenant: Tenant) -> str | None:
        """Take the signed mandate out of force. Needs no signature: it only removes authority."""
        try:
            mandate_id = self.gate.store.withdraw(tenant.name)
        except StorageError as exc:
            raise MandateOfficeError(f"the records are unreadable: {exc}") from exc
        if mandate_id is not None:
            self.ledger.append("mandate_withdrawn", {"tenant": tenant.name, "mandate_id": mandate_id})
        return mandate_id

    def assess(self, tenant: Tenant, order: Order) -> dict[str, Any] | None:
        """Would this order pass on the mandate? ``None`` when no mandate is in force."""
        mandate, _ = self.gate.in_force(tenant)
        if mandate is None:
            return None
        try:
            spent = self.gate.book.spent(mandate.mandate_id, excluding=order.digest())
        except SpendError as exc:
            return {"inside": False, "reasons": [str(exc)]}
        reasons = breaches(mandate, order, spent, self.gate.clock())
        return {"inside": not reasons, "reasons": list(reasons)}

    def _terms(self, mandate: Mandate) -> dict[str, Any]:
        return {
            "mandate_id": mandate.mandate_id,
            "budget": format_money(mandate.budget_minor, mandate.currency),
            "max_line_quantity": mandate.max_line_quantity,
            "delivery_address": mandate.delivery_address,
            "expires_at": mandate.expires_at,
        }

    def _boundary_view(self, mandate: Mandate) -> dict[str, Any]:
        try:
            text = boundary_file(self.gate.settings.state_dir, mandate.boundary_sha256).read_text(encoding="utf-8")
        except OSError:
            text = ""
        return {"fingerprint": mandate.boundary_sha256[:12], "rules": describe_boundary(text)}

    def view(self, tenant: Tenant) -> dict[str, Any]:
        """What the payer page shows about this customer's standing permission."""
        gate = self.gate
        draft = gate.store.draft(tenant.name)
        mandate, problem = gate.in_force(tenant)
        result: dict[str, Any] = {"draft": None, "active": None, "problem": problem}
        if draft is not None:
            result["draft"] = {
                **self._terms(draft),
                "statement": b64url_encode(draft.to_bytes()),
                "boundary": self._boundary_view(draft),
            }
        if mandate is not None:
            try:
                entries = gate.book.entries(mandate.mandate_id)
                spent = sum(item["total_minor"] for item in entries)
            except SpendError as exc:
                entries, spent, result["problem"] = [], mandate.budget_minor, str(exc)
            result["active"] = {
                **self._terms(mandate),
                "orders": [
                    {"at": item["at"], "total": format_money(item["total_minor"], mandate.currency)}
                    for item in entries
                ],
                "spent": format_money(spent, mandate.currency),
                "left": format_money(max(0, mandate.budget_minor - spent), mandate.currency),
                "expired": mandate.expired(gate.clock()),
                "boundary": self._boundary_view(mandate),
            }
        return result

    def approve_inside(self, tenant: Tenant) -> list[tuple[Approved, str]]:
        """Ask the gateway to approve every pending order that fits the mandate.

        Returns (approval, order digest) for each one the gateway accepted, so
        the caller can close the route after use.
        """
        if self.gate.in_force(tenant)[0] is None:
            return []
        accepted: list[tuple[Approved, str]] = []
        payable, _ = self.pending(tenant)
        for item in payable:
            proposal, order = item.proposal, item.statement.order
            verdict = self.assess(tenant, order)
            if verdict is None or not verdict["inside"]:
                continue
            if self._still_refused(proposal.sandbox, proposal.chunk_id):
                continue
            try:
                version, policy_hash = self.gateway.approve(
                    proposal.sandbox, proposal.chunk_id, proposal.review_token
                )
            except GatewayError as exc:
                # The customer can still sign this order themselves.
                self._refused[proposal.chunk_id] = self._policy_fingerprint(proposal.sandbox)
                self.ledger.append(
                    "mandate_order_refused",
                    {"tenant": tenant.name, "chunk_id": proposal.chunk_id, "reason": exc.message},
                )
                continue
            self.ledger.append(
                "mandate_order",
                {
                    "tenant": tenant.name,
                    "chunk_id": proposal.chunk_id,
                    "order_digest": order.digest(),
                    "total": format_money(order.total_minor, order.currency),
                },
            )
            accepted.append(
                (Approved(proposal.sandbox, proposal.chunk_id, proposal.rule_name, version, policy_hash), order.digest())
            )
        return accepted
