"""Maps one gateway evaluation to a decision.

Kept free of gRPC so it can be tested with plain dictionaries.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from countersign.decisions import Authority, Decision, decide_approval, decide_approve_all
from countersign.policy_decisions import (
    decide_draft_edit,
    decide_policy_change,
    decide_profile_change,
    decide_provider_attach,
    decide_sandbox_create,
)
from countersign.routes import normalise

SERVICE = "openshell.v1.OpenShell"
PHASE_VALIDATE = "validate"
PHASE_POST_COMMIT = "post_commit"


@dataclass(frozen=True)
class Binding:
    binding_id: str
    method: str
    phases: tuple[str, ...]
    failure_policy: str

    @property
    def rpc(self) -> str:
        return f"{SERVICE}/{self.method}"


# Every gateway call that can add network access to a sandbox is validated and
# fails closed. Proposal submissions are only observed, for the evidence log.
BINDINGS: tuple[Binding, ...] = (
    Binding("approve-draft-chunk", "ApproveDraftChunk", (PHASE_VALIDATE,), "fail_closed"),
    Binding("approve-all-draft-chunks", "ApproveAllDraftChunks", (PHASE_VALIDATE,), "fail_closed"),
    Binding("edit-draft-chunk", "EditDraftChunk", (PHASE_VALIDATE,), "fail_closed"),
    Binding("update-config", "UpdateConfig", (PHASE_VALIDATE,), "fail_closed"),
    Binding("import-provider-profiles", "ImportProviderProfiles", (PHASE_VALIDATE,), "fail_closed"),
    Binding("update-provider-profiles", "UpdateProviderProfiles", (PHASE_VALIDATE,), "fail_closed"),
    Binding("create-sandbox", "CreateSandbox", (PHASE_VALIDATE,), "fail_closed"),
    Binding("attach-sandbox-provider", "AttachSandboxProvider", (PHASE_VALIDATE,), "fail_closed"),
    Binding("submit-policy-analysis", "SubmitPolicyAnalysis", (PHASE_POST_COMMIT,), "fail_open"),
)


def _text(operation: Mapping[str, Any], name: str) -> str:
    value = operation.get(name)
    return value if isinstance(value, str) else ""


def _approvals(operation: Mapping[str, Any]) -> list[tuple[str, str]]:
    items = operation.get("approvals") or []
    return [
        (_text(item, "chunk_id"), _text(item, "review_token"))
        for item in items
        if isinstance(item, Mapping)
    ]


def evaluate(
    authority: Authority,
    method: str,
    phase: str,
    payload: Mapping[str, Any],
    principal: Mapping[str, Any],
) -> Decision:
    """Decide one evaluation; anything unexpected in a validate phase is refused."""
    if phase != PHASE_VALIDATE:
        return Decision(True, "observed", f"{method} observed after commit")
    operation = normalise(payload)
    sandbox = _text(operation, "sandbox")
    if method == "ApproveDraftChunk":
        return decide_approval(
            authority, sandbox, _text(operation, "chunk_id"), _text(operation, "review_token")
        )
    if method == "ApproveAllDraftChunks":
        return decide_approve_all(authority, sandbox, _approvals(operation))
    if method == "EditDraftChunk":
        return decide_draft_edit(authority, sandbox, operation.get("proposed_rule"))
    if method == "UpdateConfig":
        return decide_policy_change(authority, operation, principal)
    if method in ("ImportProviderProfiles", "UpdateProviderProfiles"):
        return decide_profile_change(authority, operation)
    if method == "CreateSandbox":
        return decide_sandbox_create(authority, operation)
    if method == "AttachSandboxProvider":
        return decide_provider_attach(authority, sandbox, _text(operation, "provider"))
    return Decision(False, "unexpected_method", f"{method} is not handled; refusing")
