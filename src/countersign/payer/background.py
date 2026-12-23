"""What the customer page does on its own, next to answering requests.

It closes every route after one use, uses standing permissions so that small
charges need no question, and closes routes that nobody looks after any more.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from countersign.approvals import ApprovalError, Approved
from countersign.boundary import RULES, BoundaryError
from countersign.config import Settings, Tenant
from countersign.mandate_decisions import Policies
from countersign.request_statements import RequestStatement
from countersign.routes import NotSignable, charge_route, request_route
from countersign.scope import ScopeError

CLERK_SECONDS = 2.0
CARETAKER_SECONDS = 60.0

Report = Callable[[str], None]
Close = Callable[[Tenant, Approved], object]


class Routes(Protocol):
    def close_route(self, tenant: Tenant, approved: Approved) -> str: ...


class Permissions(Protocol):
    def approve_inside(self, tenant: Tenant) -> tuple[Approved, ...]: ...


@dataclass(frozen=True)
class Troubles:
    """Says a problem once, and once more when it is over."""

    report: Report
    whose: str
    _now: dict[str, str] = field(default_factory=dict)

    def note(self, name: str, trouble: str) -> None:
        if trouble != self._now.get(name, ""):
            self.report(f"{self.whose}: {name}: {trouble or 'works again'}")
            self._now[name] = trouble


@dataclass(frozen=True)
class RouteCloser:
    """Closes a route in its own thread: after its one use, or when its time is up."""

    service: Routes
    report: Report
    look_again: Callable[[], None]  # what the page knows about the card is out of date now
    _busy: set[tuple[str, str]] = field(default_factory=set)

    def __call__(self, tenant: Tenant, approved: Approved) -> threading.Thread:
        self._busy.add(_place(approved))
        thread = threading.Thread(target=self._close, args=(tenant, approved), daemon=True)
        thread.start()
        return thread

    def looks_after(self, approved: Approved) -> bool:
        return _place(approved) in self._busy

    def _close(self, tenant: Tenant, approved: Approved) -> None:
        try:
            outcome = self.service.close_route(tenant, approved)
        except ApprovalError as exc:
            self.report(f"route for {approved.about} is STILL OPEN: {exc}")
        else:
            self.look_again()
            self.report(f"route for {approved.about} closed ({outcome})")
        finally:
            self._busy.discard(_place(approved))


def _place(approved: Approved) -> tuple[str, str]:
    return approved.sandbox, approved.rule_name


@dataclass
class Caretaker:
    """Finds routes that nobody closes, and has them closed.

    An earlier page stopped half-way, closing failed, or somebody signed from the command line. After
    the first round a route is only taken over when it was there a round ago too: until then,
    whoever opened it may still be busy with it.
    """

    open_routes: Callable[[Tenant], tuple[Approved, ...]]
    tenants: Sequence[Tenant]
    close: RouteCloser
    report: Report
    _seen: frozenset[tuple[str, str]] | None = None

    def __post_init__(self) -> None:
        self._troubles = Troubles(self.report, "open routes")

    def round(self) -> tuple[threading.Thread, ...]:
        before = self._seen
        seen: set[tuple[str, str]] = set()
        closing: list[threading.Thread] = []
        for tenant in self.tenants:
            trouble = ""
            try:
                for approved in self.open_routes(tenant):
                    seen.add(_place(approved))
                    known = before is None or _place(approved) in before
                    if known and not self.close.looks_after(approved):
                        closing.append(self.close(tenant, approved))
            except (ScopeError, BoundaryError) as exc:
                trouble = str(exc)
            self._troubles.note(tenant.name, trouble)
        self._seen = frozenset(seen)
        return tuple(closing)

    def run(self, stop: threading.Event, seconds: float = CARETAKER_SECONDS) -> None:
        while not stop.wait(seconds):
            self.round()


@dataclass
class Clerk:
    """Asks the gateway to approve the waiting charges that fit a standing permission."""

    office: Permissions
    tenants: Sequence[Tenant]
    close: Close
    report: Report

    def __post_init__(self) -> None:
        self._troubles = Troubles(self.report, "clerk")

    def round(self) -> None:
        for tenant in self.tenants:
            trouble = ""
            try:
                for approved in self.office.approve_inside(tenant):
                    self.report(f"{approved.about} approved inside the standing permission of {tenant.title}")
                    self.close(tenant, approved)
            except Exception as exc:  # noqa: BLE001 - one customer's trouble must not stop the others
                trouble = str(exc)
            self._troubles.note(tenant.name, trouble)

    def run(self, stop: threading.Event, seconds: float = CLERK_SECONDS) -> None:
        while not stop.wait(seconds):
            self.round()


def _opened_by(rule: Any, settings: Settings, tenant: Tenant) -> str:
    """The one charge or request that a rule opens; raises ``NotSignable`` when it opens something else."""
    if settings.service:
        return RequestStatement.name_of(tenant.name, request_route(rule, settings))
    return charge_route(rule, settings.processor, settings.agent_binaries).payment_id


def leftover_routes(
    settings: Settings, policies: Policies, sandboxes: Sequence[str], tenant: Tenant
) -> tuple[Approved, ...]:
    """The routes that somebody's yes opened and that are still there, in this customer's sandboxes."""
    found: list[Approved] = []
    for sandbox in sandboxes:
        for name, rule in (policies.effective_policy(sandbox).get(RULES) or {}).items():
            try:
                found.append(Approved(sandbox, "", name, 0, "", _opened_by(rule, settings, tenant)))
            except NotSignable:
                continue
    return tuple(found)
