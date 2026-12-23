"""What the gateway interceptor says about approving a request at a service other than Stripe.

The rule in one sentence: a request that the settings say needs a yes opens only
after its owner signed exactly that request, and it opens once. Everything else
that reaches the service is refused, whoever asks, the operator included.
"""

from __future__ import annotations

from dataclasses import dataclass

from countersign.config import Settings
from countersign.decisions import Grounds, outside_scope, route_request
from countersign.evidence import UNSIGNED, Evidence
from countersign.request_statements import RequestStatement
from countersign.routes import RouteGrant, request_route
from countersign.storage import StorageError, UsedStore
from countersign.verdicts import Decision, Refused, allow, answers


@dataclass(frozen=True)
class RequestAuthority(Grounds):
    """Everything a decision about a request may consult."""

    evidence: Evidence[RequestStatement]
    used: UsedStore


def words_for(settings: Settings, route: RouteGrant) -> str:
    """What this request does, from the settings. Neither the agent nor the signature decides that."""
    return settings.service.says(route.method, route.path) if settings.service else ""


def check_words(settings: Settings, statement: RequestStatement) -> None:
    if statement.says != words_for(settings, statement.route):
        raise Refused("words_changed", "the settings describe this request in other words than the ones that were signed")


def check_unused(used: UsedStore, statement: RequestStatement) -> None:
    try:
        if used.used(statement.to_bytes()):
            raise Refused("already_used", "this yes was used already; the next time needs a new one")
    except StorageError as exc:
        raise Refused("storage_error", f"the record of used signatures is unreadable, refusing: {exc}") from exc


@answers
def decide_request(authority: RequestAuthority, sandbox: str, chunk_id: str, review_token: str) -> Decision:
    """ApproveDraftChunk: may this pending proposal become policy?"""
    settings = authority.settings
    request = route_request(authority, sandbox, chunk_id, review_token, lambda rule: request_route(rule, settings))
    if request is None:
        return outside_scope(settings, "rule")
    title, says = request.tenant.title, words_for(settings, request.route)
    try:
        yes = authority.evidence.signed(request.tenant, RequestStatement.name_of(request.tenant.name, request.route))
    except Refused as refused:
        if refused.code != UNSIGNED:
            raise
        reason = f"{title} has not signed. {says}: this stays closed until they say yes on their own device"
        raise Refused(UNSIGNED, reason) from refused
    if not request.covered_by(yes.statement):
        raise Refused("wrong_proposal", "the signature on file covers a different proposal than this one")
    check_words(settings, yes.statement)
    check_unused(authority.used, yes.statement)
    return allow("signed", f"signed by {yes.device} for {title}: {says}")
