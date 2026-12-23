"""The statement that somebody signs for one request at a service other than Stripe.

It holds the words they read, the exact address behind those words, and which
OpenShell proposal it answers. The words come from the settings, never from the
agent, and the gateway and the guard make them again before they believe them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from countersign.canonical import canonical_json, digest_of
from countersign.config import Tenant
from countersign.moments import format_time, parse_time
from countersign.routes import RouteGrant
from countersign.statements import (
    TEXT_FIELDS,
    StatementError,
    check_times,
    checked_document,
    route_from_dict,
)

STATEMENT_TYPE = "countersign.request-authorization"
STATEMENT_VERSION = 1
_TEXTS = (*TEXT_FIELDS, "says")


@dataclass(frozen=True)
class RequestStatement:
    tenant: str
    sandbox: str
    chunk_id: str
    review_token: str
    route: RouteGrant
    says: str
    issued_at: str
    expires_at: str

    def __post_init__(self) -> None:
        check_times(self.issued_at, self.expires_at)

    @staticmethod
    def name_of(tenant: str, route: RouteGrant) -> str:
        """One name for one exact request of one person's agent. Two people can be asked the same thing."""
        return f"req_{digest_of({'tenant': tenant, 'route': route.to_dict()})}"

    @property
    def about(self) -> str:
        """What the signature is filed under."""
        return self.name_of(self.tenant, self.route)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": STATEMENT_TYPE,
            "version": STATEMENT_VERSION,
            **{name: getattr(self, name) for name in _TEXTS},
            "route": self.route.to_dict(),
        }

    def to_bytes(self) -> bytes:
        """The exact bytes that are signed."""
        return canonical_json(self.to_dict())

    def expired(self, now: datetime) -> bool:
        return now > parse_time(self.expires_at)

    @staticmethod
    def from_bytes(data: bytes) -> RequestStatement:
        doc = checked_document(data, STATEMENT_TYPE, STATEMENT_VERSION, _TEXTS, ("route",))
        return RequestStatement(route=route_from_dict(doc["route"]), **{name: doc[name] for name in _TEXTS})


def build_request_statement(
    *,
    tenant: Tenant,
    sandbox: str,
    chunk_id: str,
    review_token: str,
    route: RouteGrant,
    says: str,
    now: datetime,
    ttl_seconds: int,
) -> RequestStatement:
    """Assemble the statement for one pending proposal."""
    if not says:
        raise StatementError("there are no words for this request, so nobody can say yes to it")
    return RequestStatement(
        tenant=tenant.name,
        sandbox=sandbox,
        chunk_id=chunk_id,
        review_token=review_token,
        route=route,
        says=says,
        issued_at=format_time(now),
        expires_at=format_time(now + timedelta(seconds=ttl_seconds)),
    )
