"""The statement a customer signs.

One statement binds, in a single canonical document: the customer (tenant and
sandbox), the exact OpenShell proposal (chunk id and the gateway's review
token), the one route that proposal opens, and the full charge behind that
route. The route names the payment, so the three cannot be mixed and matched.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from countersign.canonical import NonCanonicalError, canonical_json, parse_canonical
from countersign.charges import Charge, ChargeError
from countersign.config import Tenant
from countersign.moments import MomentError, format_time, parse_time
from countersign.routes import RouteGrant, confirm_path

STATEMENT_TYPE = "countersign.charge-authorization"
STATEMENT_VERSION = 1
TEXT_FIELDS = ("tenant", "sandbox", "chunk_id", "review_token", "issued_at", "expires_at")
_ROUTE_FIELDS = ("host", "port", "method", "path")


class StatementError(ValueError):
    """The statement is malformed or internally inconsistent."""


@dataclass(frozen=True)
class ChargeStatement:
    tenant: str
    sandbox: str
    chunk_id: str
    review_token: str
    route: RouteGrant
    charge: Charge
    issued_at: str
    expires_at: str

    def __post_init__(self) -> None:
        if self.route.path != confirm_path(self.charge.payment_id):
            raise StatementError("the route does not match the charge shown in the statement")
        check_times(self.issued_at, self.expires_at)

    @property
    def about(self) -> str:
        """What the signature is filed under."""
        return self.charge.payment_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": STATEMENT_TYPE,
            "version": STATEMENT_VERSION,
            **{name: getattr(self, name) for name in TEXT_FIELDS},
            "route": self.route.to_dict(),
            "charge": self.charge.to_dict(),
        }

    def to_bytes(self) -> bytes:
        """The exact bytes the customer signs."""
        return canonical_json(self.to_dict())

    def expired(self, now: datetime) -> bool:
        return now > parse_time(self.expires_at)

    @staticmethod
    def from_bytes(data: bytes) -> ChargeStatement:
        doc = checked_document(data, STATEMENT_TYPE, STATEMENT_VERSION, TEXT_FIELDS, ("route", "charge"))
        try:
            charge = Charge.from_dict(doc["charge"])
        except ChargeError as exc:
            raise StatementError(f"charge: {exc}") from exc
        texts = {name: doc[name] for name in TEXT_FIELDS}
        return ChargeStatement(route=route_from_dict(doc["route"]), charge=charge, **texts)


def check_times(*texts: str) -> None:
    try:
        for text in texts:
            parse_time(text)
    except MomentError as exc:
        raise StatementError(str(exc)) from exc


def checked_document(
    data: bytes, kind: str, version: int, texts: Sequence[str], parts: Sequence[str]
) -> dict[str, Any]:
    """A signed document with exactly these fields, in the one spelling that counts."""
    try:
        doc = parse_canonical(data)
    except NonCanonicalError as exc:
        raise StatementError(str(exc)) from exc
    fields = ("type", "version", *texts, *parts)
    if not isinstance(doc, dict) or set(doc) != set(fields):
        raise StatementError(f"statement must have exactly the fields {fields}")
    if doc["type"] != kind or doc["version"] != version:
        raise StatementError("unsupported statement type or version")
    if not all(isinstance(doc[name], str) and doc[name] for name in texts):
        raise StatementError("statement text fields must be non-empty strings")
    return doc


def route_from_dict(doc: Any) -> RouteGrant:
    if not isinstance(doc, dict) or set(doc) != set(_ROUTE_FIELDS):
        raise StatementError(f"route must have exactly {_ROUTE_FIELDS}")
    port = doc["port"]
    if isinstance(port, bool) or not isinstance(port, int):
        raise StatementError("route.port must be an integer")
    if not all(isinstance(doc[name], str) for name in ("host", "method", "path")):
        raise StatementError("route host, method and path must be strings")
    return RouteGrant(doc["host"], port, doc["method"], doc["path"])


def build_statement(
    *,
    tenant: Tenant,
    sandbox: str,
    chunk_id: str,
    review_token: str,
    route: RouteGrant,
    charge: Charge,
    now: datetime,
    ttl_seconds: int,
) -> ChargeStatement:
    """Assemble the statement for one pending proposal."""
    return ChargeStatement(
        tenant=tenant.name,
        sandbox=sandbox,
        chunk_id=chunk_id,
        review_token=review_token,
        route=route,
        charge=charge,
        issued_at=format_time(now),
        expires_at=format_time(now + timedelta(seconds=ttl_seconds)),
    )
