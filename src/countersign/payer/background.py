"""What the customer page does on its own, next to answering requests.

It closes every route after one use, uses standing permissions so that small
charges need no question, and at start-up closes routes that an earlier run
left open.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from countersign.approvals import ApprovalError, Approved
from countersign.boundary import RULES
from countersign.config import Settings, Tenant
from countersign.mandate_decisions import Policies
from countersign.routes import NotSignable, charge_route

CLERK_SECONDS = 2.0

Report = Callable[[str], None]
Close = Callable[[Tenant, Approved], object]


class Routes(Protocol):
    def close_route(self, tenant: Tenant, approved: Approved) -> str: ...


class Permissions(Protocol):
    def approve_inside(self, tenant: Tenant) -> tuple[Approved, ...]: ...


@dataclass(frozen=True)
class RouteCloser:
    """Closes a route in its own thread: after its one use, or when its time is up."""

    service: Routes
    report: Report
    look_again: Callable[[], None]  # what the page knows about the card is out of date now

    def __call__(self, tenant: Tenant, approved: Approved) -> threading.Thread:
        thread = threading.Thread(target=self._close, args=(tenant, approved), daemon=True)
        thread.start()
        return thread

    def _close(self, tenant: Tenant, approved: Approved) -> None:
        try:
            outcome = self.service.close_route(tenant, approved)
        except ApprovalError as exc:
            self.report(f"route for {approved.payment_id} is STILL OPEN: {exc}")
        else:
            self.look_again()
            self.report(f"route for {approved.payment_id} closed ({outcome})")


@dataclass(frozen=True)
class Clerk:
    """Asks the gateway to approve the waiting charges that fit a standing permission."""

    office: Permissions
    tenants: Sequence[Tenant]
    close: Close
    report: Report
    _trouble: dict[str, str] = field(default_factory=dict)

    def round(self) -> None:
        for tenant in self.tenants:
            trouble = ""
            try:
                for approved in self.office.approve_inside(tenant):
                    self.report(f"{approved.payment_id} approved inside the standing permission of {tenant.title}")
                    self.close(tenant, approved)
            except Exception as exc:  # noqa: BLE001 - one customer's trouble must not stop the others
                trouble = str(exc)
            if trouble != self._trouble.get(tenant.name, ""):
                self.report(f"clerk: {tenant.name}: {trouble or 'works again'}")
                self._trouble[tenant.name] = trouble

    def run(self, stop: threading.Event, seconds: float = CLERK_SECONDS) -> None:
        while not stop.wait(seconds):
            self.round()


def leftover_routes(
    settings: Settings, policies: Policies, sandboxes: Sequence[str]
) -> tuple[Approved, ...]:
    """Charge routes that are open now, for example because this page was stopped half-way."""
    found: list[Approved] = []
    for sandbox in sandboxes:
        for name, rule in (policies.effective_policy(sandbox).get(RULES) or {}).items():
            try:
                route = charge_route(rule, settings.processor, settings.agent_binaries)
            except NotSignable:
                continue
            found.append(Approved(sandbox, "", name, 0, "", route.payment_id))
    return tuple(found)
