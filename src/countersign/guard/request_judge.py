"""The guard's answer to one request at a service other than Stripe.

What the settings call open passes unchanged. A request that needs a yes passes
once for each signature, and only as the bare address that was signed: no
parameters and no body, because the words that its owner read don't show them.
Everything else that the key could do there does not exist for the agent.
"""

from __future__ import annotations

from dataclasses import dataclass

from countersign.config import Settings, Tenant
from countersign.evidence import Evidence
from countersign.guard.requests import OVERRIDES, Asked, Forward
from countersign.request_decisions import check_unused, check_words
from countersign.request_statements import RequestStatement
from countersign.routes import RouteGrant
from countersign.storage import StorageError, UsedStore
from countersign.verdicts import Refused

OPEN, SIGNED = "open", "signed"


@dataclass(frozen=True)
class RequestGuard:
    settings: Settings
    evidence: Evidence[RequestStatement]
    used: UsedStore

    def judge(self, tenant: Tenant, sandbox: str, asked: Asked) -> Forward:
        """What goes to the service; raises ``Refused`` when nothing does."""
        service = self.settings.service
        if service is None:
            raise Refused("no_service", "these settings name no service")
        for name, _ in asked.headers:
            if name in OVERRIDES:
                raise Refused("header_not_allowed", f"header {name} would make this another request")
        if service.is_open(asked.method, asked.path):
            return Forward(OPEN, {}, f"{tenant.title}: open to the agent")
        says = service.says(asked.method, asked.path)
        if not says:
            raise Refused("not_allowed", f"{asked.method} {asked.path} is not something this agent does here")
        if asked.query:
            raise Refused("query_not_allowed", "a request that needs a yes takes no parameters in the address")
        if asked.body:
            raise Refused("body_not_allowed", "a request that needs a yes has no body: nobody could have read it")
        return self._signed(tenant, sandbox, RouteGrant(service.host, service.port, asked.method, asked.path), says)

    def _signed(self, tenant: Tenant, sandbox: str, route: RouteGrant, says: str) -> Forward:
        yes = self.evidence.signed(tenant, RequestStatement.name_of(tenant.name, route))
        if yes.statement.sandbox != sandbox:
            raise Refused("other_sandbox", "the signature is for a request from another sandbox")
        check_words(self.settings, yes.statement)
        check_unused(self.used, yes.statement)
        try:
            first = self.used.use(yes.statement.to_bytes())
        except StorageError as exc:
            raise Refused("storage_error", f"{exc}; without that record nothing is sent") from exc
        if not first:
            raise Refused("already_used", "this yes was used a moment ago; the next time needs a new one")
        return Forward(SIGNED, {}, f"signed by {yes.device} for {tenant.title}: {says}")
