"""What the customer page does on its own: close routes, use standing permissions, clean up."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from countersign.approvals import ApprovalError, Approved
from countersign.boundary import RULES, BoundaryError
from countersign.payer.background import Caretaker, Clerk, RouteCloser, leftover_routes

from .factories import FILTER, PAYMENT_ID, TENANT_A, TENANT_B, charge_rule, make_charge
from .service_world import LOGIN, ME, ServiceWorld, request_rule
from .test_mandate_office import Office
from .worlds import FakePolicies

pytestmark = pytest.mark.unit

APPROVED = Approved(TENANT_A.sandbox, "chunk", "charge_f8hxJH", 7, "hash7", PAYMENT_ID)


class Routes:
    """Stands in for the approval service; ``problem`` makes closing fail."""

    def __init__(self, problem: str = "") -> None:
        self.problem = problem
        self.closed: list[tuple[str, str]] = []

    def close_route(self, tenant: Any, approved: Approved) -> str:
        if self.problem:
            raise ApprovalError(self.problem)
        self.closed.append((tenant.name, approved.about))
        return "used"


def test_a_route_is_closed_in_the_background_and_reported() -> None:
    routes, said = Routes(), []
    fresh: list[str] = []
    RouteCloser(routes, said.append, lambda: fresh.append("look again"))(TENANT_A, APPROVED).join(5)
    assert routes.closed == [(TENANT_A.name, PAYMENT_ID)] and said == [f"route for {PAYMENT_ID} closed (used)"]
    assert fresh == ["look again"]  # so the owner sees the charge in the history at once


def test_a_route_that_stays_open_is_reported_loudly() -> None:
    said: list[str] = []
    RouteCloser(Routes("gateway down"), said.append, lambda: None)(TENANT_A, APPROVED).join(5)
    assert said == [f"route for {PAYMENT_ID} is STILL OPEN: gateway down"]


def test_the_clerk_uses_the_permission_and_closes_each_route(tmp_path: Path) -> None:
    desk = Office(tmp_path)
    desk.in_force()
    desk.propose(make_charge(FILTER))
    closed: list[tuple[str, str]] = []
    said: list[str] = []
    clerk = Clerk(desk.office, desk.settings.tenants, lambda t, a: closed.append((t.name, a.about)), said.append)
    clerk.round()
    clerk.round()
    assert closed == [(TENANT_A.name, PAYMENT_ID)]
    assert said == [f"{PAYMENT_ID} approved inside the standing permission of 14 Dock Street"]


def test_the_clerk_survives_one_customers_trouble() -> None:
    class Troubled:
        def approve_inside(self, tenant: Any) -> tuple[Approved, ...]:
            if tenant == TENANT_A:
                raise RuntimeError("no luck")
            return (APPROVED,)

    closed, said = [], []
    Clerk(Troubled(), (TENANT_A, TENANT_B), lambda t, a: closed.append(t.name), said.append).round()
    assert closed == [TENANT_B.name] and said[0] == "clerk: dock-street-14: no luck"


def test_the_clerk_reports_the_same_trouble_once_and_again_when_it_comes_back() -> None:
    answers: list[Exception | None] = [RuntimeError("Stripe is away")] * 3 + [None, RuntimeError("Stripe is away")]

    class Shaky:
        def approve_inside(self, _: Any) -> tuple[Approved, ...]:
            if (answer := answers.pop(0)) is not None:
                raise answer
            return ()

    said: list[str] = []
    clerk = Clerk(Shaky(), (TENANT_A,), lambda *_: None, said.append)
    for _ in range(5):
        clerk.round()
    assert said == ["clerk: dock-street-14: Stripe is away", "clerk: dock-street-14: works again"] + [
        "clerk: dock-street-14: Stripe is away"
    ]


def test_the_clerk_works_until_it_is_told_to_stop() -> None:
    rounds: list[int] = []
    stop = threading.Event()

    class Idle:
        def approve_inside(self, _: Any) -> tuple[Approved, ...]:
            rounds.append(1)
            if len(rounds) == 3:
                stop.set()
            return ()

    Clerk(Idle(), (TENANT_A,), lambda *_: None, print).run(stop, seconds=0.001)
    assert len(rounds) == 3


def test_a_route_left_open_by_a_stopped_page_is_found_again(tmp_path: Path) -> None:
    desk = Office(tmp_path)
    assert leftover_routes(desk.settings, desk.policies, (TENANT_A.sandbox,), TENANT_A) == ()
    rules = {**desk.policies.policy[RULES], "charge_f8hxJH": charge_rule()}
    desk.policies.policy = {**desk.policies.policy, RULES: rules}
    (found,) = leftover_routes(desk.settings, desk.policies, (TENANT_A.sandbox,), TENANT_A)
    assert (found.sandbox, found.rule_name, found.about) == (TENANT_A.sandbox, "charge_f8hxJH", PAYMENT_ID)


class Open:
    """The charge routes that are open now, per customer; closing one takes it away."""

    def __init__(self, *found: Approved) -> None:
        self.found = found
        self.troubled: Exception | None = None

    def __call__(self, tenant: Any) -> tuple[Approved, ...]:
        if self.troubled:
            raise self.troubled
        return self.found if tenant == TENANT_A else ()


def make_caretaker(open_routes: Open, routes: Routes) -> tuple[Caretaker, list[str]]:
    said: list[str] = []
    closer = RouteCloser(routes, said.append, lambda: None)
    return Caretaker(open_routes, (TENANT_A, TENANT_B), closer, said.append), said


def closed_after_a_round(caretaker: Caretaker) -> None:
    for thread in caretaker.round():
        thread.join(5)


def test_what_an_earlier_page_left_open_is_closed_at_once() -> None:
    routes = Routes()
    caretaker, _ = make_caretaker(Open(APPROVED), routes)
    closed_after_a_round(caretaker)
    assert routes.closed == [(TENANT_A.name, PAYMENT_ID)]


def test_a_route_opened_from_the_command_line_is_closed_when_it_is_still_open_a_round_later() -> None:
    """Whoever opened it may be busy with it, so a route is not touched the first time it is seen."""
    open_routes, routes = Open(), Routes()
    caretaker, _ = make_caretaker(open_routes, routes)
    closed_after_a_round(caretaker)
    open_routes.found = (APPROVED,)
    closed_after_a_round(caretaker)
    assert routes.closed == []
    closed_after_a_round(caretaker)
    assert routes.closed == [(TENANT_A.name, PAYMENT_ID)]


def test_a_route_that_could_not_be_closed_is_tried_again() -> None:
    open_routes, routes = Open(APPROVED), Routes("gateway down")
    caretaker, said = make_caretaker(open_routes, routes)
    closed_after_a_round(caretaker)
    assert "STILL OPEN" in said[0] and routes.closed == []
    routes.problem = ""
    closed_after_a_round(caretaker)
    assert routes.closed == [(TENANT_A.name, PAYMENT_ID)]


def test_a_route_that_somebody_is_closing_already_is_left_to_them() -> None:
    waiting, used = threading.Event(), threading.Event()

    class Slow(Routes):
        def close_route(self, tenant: Any, approved: Approved) -> str:
            waiting.set()
            assert used.wait(5)
            return super().close_route(tenant, approved)

    routes = Slow()
    caretaker, _ = make_caretaker(Open(APPROVED), routes)
    first = caretaker.close(TENANT_A, APPROVED)
    assert waiting.wait(5)
    assert caretaker.round() == caretaker.round() == ()
    used.set()
    first.join(5)
    assert routes.closed == [(TENANT_A.name, PAYMENT_ID)]


def test_the_caretaker_says_a_problem_once_and_goes_on() -> None:
    open_routes, routes = Open(APPROVED), Routes()
    open_routes.troubled = BoundaryError("the gateway did not answer")
    caretaker, said = make_caretaker(open_routes, routes)
    for _ in range(3):
        closed_after_a_round(caretaker)
    trouble = "the gateway did not answer"
    assert said == [f"open routes: {name}: {trouble}" for name in (TENANT_A.name, TENANT_B.name)]
    open_routes.troubled = None
    closed_after_a_round(caretaker)
    closed_after_a_round(caretaker)
    assert routes.closed == [(TENANT_A.name, PAYMENT_ID)]


def test_a_policy_that_cannot_be_read_is_not_mistaken_for_no_routes(tmp_path: Path) -> None:
    desk = Office(tmp_path)
    desk.policies.error = BoundaryError("the gateway did not answer")
    with pytest.raises(BoundaryError):
        leftover_routes(desk.settings, desk.policies, (TENANT_A.sandbox,), TENANT_A)


def test_a_request_somewhere_else_that_was_left_open_is_found_too(tmp_path: Path) -> None:
    world = ServiceWorld(tmp_path)
    rules = {"ask_1": request_rule(LOGIN), "other": request_rule("/repos/ada/shop/branches", "GET")}
    policies = FakePolicies({RULES: rules})
    (found,) = leftover_routes(world.settings, policies, (ME.sandbox,), ME)
    assert (found.sandbox, found.rule_name, found.about) == (ME.sandbox, "ask_1", world.statement(LOGIN).about)
