"""Maps one gateway evaluation to a decision.

Kept free of gRPC so it can be tested with plain dictionaries. The payload is
handed on as the gateway sent it: names somebody chose are never rewritten here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from countersign.decisions import Authority, Grounds, decide_approval, decide_approve_all
from countersign.policy_decisions import (
    decide_draft_edit,
    decide_policy_change,
    decide_profile_change,
    decide_provider_attach,
    decide_provider_secrets,
    decide_provider_update,
    decide_sandbox_create,
)
from countersign.reach import own_fields
from countersign.request_decisions import RequestAuthority, decide_request
from countersign.verdicts import Decision, allow, deny

SERVICE = "openshell.v1.OpenShell"
PHASE_VALIDATE = "validate"
PHASE_POST_COMMIT = "post_commit"
FAIL_CLOSED = "fail_closed"
FAIL_OPEN = "fail_open"

Decide = Callable[[Grounds, Mapping[str, Any]], Decision]


@dataclass(frozen=True)
class Binding:
    binding_id: str
    method: str
    phases: tuple[str, ...] = (PHASE_VALIDATE,)
    failure_policy: str = FAIL_CLOSED

    @property
    def rpc(self) -> str:
        return f"{SERVICE}/{self.method}"


def _text(message: Any, name: str) -> str:
    value = own_fields(message).get(name)
    return value if isinstance(value, str) else ""


def _decide(authority: Grounds, sandbox: str, chunk_id: str, token: str) -> Decision:
    """A charge at Stripe and a request at another service each have their own rule. Nothing else has one."""
    if isinstance(authority, RequestAuthority):
        return decide_request(authority, sandbox, chunk_id, token)
    if isinstance(authority, Authority):
        return decide_approval(authority, sandbox, chunk_id, token)
    return deny("unexpected_authority", "nobody can decide about this; refusing")


def _approve(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    sandbox, chunk_id, token = (_text(payload, n) for n in ("sandbox", "chunk_id", "review_token"))
    return _decide(authority, sandbox, chunk_id, token)


def _approve_all(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    items = own_fields(payload).get("approvals")
    approvals = [(_text(item, "chunk_id"), _text(item, "review_token")) for item in items or []]
    return decide_approve_all(authority, _text(payload, "sandbox"), approvals, _decide)


def _edit(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    return decide_draft_edit(authority, own_fields(payload).get("proposed_rule"))


def _attach(authority: Grounds, payload: Mapping[str, Any]) -> Decision:
    return decide_provider_attach(authority, _text(payload, "sandbox"), _text(payload, "provider"))


# Every gateway call that could reach a customer's card is judged before it takes effect,
# and refused when this service is down.
_CHECKS: Mapping[str, tuple[str, Decide]] = {
    "ApproveDraftChunk": ("approve-draft-chunk", _approve),
    "ApproveAllDraftChunks": ("approve-all-draft-chunks", _approve_all),
    "EditDraftChunk": ("edit-draft-chunk", _edit),
    "UpdateConfig": ("update-config", decide_policy_change),
    "ImportProviderProfiles": ("import-provider-profiles", decide_profile_change),
    "UpdateProviderProfiles": ("update-provider-profiles", decide_profile_change),
    "UpdateProvider": ("update-provider", decide_provider_update),
    "ConfigureProviderRefresh": ("configure-provider-refresh", decide_provider_secrets),
    "RotateProviderCredential": ("rotate-provider-credential", decide_provider_secrets),
    "CreateSandbox": ("create-sandbox", decide_sandbox_create),
    "AttachSandboxProvider": ("attach-sandbox-provider", _attach),
}
# Proposals an agent submits are only observed, for the evidence log.
_OBSERVED = Binding("submit-policy-analysis", "SubmitPolicyAnalysis", (PHASE_POST_COMMIT,), FAIL_OPEN)
BINDINGS: tuple[Binding, ...] = (
    *(Binding(binding_id, method) for method, (binding_id, _) in _CHECKS.items()),
    _OBSERVED,
)


def evaluate(authority: Grounds, method: str, phase: str, payload: Mapping[str, Any]) -> Decision:
    """Decide one evaluation; anything unexpected is refused."""
    if phase == PHASE_POST_COMMIT:
        return allow("observed", f"{method} observed after commit")
    if phase != PHASE_VALIDATE:
        return deny("unexpected_phase", f"phase {phase!r} is not handled; refusing")
    if method not in _CHECKS:
        return deny("unexpected_method", f"{method} is not handled; refusing")
    return _CHECKS[method][1](authority, payload)
