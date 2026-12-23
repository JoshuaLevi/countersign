"""The page for every other request that needs somebody's yes: what it does, who asks, yes or no.

What a request does is said in the words of the settings, and those words are
part of what gets signed. The agent's own note stands under it, as a claim.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from countersign.config import Tenant
from countersign.payer.person_page import SCRIPT_TYPE, STYLE_TYPE, PersonPage
from countersign.request_approvals import RequestApprovals


@dataclass(frozen=True)
class RequestPage(PersonPage):
    """Everything the page can ask for, for the one person its link belongs to."""

    approvals: RequestApprovals

    html = "request.html"
    assets: ClassVar[Mapping[str, str]] = {
        "page.css": STYLE_TYPE,
        "passkey.js": SCRIPT_TYPE,
        "shared.js": SCRIPT_TYPE,
        "request.js": SCRIPT_TYPE,
    }

    def view(self, tenant: Tenant) -> dict[str, Any]:
        signable, others = self.approvals.pending(tenant)
        return {
            **super().view(tenant),
            "service": self.settings.place,
            "waiting": [item.to_view() for item in signable],
            "blocked": [item.to_view() for item in others],
        }
