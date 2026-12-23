"""The customer page: what the owner of a card opens on their own phone.

They see each bill as Stripe has it, say yes or no to it, ask the agent about
it, and sign or withdraw a standing permission for small ones.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from countersign.approvals import ApprovalService
from countersign.config import Tenant
from countersign.history import CardHistory, HistoryError
from countersign.httpkit import HttpError, Request, Response, ok
from countersign.mandate_office import MandateOffice, MandateOfficeError
from countersign.payer.person_page import (
    SCRIPT_TYPE,
    STYLE_TYPE,
    Act,
    Handler,
    PersonPage,
    body_of,
    chunk_of,
    envelope_of,
    redact,
    text_field,
)
from countersign.questions import QuestionDesk, QuestionError
from countersign.verdicts import Refused

__all__ = ["CustomerPage", "redact"]

MAX_QUESTION = 300
CARD_UNAVAILABLE = "the charges on this card cannot be read right now; this page keeps trying"


@dataclass(frozen=True)
class CustomerPage(PersonPage):
    """Everything the page can ask for, for the one customer its link belongs to."""

    approvals: ApprovalService
    office: MandateOffice
    history: CardHistory
    questions: QuestionDesk

    html = "page.html"
    assets: ClassVar[Mapping[str, str]] = {
        "page.css": STYLE_TYPE,
        "passkey.js": SCRIPT_TYPE,
        "shared.js": SCRIPT_TYPE,
        "mandate.js": SCRIPT_TYPE,
        "history.js": SCRIPT_TYPE,
        "page.js": SCRIPT_TYPE,
    }
    refusals = (*PersonPage.refusals, MandateOfficeError, QuestionError)

    def _for_person(self, handler: Handler) -> Callable[[Request], Response]:
        def readable(request: Request, tenant: Tenant) -> Response:
            try:
                return handler(request, tenant)
            except (HistoryError, Refused) as exc:
                raise HttpError(503, "card_unavailable", CARD_UNAVAILABLE) from exc

        return super()._for_person(readable)

    def view(self, tenant: Tenant) -> dict[str, Any]:
        payable, unpayable = self.approvals.pending(tenant)
        return {
            **super().view(tenant),
            "card": self.history.drafts.card(tenant).label,
            "waiting": [
                {**item.to_view(), **self.questions.talk(item), "mandate": self.office.about(tenant, item)}
                for item in payable
            ],
            "blocked": [item.to_view() for item in unpayable],
            "mandate": self.office.view(tenant),
        }

    def _history(self, _: Request, tenant: Tenant) -> Response:
        return ok({"charges": [line.to_view() for line in self.history.lines(tenant)]})

    def _question(self, request: Request, tenant: Tenant) -> Response:
        body = body_of(request)
        chunk_id = chunk_of(body)
        self.questions.ask(tenant, chunk_id, text_field(body, "question", MAX_QUESTION))
        return ok({"chunk_id": chunk_id}, status=202)

    def _mandate_sign(self, request: Request, tenant: Tenant) -> Response:
        mandate = self.office.sign(tenant, envelope_of(request))
        return ok({"mandate_id": mandate.mandate_id, "expires_at": mandate.expires_at})

    def _mandate_decline(self, _: Request, tenant: Tenant) -> Response:
        self.office.decline(tenant)
        return ok({"declined": True})

    def _mandate_withdraw(self, _: Request, tenant: Tenant) -> Response:
        return ok({"withdrawn": self.office.withdraw(tenant)})

    def acts(self) -> tuple[Act, ...]:
        return (
            *super().acts(),
            ("GET", "/history", self._history),
            ("POST", "/question", self._question),
            ("POST", "/mandate/sign", self._mandate_sign),
            ("POST", "/mandate/decline", self._mandate_decline),
            ("POST", "/mandate/withdraw", self._mandate_withdraw),
        )
