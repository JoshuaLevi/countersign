"""The payer page: what the customer opens on their own phone.

The secret link identifies the customer; it does not authorize anything on its
own. Opening a route takes a signature from a device key that was enrolled with
a one-time invite, and the gateway interceptor checks that signature again.

Every string that originates from the agent (delivery address, reference, the
agent's note) is delivered as JSON and rendered as plain text by the page.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from countersign.approvals import ApprovalError, ApprovalService, Approved, device_kind
from countersign.config import Settings, Tenant
from countersign.httpkit import HttpError, Request, Response, Router, ok
from countersign.links import LinkError, LinkStore
from countersign.mandate_office import MandateOffice, MandateOfficeError
from countersign.passkeys import PasskeyBinding, binding_for_origin
from countersign.signing import SCHEME_P256, SCHEME_PASSKEY, Envelope, SignatureError
from countersign.statements import OrderStatement, StatementError
from countersign.storage import PayerKeyStore, StorageError

STATIC_DIR = Path(__file__).resolve().parent / "static"
SCRIPT_TYPE = "text/javascript; charset=utf-8"
STATIC_TYPES = {
    "page.js": SCRIPT_TYPE,
    "mandate.js": SCRIPT_TYPE,
    "passkey.js": SCRIPT_TYPE,
    "page.css": "text/css; charset=utf-8",
}
TOKEN = r"(?P<token>[A-Za-z0-9_-]{20,100})"
CHUNK_PATTERN = re.compile(r"^[A-Za-z0-9-]{1,64}$")
MAX_LABEL = 60
MAX_REASON = 300
SECURITY_HEADERS = (
    (
        "Content-Security-Policy",
        (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)

# Called after a successful signature to close the route once it has been used.
RouteCloser = Callable[[Tenant, Approved, str], None]


def _text(body: Mapping[str, Any], name: str, limit: int) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise HttpError(422, "invalid_field", f"{name} must be 1 to {limit} characters of text")
    if any(ord(char) < 32 for char in value):
        raise HttpError(422, "invalid_field", f"{name} must not contain control characters")
    return value.strip()


def _body(request: Request) -> Mapping[str, Any]:
    body = request.json()
    if not isinstance(body, dict):
        raise HttpError(422, "invalid_body", "request body must be a JSON object")
    return body


def _envelope(body: Mapping[str, Any]) -> Envelope:
    """A signature as the page sends it; the passkey parts decide which kind it is."""
    scheme = SCHEME_PASSKEY if "authenticator_data" in body or "client_data" in body else SCHEME_P256
    return Envelope.from_dict({**body, "scheme": scheme})


def _passkey_binding(request: Request, part: Any, allowed: tuple[str, ...]) -> PasskeyBinding:
    """Where a new passkey lives. It must be an address the shop listed for this page."""
    if not isinstance(part, dict):
        raise HttpError(422, "invalid_field", "passkey must be an object")
    try:
        binding = binding_for_origin(part.get("origin"), credential_id=part.get("credential_id"))
    except SignatureError as exc:
        raise HttpError(422, "invalid_field", f"passkey: {exc}") from exc
    # The browser states the page's address itself; a page cannot forge that header.
    reported = request.headers.get("origin", binding.origin)
    if binding.origin not in allowed or reported != binding.origin:
        raise HttpError(
            403,
            "origin_not_listed",
            "this page was opened at an address the shop has not listed for passkeys",
        )
    return binding


def _static(name: str, content_type: str) -> Response:
    return Response(200, (STATIC_DIR / name).read_bytes(), content_type, SECURITY_HEADERS)


def build_router(
    *,
    service: ApprovalService,
    settings: Settings,
    links: LinkStore,
    keys: PayerKeyStore,
    close_route: RouteCloser,
    office: MandateOffice | None = None,
) -> Router:
    def tenant_of(request: Request) -> Tenant:
        try:
            name = links.tenant_for(request.params["token"])
        except LinkError as exc:
            raise HttpError(503, "links_unavailable", "this page is temporarily unavailable") from exc
        tenant = settings.tenant(name) if name else None
        if tenant is None:
            raise HttpError(404, "not_found", "no such resource")
        return tenant

    def guarded(handler: Callable[[Request, Tenant], Response]) -> Callable[[Request], Response]:
        def wrapped(request: Request) -> Response:
            tenant = tenant_of(request)
            try:
                return handler(request, tenant)
            except (ApprovalError, MandateOfficeError) as exc:
                raise HttpError(409, "not_accepted", str(exc)) from exc
            except StorageError as exc:
                raise HttpError(503, "storage_unavailable", "records are unreadable") from exc

        return wrapped

    def page(_: Request, __: Tenant) -> Response:
        return _static("page.html", "text/html; charset=utf-8")

    def asset(request: Request) -> Response:
        name = request.params["name"]
        return _static(name, STATIC_TYPES[name])

    def state(_: Request, tenant: Tenant) -> Response:
        payable, unpayable = service.pending(tenant)
        devices = [
            {
                "key_id": key.key_id,
                "label": key.label,
                "enrolled_at": key.enrolled_at,
                **device_kind(key),
            }
            for key in keys.keys(tenant.name)
        ]
        return ok(
            {
                "shop": settings.shop,
                "customer": {"name": tenant.name, "title": tenant.title},
                "devices": devices,
                "passkey_origins": list(settings.passkey_origins),
                "orders": [
                    {**item.to_view(), "mandate": office.assess(tenant, item.statement.order) if office else None}
                    for item in payable
                ],
                "blocked": [item.to_view() for item in unpayable],
                "mandate": office.view(tenant) if office else None,
            }
        )

    def the_office() -> MandateOffice:
        if office is None:
            raise HttpError(404, "not_found", "no such resource")
        return office

    def mandate_sign(request: Request, tenant: Tenant) -> Response:
        try:
            envelope = _envelope(_body(request))
        except SignatureError as exc:
            raise HttpError(422, "invalid_signature", f"not a signed statement: {exc}") from exc
        mandate = the_office().sign(tenant, envelope)
        return ok({"mandate_id": mandate.mandate_id, "expires_at": mandate.expires_at})

    def mandate_decline(_: Request, tenant: Tenant) -> Response:
        the_office().decline(tenant)
        return ok({"declined": True})

    def mandate_withdraw(_: Request, tenant: Tenant) -> Response:
        return ok({"withdrawn": the_office().withdraw(tenant)})

    def enroll(request: Request, tenant: Tenant) -> Response:
        body = _body(request)
        label = _text(body, "label", MAX_LABEL)
        invite = body.get("invite")
        jwk = body.get("jwk")
        if not isinstance(jwk, dict):
            raise HttpError(422, "invalid_field", "jwk must be a public key object")
        # Checked before the invite is used up, so a refused attempt can be repeated.
        binding = None
        if "passkey" in body:
            binding = _passkey_binding(request, body["passkey"], settings.passkey_origins)
        service.check_enrollable(tenant, jwk, binding)
        if not isinstance(invite, str) or not links.consume_invite(tenant.name, invite):
            raise HttpError(403, "invite_required", "this set-up link was already used or is not valid")
        key = service.enroll(tenant, jwk, label, binding)
        return ok({"key_id": key.key_id, "label": key.label, **device_kind(key)}, status=201)

    def sign(request: Request, tenant: Tenant) -> Response:
        try:
            envelope = _envelope(_body(request))
            statement = OrderStatement.from_bytes(envelope.statement)
        except (SignatureError, StatementError) as exc:
            raise HttpError(422, "invalid_signature", f"not a signed order statement: {exc}") from exc
        approved = service.submit(tenant, envelope)
        close_route(tenant, approved, statement.route.order_digest)
        return ok({"chunk_id": approved.chunk_id, "policy_version": approved.policy_version})

    def reject(request: Request, tenant: Tenant) -> Response:
        body = _body(request)
        chunk_id = body.get("chunk_id")
        if not isinstance(chunk_id, str) or not CHUNK_PATTERN.match(chunk_id):
            raise HttpError(422, "invalid_field", "chunk_id is not valid")
        service.reject(tenant, chunk_id, _text(body, "reason", MAX_REASON))
        return ok({"chunk_id": chunk_id})

    return Router(
        [
            ("GET", f"/c/{TOKEN}", guarded(page)),
            ("GET", f"/c/{TOKEN}/state", guarded(state)),
            ("POST", f"/c/{TOKEN}/enroll", guarded(enroll)),
            ("POST", f"/c/{TOKEN}/sign", guarded(sign)),
            ("POST", f"/c/{TOKEN}/reject", guarded(reject)),
            ("POST", f"/c/{TOKEN}/mandate/sign", guarded(mandate_sign)),
            ("POST", f"/c/{TOKEN}/mandate/decline", guarded(mandate_decline)),
            ("POST", f"/c/{TOKEN}/mandate/withdraw", guarded(mandate_withdraw)),
            ("GET", r"/static/(?P<name>page\.js|mandate\.js|passkey\.js|page\.css)", asset),
            ("GET", "/health", lambda _: ok({"status": "ok"})),
        ]
    )


def redact(path: str) -> str:
    """Access-log form of a path: the secret page token is never written out."""
    return re.sub(r"^/c/[^/]+", "/c/<token>", path)
