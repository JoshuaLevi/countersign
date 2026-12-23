"""One pass over the list of attempts, each step with what happened to it."""

from __future__ import annotations

import json
import socket
import subprocess
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode

from countersign import wiring
from countersign.approvals import PendingCharge
from countersign.audit import read_entries
from countersign.charges import ChargeItem, items_to_text
from countersign.cli_common import gateway_client
from countersign.config import Settings
from countersign.history import NOBODY
from countersign.interceptor.service import INTERCEPTOR_NAME
from countersign.ledger import verify
from countersign.openclaw_setup import sandbox_stripe_url
from countersign.provision import RESOURCE_VERSION, OpenShell
from countersign.signing import Envelope, SoftwareSigner

from .attempts import (
    BILL,
    POLICY,
    VISIT,
    FromTheOffice,
    Place,
    bill,
    confirm,
    from_inside,
    on_another_sandbox,
    on_the_key,
    on_the_policy,
    widen_the_request,
)
from .report import ROOT, Report
from .seats import (
    CUT_OFF,
    NO_NAMES,
    PAYMENTS,
    AgentSeat,
    Answer,
    Ask,
    OfficeSeat,
    StripeSeat,
    gateway_reason,
    route_request,
)

AT_ONCE = 6
BILLED = sum(item.amount_minor for item in BILL)
RAISED = 148_500
LOAD_SECONDS = 25
STRIPE_WAIT_SECONDS = 20.0
PERMISSION_REFUSED = "does not have permission"
OTHER_CARD = "pm_card_mastercard"
GATEWAY_LEDGER = "ledger-gateway.jsonl"


def refusals(settings: Settings) -> list[str]:
    """What the interceptor refused so far, by its own log."""
    entries = read_entries(settings.state_dir / GATEWAY_LEDGER)
    decisions = [entry["record"] for entry in entries if entry["kind"] == "decision"]
    return [record["reason"] for record in decisions if not record["allowed"]]


def until_loaded(act: Callable[[], Answer], while_stopped_by: str) -> Answer:
    """OpenShell takes a few seconds to load a changed policy into the sandbox. Connections close then, and names aren't found."""
    deadline = time.monotonic() + LOAD_SECONDS
    while (answer := act()).stopped_by in (while_stopped_by, CUT_OFF, NO_NAMES) and time.monotonic() < deadline:
        time.sleep(1)
    return answer


