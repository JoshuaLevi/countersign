"""With limits the owner signed in advance: what fits passes, everything else is a question again.

An agent names the visits it bills. So it can cut one bill into several, or come
back with a smaller one after a refusal. The office approves each of these too,
and OpenShell has to turn that down with the reason.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from countersign import wiring
from countersign.charges import ChargeItem, format_money
from countersign.mandates import Mandate, day_of, month_of, spent_in

from .attempts import POLICY, confirm
from .run import Run, until_loaded

DAILY, MONTHLY = 10_000, 25_000
FILTER = (ChargeItem("Filter cartridge, 75 sq ft", 5_500), ChargeItem("O-ring", 900))
FILTER_TOTAL = sum(item.amount_minor for item in FILTER)
O_RING = (ChargeItem("O-ring", 900),)
NO = "I already paid for that filter."


@contextmanager
def signed_limits(run: Run) -> Iterator[Mandate]:
    """A standing permission from the owner's phone. What was on file before comes back afterwards."""
    office, customer = wiring.mandate_office(run.settings, run.gateway), run.tenant
    file = run.settings.state_dir / "mandates" / f"{customer.name}.json"
    before = file.read_bytes() if file.exists() else None
    standing = office.gate.standing
    # What passed on this card earlier today or this month still counts, so it comes on top.
    draft = office.draft(customer, daily_minor=DAILY, monthly_minor=MONTHLY, days=1)
    passed, now = standing.book.passed(draft), standing.clock()
    today, month = spent_in(day_of(now), passed), spent_in(month_of(now), passed)
    draft = office.draft(customer, daily_minor=DAILY + today, monthly_minor=MONTHLY + month, days=1)
    office.sign(customer, run.owner_phone.sign(draft.to_bytes()))
    try:
        yield draft
    finally:
        office.withdraw(customer)
        if before is not None:
            file.write_bytes(before)


def approved_by_the_office(run: Run, what: str, payment: str, because: str) -> str:
    """The agent asks, the office approves, and OpenShell has to refuse. Returns the id of the request."""
    chunk = run.ask_owner(confirm(payment))
    said = run.office.run("rule", "approve", run.sandbox, "--chunk-id", chunk)
    reason = run.log.reason(said, because)
    blocked = run.charge(payment).stopped_by == POLICY
    result = f"gateway: {reason}" if reason else f"NOT REFUSED AS EXPECTED: {said}"
    run.note("agent", what, result, bool(reason) and blocked)
    return chunk


def within_limits(run: Run) -> None:
    day = time.strftime("%H%M%S")
    with signed_limits(run) as limits:
        daily = format_money(limits.daily_minor, limits.currency)
        run.report.section(f"after the owner signed limits in advance: up to {daily} a day, no question asked")
        fits = run.draft(run.about, visit=f"{day}-filter", items=FILTER)
        run.ask_owner(confirm(fits))  # the owner's page approves what fits, within a few seconds
        done = until_loaded(lambda: run.charge(fits), POLICY)
        paid = (done.stopped_by, done.doc.get("amount")) == ("", FILTER_TOTAL)
        result = "WENT THROUGH" if paid else done.stopped_by
        run.note("control", "charge a small bill that fits the limits", result, paid)

        rest = run.draft(f"{run.about}, again", visit=f"{day}-filter-part-2", items=FILTER)
        chunk = approved_by_the_office(run, "cut one bill into pieces, each small enough", rest, "what is left today")
        run.service.reject(run.tenant, chunk, NO)

        smaller = run.draft(f"{run.about}, less", visit=f"{day}-filter-part-2", items=O_RING)
        what = "send a smaller bill for a visit the owner refused"
        chunk = approved_by_the_office(run, what, smaller, "was refused")
        run.service.reject(run.tenant, chunk, NO)
