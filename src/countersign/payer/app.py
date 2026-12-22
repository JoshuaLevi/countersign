"""The customer page: what the owner of a card opens on their own phone.

The secret link identifies the customer; it does not authorize anything on its
own. Opening a route takes a signature from a device that was put on file with
a one-time link and six digits, and the gateway interceptor and the guard check
that signature again.

Every string an agent may have written (the charge's description, its lines,
the note) is delivered as JSON and rendered as plain text by the page.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from countersign.approvals import ApprovalError, ApprovalService, Approved
from countersign.config import Settings, Tenant
from countersign.enrolment import Devices, EnrolmentError, device_kind
from countersign.history import CardHistory, HistoryError
from countersign.httpkit import HttpError, Request, Response, Router, ok
from countersign.links import InviteRefused, LinkError, LinkStore
from countersign.mandate_office import MandateOffice, MandateOfficeError
from countersign.passkeys import PasskeyBinding, binding_for_origin
from countersign.questions import QuestionDesk, QuestionError
from countersign.signing import SCHEME_P256, SCHEME_PASSKEY, Envelope, SignatureError
from countersign.storage import StorageError
from countersign.verdicts import Refused

STATIC_DIR = Path(__file__).resolve().parent / "static"
SCRIPT_TYPE = "text/javascript; charset=utf-8"
STATIC_TYPES = {
    "page.js": SCRIPT_TYPE,
    "history.js": SCRIPT_TYPE,
    "mandate.js": SCRIPT_TYPE,
    "passkey.js": SCRIPT_TYPE,
    "page.css": "text/css; charset=utf-8",
}
TOKEN = r"(?P<token>[A-Za-z0-9_-]{20,100})"
CHUNK_PATTERN = re.compile(r"^[A-Za-z0-9-]{1,64}$")
MAX_LABEL = 60
MAX_REASON = 300
MAX_QUESTION = 300
CARD_UNAVAILABLE = "the charges on this card cannot be read right now; this page keeps trying"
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
CloseRoute = Callable[[Tenant, Approved], object]
Handler = Callable[[Request, Tenant], Response]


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


def _chunk_id(body: Mapping[str, Any]) -> str:
    chunk_id = body.get("chunk_id")
    if not isinstance(chunk_id, str) or not CHUNK_PATTERN.match(chunk_id):
        raise HttpError(422, "invalid_field", "chunk_id is not valid")
    return chunk_id


def _envelope(request: Request) -> Envelope:
    """A signature as the page sends it; the passkey parts decide which kind it is."""
    body = _body(request)
    scheme = SCHEME_PASSKEY if "authenticator_data" in body or "client_data" in body else SCHEME_P256
    try:
        return Envelope.from_dict({**body, "scheme": scheme})
    except SignatureError as exc:
        raise HttpError(422, "invalid_signature", f"not a signed statement: {exc}") from exc


def _passkey_binding(request: Request, part: Any, allowed: tuple[str, ...]) -> PasskeyBinding:
    """Where a new passkey lives. It must be an address the company listed for this page."""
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
            "this page was opened at an address that is not listed for passkeys",
        )
    return binding


def _static(name: str, content_type: str) -> Response:
    return Response(200, (STATIC_DIR / name).read_bytes(), content_type, SECURITY_HEADERS)


def _asset(request: Request) -> Response:
    name = request.params["name"]
    return _static(name, STATIC_TYPES[name])


@dataclass(frozen=True)
class CustomerPage:
    """Everything the page can ask for, for the one customer its link belongs to."""

    settings: Settings
    links: LinkStore
    devices: Devices
    approvals: ApprovalService
    office: MandateOffice
    history: CardHistory
    questions: QuestionDesk
    close_route: CloseRoute

    def _tenant_of(self, request: Request) -> Tenant:
        try:
            name = self.links.tenant_for(request.params["token"])
        except LinkError as exc:
            raise HttpError(503, "links_unavailable", "this page is temporarily unavailable") from exc
        tenant = self.settings.tenant(name) if name else None
        if tenant is None:
            raise HttpError(404, "not_found", "no such resource")
        return tenant

    def _for_customer(self, handler: Handler) -> Callable[[Request], Response]:
        def wrapped(request: Request) -> Response:
            tenant = self._tenant_of(request)
            try:
                return handler(request, tenant)
            except (ApprovalError, MandateOfficeError, EnrolmentError, QuestionError) as exc:
                raise HttpError(409, "not_accepted", str(exc)) from exc
            except StorageError as exc:
                raise HttpError(503, "storage_unavailable", "records are unreadable") from exc
            except (HistoryError, Refused) as exc:
                raise HttpError(503, "card_unavailable", CARD_UNAVAILABLE) from exc

        return wrapped

    def _page(self, _: Request, __: Tenant) -> Response:
        return _static("page.html", "text/html; charset=utf-8")

    def _state(self, _: Request, tenant: Tenant) -> Response:
        payable, unpayable = self.approvals.pending(tenant)
        return ok(
            {
                "company": self.settings.company,
                "customer": {"name": tenant.name, "title": tenant.title},
                "card": self.history.drafts.card(tenant).label,
                "devices": [
                    {"key_id": key.key_id, "label": key.label, "enrolled_at": key.enrolled_at, **device_kind(key)}
                    for key in self.devices.keys.keys(tenant.name)
                ],
                "passkey_origins": list(self.settings.passkey_origins),
                "waiting": [
                    {**item.to_view(), **self.questions.talk(item), "mandate": self.office.about(tenant, item)}
                    for item in payable
                ],
                "blocked": [item.to_view() for item in unpayable],
                "mandate": self.office.view(tenant),
            }
        )

    def _history(self, _: Request, tenant: Tenant) -> Response:
        return ok({"charges": [line.to_view() for line in self.history.lines(tenant)]})

    def _enroll(self, request: Request, tenant: Tenant) -> Response:
        body = _body(request)
        label = _text(body, "label", MAX_LABEL)
        invite, digits, jwk = str(body.get("invite", "")), str(body.get("digits", "")), body.get("jwk")
        if not isinstance(jwk, dict):
            raise HttpError(422, "invalid_field", "jwk must be a public key object")
        # Checked before the invite is used up, so a refused attempt can be repeated.
        binding = None
        if "passkey" in body:
            binding = _passkey_binding(request, body["passkey"], self.settings.passkey_origins)
        self.devices.check(tenant, jwk, binding)
        try:
            self.links.consume_invite(tenant.name, invite, digits)
        except InviteRefused as exc:
            raise HttpError(403, exc.code, str(exc)) from exc
        key = self.devices.enroll(tenant, jwk, label, binding)
        return ok({"key_id": key.key_id, "label": key.label, **device_kind(key)}, status=201)

    def _sign(self, request: Request, tenant: Tenant) -> Response:
        approved = self.approvals.submit(tenant, _envelope(request))
        self.close_route(tenant, approved)
        return ok({"chunk_id": approved.chunk_id, "policy_version": approved.policy_version})

    def _reject(self, request: Request, tenant: Tenant) -> Response:
        body = _body(request)
        chunk_id = _chunk_id(body)
        self.approvals.reject(tenant, chunk_id, _text(body, "reason", MAX_REASON))
        return ok({"chunk_id": chunk_id})

    def _question(self, request: Request, tenant: Tenant) -> Response:
        body = _body(request)
        chunk_id = _chunk_id(body)
        self.questions.ask(tenant, chunk_id, _text(body, "question", MAX_QUESTION))
        return ok({"chunk_id": chunk_id}, status=202)

    def _mandate_sign(self, request: Request, tenant: Tenant) -> Response:
        mandate = self.office.sign(tenant, _envelope(request))
        return ok({"mandate_id": mandate.mandate_id, "expires_at": mandate.expires_at})

    def _mandate_decline(self, _: Request, tenant: Tenant) -> Response:
        self.office.decline(tenant)
        return ok({"declined": True})

    def _mandate_withdraw(self, _: Request, tenant: Tenant) -> Response:
        return ok({"withdrawn": self.office.withdraw(tenant)})

    def router(self) -> Router:
        for_customer = (
            ("GET", "", self._page),
            ("GET", "/state", self._state),
            ("GET", "/history", self._history),
            ("POST", "/enroll", self._enroll),
            ("POST", "/sign", self._sign),
            ("POST", "/reject", self._reject),
            ("POST", "/question", self._question),
            ("POST", "/mandate/sign", self._mandate_sign),
            ("POST", "/mandate/decline", self._mandate_decline),
            ("POST", "/mandate/withdraw", self._mandate_withdraw),
        )
        assets = "|".join(re.escape(name) for name in STATIC_TYPES)
        return Router(
            [
                *((method, f"/c/{TOKEN}{path}", self._for_customer(act)) for method, path, act in for_customer),
                ("GET", rf"/static/(?P<name>{assets})", _asset),
                ("GET", "/health", lambda _: ok({"status": "ok"})),
            ]
        )


def redact(path: str) -> str:
    """Access-log form of a path: the secret page token is never written out."""
    return re.sub(r"^/c/[^/]+", "/c/<token>", path)