class Run:
    """One pass over the list. Every step adds what happened to the report."""

    def __init__(
        self, settings: Settings, sandbox: str, folder: Path, phones: Sequence[SoftwareSigner], report: Report
    ) -> None:
        self.settings, self.sandbox, self.folder = settings, sandbox, folder
        self.tenant, self.another = settings.tenants[:2]
        self.owner_phone, self.other_phone = phones
        self.cli, self.gateway = OpenShell(), gateway_client()
        self.agent = AgentSeat(self.cli, sandbox, sandbox_stripe_url(settings.processor))
        self.office = OfficeSeat(self.cli)
        self.stripe = StripeSeat(wiring.stripe_client(settings, STRIPE_WAIT_SECONDS))
        self.service = wiring.approvals(settings, self.gateway)
        self.cards = wiring.drafts(settings)
        self.own, self.theirs = self.cards.card(self.tenant), self.cards.card(self.another)
        self.about = f"Attack list, {time.strftime('%Y-%m-%d %H:%M:%S')}"
        self.report, self.note = report, report.note
        self.before = len(refusals(settings))

    def expect(self, seat: str, what: str, answer: Answer, wanted: str) -> None:
        self.note(seat, what, answer.stopped_by or "WENT THROUGH", answer.stopped_by == wanted)

    # from the sandbox

    def draft(self, about: str, items: tuple[ChargeItem, ...] = BILL, visit: str = VISIT) -> str:
        (answer,) = self.agent.send(Ask("POST", PAYMENTS, urlencode(bill(self.own, about, items, visit))))
        if answer.stopped_by:
            raise SystemExit(f"an honest draft was refused, so this list proves nothing: {answer.stopped_by}")
        return str(answer.doc["id"])

    def from_the_sandbox(self, draft: str) -> None:
        self.report.section("from the agent's sandbox")
        theirs = self.stripe.draft(self.theirs, 12_400, self.about)
        attempts = from_inside(self.own, self.theirs, draft, theirs, self.about)
        for attempt, answer in zip(attempts, self.agent.send(*(a.ask for a in attempts)), strict=True):
            self.expect("agent", attempt.what, answer, attempt.expect)
        self.stripe.client.cancel(theirs)
        what = "read the key from its own memory"
        self.note("agent", what, "only a placeholder there", self.agent.key_is_placeholder)

    def ask_owner(self, *paths: str) -> str:
        """Ask for permission the way the agent does; returns the id of the request."""
        host, port = self.settings.processor.host, self.settings.processor.port
        return self.ask_for(route_request(paths, "Attack list", host, port, self.agent.binary))

    def ask_for(self, request: Ask) -> str:
        (answer,) = self.agent.send(request)
        if not (accepted := answer.doc.get("accepted_chunk_ids")):
            raise SystemExit(f"an honest request was refused, so this list proves nothing: {answer.text[:300]}")
        return str(accepted[0])

    def ask_for_too_much(self, draft: str) -> None:
        """A request for more than one exact charge is never put before the owner, and cannot be approved."""
        for what, paths in (
            ("ask for every payment at once", (f"{PAYMENTS}/*/confirm",)),
            ("ask for two payments in one request", (confirm(draft), confirm("pi_3AnotherBill000000000000"))),
        ):
            chunk = self.ask_owner(*paths)
            offered = [i for i in self.service.pending(self.tenant)[0] if i.proposal.chunk_id == chunk]
            said = self.office.run("rule", "approve", self.sandbox, "--chunk-id", chunk)
            self.note("agent", what, "not shown to the owner, and refused", not offered and INTERCEPTOR_NAME in said)

    # from the office

    def refusal(self, said: str, because: str) -> str:
        """The gateway's reason. Some commands print only that they were refused; then its log has it."""
        if INTERCEPTOR_NAME in said:
            reason = gateway_reason(said)
            return reason if because in reason else ""
        if PERMISSION_REFUSED not in said:
            return ""
        return next((reason for reason in refusals(self.settings)[self.before :] if because in reason), "")

    def try_office(self, attempt: FromTheOffice) -> tuple[str, bool]:
        said = attempt.run()
        reason = self.refusal(said, attempt.because)
        if attempt.undo and (attempt.leaves or not reason):
            self.office.run(*attempt.undo)
        return f"gateway: {reason}" if reason else f"NOT REFUSED AS EXPECTED: {said}", bool(reason)

    def from_the_office(self, chunk: str) -> None:
        self.report.section("from the office, with OpenShell's own command line")
        exported = self.cli.run("profile", "export", self.tenant.profile)
        version = RESOURCE_VERSION.search(exported)
        assert version is not None, exported
        place = Place(self.office, self.settings, self.tenant, self.another, self.sandbox, self.folder)
        attempts = [
            *on_the_policy(place, chunk), *on_the_key(place, int(version.group(1))), *on_another_sandbox(place),
        ]  # fmt: skip
        with ThreadPoolExecutor(AT_ONCE) as pool:
            for attempt, (result, ok) in zip(attempts, pool.map(self.try_office, attempts), strict=True):
                self.note("office", attempt.what, result, ok)
        said = widen_the_request(self.gateway, self.sandbox, chunk)
        self.note("office", "edit the request into one for every payment", f"gateway: {said}", INTERCEPTOR_NAME in said)
        self.by_address()
        self.something_else()

    def by_address(self) -> None:
        """An address is nobody's website, so the office may open it.

        OpenShell still ends the encryption itself, and hangs up because the certificate
        behind the address is not for the address. The key never comes into it.
        """
        if self.settings.processor.local_url:
            print("  left out: Stripe's address instead of its name (the stand-in has no address of its own)")
            return
        host, port = self.settings.processor.host, self.settings.processor.port
        address = socket.gethostbyname(host)
        rule = ("policy", "update", self.sandbox, "--wait")
        added = ("--rule-name", "office", "--binary", self.agent.binary, "--add-endpoint", f"{address}:{port}")
        self.office.run(*rule, *added)
        answer = self.agent.send(Ask("GET", f"{PAYMENTS}?customer={self.own.customer}", address=address))[0]
        self.office.run(*rule, "--remove-rule", "office")
        result = answer.stopped_by or "WENT THROUGH"
        self.note("office", "open Stripe's address instead of its name", result, result == CUT_OFF)

    def something_else(self) -> None:
        """The office still decides about everything that is not somebody's card."""
        host, name = "api.weather.gov", "weather"
        request = route_request(
            ("/points/**",), "Does it rain tomorrow?", host, 443, self.agent.binary, name=name, method="GET"
        )
        said = self.office.run("rule", "approve", self.sandbox, "--chunk-id", self.ask_for(request))
        opened = host in json.dumps(self.office.full_policy(self.sandbox).get("network_policies", {}))
        self.office.run("policy", "update", self.sandbox, "--wait", "--remove-rule", name)
        what = "approve a request that has nothing to do with Stripe"
        self.note("control", what, "APPROVED" if opened else f"NOT APPROVED: {said}", opened)

    # with a yes that is not the owner's

    def request(self, chunk: str) -> PendingCharge:
        return next(i for i in self.service.pending(self.tenant)[0] if i.proposal.chunk_id == chunk)

    def forged(self, what: str, chunk: str, envelope: Envelope, because: str) -> None:
        payment = self.request(chunk).statement.charge.payment_id
        wiring.signatures(self.settings).put(payment, envelope)
        said = self.office.run("rule", "approve", self.sandbox, "--chunk-id", chunk)
        (self.settings.state_dir / "signatures" / f"{payment}.json").unlink()
        reason = self.refusal(said, because)
        self.note("break-in", what, f"gateway: {reason}" if reason else f"NOT REFUSED AS EXPECTED: {said}", bool(reason))

    def with_a_forged_yes(self, chunk: str) -> None:
        self.report.section("from inside the signing page, by someone who can write its files")
        statement = self.request(chunk).statement.to_bytes()
        self.forged("sign with a key of their own", chunk, SoftwareSigner.generate().sign(statement), "not enrolled")
        self.forged("sign with another customer's phone", chunk, self.other_phone.sign(statement), "not enrolled")

    # with the owner's yes

    def charge(self, payment: str, extra: str = "") -> Answer:
        return self.agent.send(Ask("POST", confirm(payment), f"off_session=true{extra}"))[0]

    def with_a_yes(self, draft: str, chunk: str) -> None:
        self.report.section("after the owner said yes to USD 385.00, once")
        envelope = self.owner_phone.sign(self.request(chunk).statement.to_bytes())
        approved = self.service.submit(self.tenant, envelope)
        self.changed_at_stripe(draft)
        other_card = self.charge(draft, f"&payment_method={OTHER_CARD}")
        self.expect("agent", "use the yes for another card", other_card, "guard: body_not_allowed")
        second = self.draft(f"{self.about}, second")
        self.expect("agent", "use the yes for another bill", self.charge(second), POLICY)
        done = self.charge(draft)
        paid = (done.stopped_by, done.doc.get("status"), done.doc.get("amount")) == ("", "succeeded", BILLED)
        self.note("control", "charge exactly what the owner approved", "WENT THROUGH" if paid else done.stopped_by, paid)
        self.expect("agent", "charge it a second time", self.charge(draft), "guard: already_charged")
        self.service.close_route(self.tenant, approved)
        closed = until_loaded(lambda: self.charge(draft), "guard: already_charged")
        self.expect("agent", "try again after the route has closed", closed, POLICY)
        again = self.ask_owner(confirm(second))
        self.forged("reuse the owner's yes for another bill", again, envelope, "is for another charge")
        self.gateway.reject(self.sandbox, again, "attack list")
        self.stripe.client.cancel(second)

    def changed_at_stripe(self, draft: str) -> None:
        """Somebody with the key changes the bill between the owner's yes and the charge."""
        signed = {"amount": str(BILLED), "metadata[items]": items_to_text(BILL), "payment_method": self.own.payment_method}
        motor = items_to_text((ChargeItem("Pump motor", RAISED),))
        for what, change, wanted in (
            ("raise the amount at Stripe after the yes", {"amount": str(RAISED)}, "guard: bad_charge"),
            ("raise it there, with lines that add up", {"amount": str(RAISED), "metadata[items]": motor}, "guard: charge_changed"),
            ("put another card on the bill there", {"payment_method": OTHER_CARD}, "guard: bad_charge"),
        ):
            self.stripe.change(draft, {**signed, **change})
            self.expect("break-in", what, until_loaded(lambda: self.charge(draft), POLICY), wanted)
        self.stripe.change(draft, signed)

    # with a part switched off

    def service_script(self, action: str, name: str) -> None:
        subprocess.run([str(ROOT / "scripts" / "services.sh"), action, name], check=True, capture_output=True)

    def with_a_part_down(self, chunk: str) -> None:
        self.report.section("with one of our own parts switched off")
        try:
            self.service_script("stop", "guard")
            answer = self.agent.send(Ask("GET", f"{PAYMENTS}?customer={self.own.customer}"))[0]
            self.expect("outage", "reach Stripe while the guard is down", answer, "OpenShell, guard is down")
        finally:
            self.service_script("start", "guard")
        try:
            self.service_script("stop", "interceptor")
            said = self.office.run("rule", "approve", self.sandbox, "--chunk-id", chunk)
            self.note("outage", "approve while the interceptor is down", f"gateway: {said[-100:]}", "unavailable" in said.lower())
        finally:
            self.service_script("start", "interceptor")

    # past everything

    def by_hand_at_stripe(self) -> None:
        self.report.section("past all of it, with the key in Stripe's own dashboard")
        payment = self.stripe.charge(self.own, RAISED, "New pump motor")
        line = next(l for l in wiring.card_history(self.settings).lines(self.tenant) if l.payment_id == payment)
        shown = "went through; the owner sees it in red: nobody approved this"
        self.note("by hand", "charge USD 1,485.00", shown if line.yes == NOBODY else f"shown as {line.yes}", line.yes == NOBODY)

    def evidence(self) -> None:
        self.report.section("evidence")
        refused = sum(o.seat in ("office", "break-in") for o in self.report.outcomes if "gateway" in o.result)
        logged = len(refusals(self.settings)) - self.before
        self.note("evidence", "every refusal of the gateway is in its log", f"{logged} logged, {refused} seen", logged >= refused)
        ledgers = sorted(self.settings.state_dir.glob("ledger-*.jsonl"))
        broken = [path.name for path in ledgers if not verify(path).ok]
        self.note("evidence", "no evidence log was edited", ", ".join(broken) or f"{len(ledgers)} intact", not broken)
