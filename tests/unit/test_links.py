"""Capability links for the payer page."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path

import pytest

from countersign.links import MOST_MISSES, Invite, InviteRefused, LinkError, LinkStore

pytestmark = pytest.mark.unit


def test_page_token_is_stable_private_and_per_customer(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    store = LinkStore(path)
    token = store.page_token("customer-a")
    assert len(token) >= 40 and store.page_token("customer-a") == token
    assert LinkStore(path).page_token("customer-a") == token
    assert store.page_token("customer-b") != token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_token_resolves_to_its_customer_only(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    token_a, token_b = store.page_token("customer-a"), store.page_token("customer-b")
    assert store.tenant_for(token_a) == "customer-a"
    assert store.tenant_for(token_b) == "customer-b"
    assert store.tenant_for("guess") is None and store.tenant_for("") is None


def other(invite: Invite) -> str:
    """Six digits, but not these."""
    return f"{(int(invite.digits) + 1) % 1_000_000:06}"


def refused(store: LinkStore, tenant: str, code: str, digits: str) -> str:
    with pytest.raises(InviteRefused) as caught:
        store.consume_invite(tenant, code, digits)
    return caught.value.code


def test_invite_works_exactly_once_and_only_for_its_customer(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    invite = store.new_invite("customer-a")
    assert refused(store, "customer-b", invite.code, invite.digits) == "invite_required"
    assert refused(store, "customer-a", "wrong", invite.digits) == "invite_required"
    store.consume_invite("customer-a", invite.code, invite.digits)
    assert refused(store, "customer-a", invite.code, invite.digits) == "invite_required"


def test_the_link_alone_is_not_enough(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    invite = store.new_invite("customer-a")
    assert len(invite.digits) == 6 and invite.digits.isdecimal()
    assert refused(store, "customer-a", invite.code, "") == "wrong_digits"
    assert refused(store, "customer-a", invite.code, other(invite)) == "wrong_digits"
    # Read out over the phone, so written down with or without a space.
    store.consume_invite("customer-a", invite.code, f" {invite.digits[:3]} {invite.digits[3:]} ")


def test_guessing_the_digits_ends_the_link(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    invite, untouched = store.new_invite("customer-a"), store.new_invite("customer-a")
    codes = [refused(store, "customer-a", invite.code, other(invite)) for _ in range(MOST_MISSES)]
    assert codes == ["wrong_digits"] * (MOST_MISSES - 1) + ["invite_spent"]
    assert refused(store, "customer-a", invite.code, invite.digits) == "invite_required"
    store.consume_invite("customer-a", untouched.code, untouched.digits)


def test_how_many_tries_are_left_is_said(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    invite = store.new_invite("customer-a")
    with pytest.raises(InviteRefused, match=f"{MOST_MISSES - 1} tries left"):
        store.consume_invite("customer-a", invite.code, other(invite))


def test_neither_half_of_an_invite_is_stored_in_the_clear(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    invite = LinkStore(path).new_invite("customer-a")
    assert invite.code not in path.read_text() and invite.digits not in path.read_text()


def test_a_link_from_before_the_digits_no_longer_works(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    old = "a-code-from-an-older-version"
    path.write_text(json.dumps({"customer-a": {"page_token": "t" * 43, "invites": [hashlib.sha256(old.encode()).hexdigest()]}}))
    assert refused(LinkStore(path), "customer-a", old, "") == "invite_required"


def test_new_invite_keeps_the_page_token(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    token = store.page_token("customer-a")
    first, second = store.new_invite("customer-a"), store.new_invite("customer-a")
    assert store.page_token("customer-a") == token
    for invite in (second, first):
        store.consume_invite("customer-a", invite.code, invite.digits)


def test_broken_link_file_is_an_error_not_an_open_door(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    path.write_text("{broken")
    with pytest.raises(LinkError):
        LinkStore(path).tenant_for("anything")
